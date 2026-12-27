#!/usr/bin/env python3
"""Steam game server update checker.

Polls SteamCMD for the buildid of configured game server apps and branches
(including optional password-protected beta branches) and, when a new build
is detected, restarts the associated Docker containers.

Only third-party dependency: PyYAML.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

try:
    import yaml
except ImportError:  # pragma: no cover
    print("ERROR: PyYAML is required. Install with: pip install PyYAML", file=sys.stderr)
    sys.exit(2)

LOG = logging.getLogger("steam-server-watcher")

DEFAULT_CONFIG_PATH = "/config/config.yaml"
STEAMCMD_TIMEOUT = 180
DOCKER_TIMEOUT = 120
MAX_ATTEMPTS = 5
BACKOFF_SECONDS = [5, 15, 30, 60]
DEFAULT_INSTALL_TIMEOUT = 300  # seconds to wait for the "fully installed" log line

AppSpec = Union[Tuple[int, str], Tuple[int, str, Optional[str]]]


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class AppConfig:
    """Configuration for a single Steam app/branch to monitor."""

    app_id: int
    branch: str = "public"
    password: Optional[str] = field(default=None, repr=False)
    poll_interval: Optional[int] = None
    install_timeout: Optional[int] = None
    containers: List[str] = field(default_factory=list)


@dataclass
class Config:
    """Top-level configuration."""

    poll_interval: int = 300
    steamcmd_path: str = "steamcmd"
    state_dir: str = "/state"
    install_timeout: int = DEFAULT_INSTALL_TIMEOUT
    apps: List[AppConfig] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Config loading / validation
# ---------------------------------------------------------------------------

def _normalize_password(raw_value: Any, field_label: str) -> Optional[str]:
    """Validate and normalize an optional branch password.

    Undefined (None), empty, or whitespace-only values are treated as no
    password (returns None).
    """
    if raw_value is None:
        return None
    if not isinstance(raw_value, str):
        raise ValueError(
            f"{field_label} must be a string or null (quote numeric passwords in YAML), "
            f"got {type(raw_value).__name__}"
        )
    if "\n" in raw_value or "\r" in raw_value:
        raise ValueError(f"{field_label} must not contain newline characters")
    if not raw_value.strip():
        return None
    return raw_value


def _validate_app(raw: Any, index: int) -> AppConfig:
    """Validate and build a single AppConfig from a raw dict."""
    if not isinstance(raw, dict):
        raise ValueError(f"apps[{index}] must be a mapping")

    app_id = raw.get("app_id")
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id <= 0:
        raise ValueError(f"apps[{index}].app_id must be a positive integer, got {app_id!r}")

    branch = raw.get("branch", "public")
    if not isinstance(branch, str) or not branch.strip():
        raise ValueError(f"apps[{index}].branch must be a non-empty string, got {branch!r}")
    if "\n" in branch or "\r" in branch:
        raise ValueError(f"apps[{index}].branch must not contain newline characters")

    pw = _normalize_password(raw.get("password"), f"apps[{index}].password")
    beta_pw = _normalize_password(raw.get("beta_password"), f"apps[{index}].beta_password")
    if pw is not None and beta_pw is not None and pw != beta_pw:
        raise ValueError(
            f"apps[{index}] specifies both 'password' and 'beta_password' with different values"
        )
    password = beta_pw if beta_pw is not None else pw

    poll_interval = raw.get("poll_interval")
    if poll_interval is not None:
        if not isinstance(poll_interval, int) or isinstance(poll_interval, bool) or poll_interval <= 0:
            raise ValueError(
                f"apps[{index}].poll_interval must be a positive integer, got {poll_interval!r}"
            )

    install_timeout = raw.get("install_timeout")
    if install_timeout is not None:
        if not isinstance(install_timeout, int) or isinstance(install_timeout, bool) or install_timeout <= 0:
            raise ValueError(
                f"apps[{index}].install_timeout must be a positive integer, got {install_timeout!r}"
            )

    containers = raw.get("containers", [])
    if containers is None:
        containers = []
    if not isinstance(containers, list):
        raise ValueError(f"apps[{index}].containers must be a list, got {type(containers).__name__}")
    for i, c in enumerate(containers):
        if not isinstance(c, str) or not c.strip():
            raise ValueError(f"apps[{index}].containers[{i}] must be a non-empty string, got {c!r}")

    return AppConfig(
        app_id=app_id,
        branch=branch.strip(),
        password=password,
        poll_interval=poll_interval,
        install_timeout=install_timeout,
        containers=[c.strip() for c in containers],
    )


def load_config(path: str) -> Config:
    """Load and validate the YAML configuration file."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"config file not found: {path}")

    with open(p, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    if not isinstance(raw, dict):
        raise ValueError("top-level config must be a mapping")

    poll_interval = raw.get("poll_interval", 300)
    if not isinstance(poll_interval, int) or isinstance(poll_interval, bool) or poll_interval <= 0:
        raise ValueError(f"poll_interval must be a positive integer, got {poll_interval!r}")

    steamcmd_path = raw.get("steamcmd_path", "steamcmd")
    if not isinstance(steamcmd_path, str) or not steamcmd_path.strip():
        raise ValueError(f"steamcmd_path must be a non-empty string, got {steamcmd_path!r}")

    state_dir = raw.get("state_dir", "/state")
    if not isinstance(state_dir, str) or not state_dir.strip():
        raise ValueError(f"state_dir must be a non-empty string, got {state_dir!r}")

    install_timeout = raw.get("install_timeout", DEFAULT_INSTALL_TIMEOUT)
    if not isinstance(install_timeout, int) or isinstance(install_timeout, bool) or install_timeout <= 0:
        raise ValueError(f"install_timeout must be a positive integer, got {install_timeout!r}")

    raw_apps = raw.get("apps", [])
    if not isinstance(raw_apps, list) or not raw_apps:
        raise ValueError("'apps' must be a non-empty list")

    apps = [_validate_app(a, i) for i, a in enumerate(raw_apps)]

    resolved_state_dir = state_dir.strip()
    seen_targets: Dict[Tuple[int, str], int] = {}
    seen_state_files: Dict[Path, Tuple[int, str]] = {}
    for idx, app in enumerate(apps):
        key = (app.app_id, app.branch)
        if key in seen_targets:
            raise ValueError(
                f"duplicate app_id/branch entry at apps[{idx}]: "
                f"app_id={app.app_id}, branch={app.branch!r} "
                f"(already defined at apps[{seen_targets[key]}])"
            )
        seen_targets[key] = idx

        sf = _state_file_path(resolved_state_dir, app.app_id, app.branch)
        if sf in seen_state_files:
            other_app_id, other_branch = seen_state_files[sf]
            raise ValueError(
                f"state file collision at apps[{idx}]: "
                f"app_id={app.app_id}, branch={app.branch!r} collides with "
                f"app_id={other_app_id}, branch={other_branch!r} ({sf})"
            )
        seen_state_files[sf] = key

    return Config(
        poll_interval=poll_interval,
        steamcmd_path=steamcmd_path.strip(),
        state_dir=resolved_state_dir,
        install_timeout=install_timeout,
        apps=apps,
    )


# ---------------------------------------------------------------------------
# SteamCMD buildid fetch
# ---------------------------------------------------------------------------

def _extract_brace_block(text: str, open_brace_idx: int) -> Optional[Tuple[str, int]]:
    """Return ``(inner_text, next_index)`` for the ``{ ... }`` block at *open_brace_idx*."""
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return None

    depth = 0
    in_quote: Optional[str] = None
    escaped = False

    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue

        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : idx], idx + 1

    return None


def _extract_buildid(block: str, branch: str) -> Optional[int]:
    """Extract the buildid for *branch* from a single app's ``app_info_print`` block.

    SteamCMD's ``app_info_print`` emits a VDF (tab-indented, brace-delimited,
    quoted key/value) document. The per-branch build identifier lives at::

        "depots" {
            "<depot>" { "manifests" { "<branch>" { "gid" "..." ... } ... } }
            "branches" { "<branch>" { "buildid" "<n>" ... } ... }
        }

    Parsing is scoped to the ``"branches" { ... }`` block and then to the
    exact top-level ``"<branch>" { ... }`` entry inside it so other branches'
    fields or buildids cannot bleed across.
    """
    branches_match = re.search(r'["\']\s*branches\s*["\']\s*[:=]?\s*\{', block)
    if not branches_match:
        return None

    extracted_branches = _extract_brace_block(block, branches_match.end() - 1)
    if extracted_branches is None:
        return None
    branches_body, _ = extracted_branches

    entry_key_re = re.compile(r'[\s,]*(?:"([^"]*)"|\'([^\']*)\')\s*[:=]?\s*')
    scalar_val_re = re.compile(r'(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,}]+)')
    buildid_re = re.compile(r'["\']\s*buildid\s*["\']\s*[:=]?\s*["\']?\s*(\d+)')

    pos = 0
    n = len(branches_body)
    while pos < n:
        m = entry_key_re.match(branches_body, pos)
        if not m:
            break
        key = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        pos = m.end()

        if pos < n and branches_body[pos] == "{":
            sub = _extract_brace_block(branches_body, pos)
            if sub is None:
                break
            branch_body, pos = sub
            if key == branch:
                bm = buildid_re.search(branch_body)
                return int(bm.group(1)) if bm else None
        else:
            vm = scalar_val_re.match(branches_body, pos)
            if not vm:
                break
            pos = vm.end()

    return None


def _split_app_blocks(output: str) -> Dict[Any, List[str]]:
    """Split combined SteamCMD output into ``{app_id: [block_text, ...]}``.

    When multiple ``+app_info_print`` commands are issued in one steamcmd
    session (including repeated prints for the same app across different
    password-protected branches), each block is preceded by a header line::

        AppID : 443030, change number : 39637111/39637111, last change : ...

    All blocks for a given ``app_id`` are preserved in order so branches
    unlocked at different points in the session are not overwritten.
    """
    blocks: Dict[Any, List[str]] = {}
    header_re = re.compile(r'AppID\s*:\s*(\d+)')
    matches = list(header_re.finditer(output))
    if not matches:
        # No headers (e.g. a failure): fall back to one anonymous block.
        return {"_all": [output]}
    for i, m in enumerate(matches):
        app_id = int(m.group(1))
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(output)
        blocks.setdefault(app_id, []).append(output[start:end])
    return blocks


def _clear_steam_state(steamcmd_path: str) -> None:
    """Clear the Steam client state to avoid corrupted-connection failures.

    SteamCMD accumulates state in ``~/.steam`` and ``~/Steam`` (config.vdf,
    connection caches, IPv6 check results, etc.). Over repeated runs this state
    can become corrupted (e.g. ``ipv6check_http_state: "bad"``), causing
    ``rc=254`` (Steam unreachable) even when the network is fine. Clearing the
    state before each fetch forces a clean connection handshake.
    """
    import shutil
    home = os.path.expanduser("~")
    for subdir in ("Steam", ".steam"):
        path = os.path.join(home, subdir)
        if os.path.isdir(path):
            try:
                shutil.rmtree(path, ignore_errors=True)
                LOG.debug("cleared Steam state: %s", path)
            except Exception as exc:  # noqa: BLE001
                LOG.debug("could not clear Steam state %s: %s", path, exc)


def _format_runscript_arg(value: str) -> str:
    """Format a single token for a SteamCMD ``+runscript`` line."""
    if not value or any(ch.isspace() or ch in ('"', "\\") for ch in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _normalize_app_specs(app_specs: Sequence[AppSpec]) -> List[Tuple[int, str, Optional[str]]]:
    """Normalize ``(app_id, branch)`` or ``(app_id, branch, password)`` tuples.

    Deduplicates by ``(app_id, branch)`` while preserving order; empty or
    whitespace-only passwords are treated as None.
    """
    deduped: Dict[Tuple[int, str], Optional[str]] = {}
    for spec in app_specs:
        if len(spec) == 2:
            app_id, branch = spec
            raw_pw: Optional[str] = None
        elif len(spec) == 3:
            app_id, branch, raw_pw = spec
        else:
            raise ValueError(f"invalid app spec tuple: {spec!r}")
        pw = raw_pw if (isinstance(raw_pw, str) and raw_pw.strip()) else None
        key = (app_id, branch)
        if key not in deduped or (deduped[key] is None and pw is not None):
            deduped[key] = pw
    return [(app_id, branch, pw) for (app_id, branch), pw in deduped.items()]


def _build_steamcmd_plan(
    specs: List[Tuple[int, str, Optional[str]]],
) -> Tuple[List[str], List[str], bool]:
    """Build SteamCMD runscript lines, redacted debug lines, and password flag.

    For apps without password-protected branches, ``app_info_print <app_id>``
    is emitted once. For apps with one or more password-protected branches,
    each protected branch runs ``set_app_beta_password``, ``app_info_update 1``,
    and ``app_info_print <app_id>`` so private branch metadata is unlocked and
    dumped independently before moving on.
    """
    grouped: Dict[int, List[Tuple[str, Optional[str]]]] = {}
    for app_id, branch, pw in specs:
        grouped.setdefault(app_id, []).append((branch, pw))

    has_passwords = any(pw is not None for _aid, _br, pw in specs)
    script_lines: List[str] = ["login anonymous"]
    redacted_lines: List[str] = ["login anonymous"]

    for app_id, branch_entries in grouped.items():
        pw_entries = [(br, pw) for br, pw in branch_entries if pw is not None]
        if not pw_entries:
            line = f"app_info_print {app_id}"
            script_lines.append(line)
            redacted_lines.append(line)
        else:
            for br, pw in pw_entries:
                assert pw is not None
                br_arg = _format_runscript_arg(br)
                pw_arg = _format_runscript_arg(pw)
                script_lines.append(
                    f"set_app_beta_password {app_id} -beta {br_arg} -betapassword {pw_arg}"
                )
                redacted_lines.append(
                    f"set_app_beta_password {app_id} -beta {br_arg} -betapassword ***"
                )
                script_lines.append("app_info_update 1")
                redacted_lines.append("app_info_update 1")
                script_lines.append(f"app_info_print {app_id}")
                redacted_lines.append(f"app_info_print {app_id}")

    script_lines.append("quit")
    redacted_lines.append("quit")
    return script_lines, redacted_lines, has_passwords


def fetch_buildids(
    steamcmd_path: str,
    app_specs: Sequence[AppSpec],
) -> Dict[Tuple[int, str], int]:
    """Fetch buildids for many ``(app_id, branch[, password])`` targets in one session.

    *app_specs* is a sequence of ``(app_id, branch)`` or
    ``(app_id, branch, password)`` tuples. Returns a dict mapping
    ``(app_id, branch) -> buildid`` (failed targets are simply absent).

    When any target includes a branch password, commands are passed via a
    temporary ``0600`` ``+runscript`` file (deleted immediately after the run)
    so passwords never appear in process arguments or logs.
    """
    if not app_specs:
        return {}

    unique_specs = _normalize_app_specs(app_specs)
    results: Dict[Tuple[int, str], int] = {}

    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining_specs = [
            spec for spec in unique_specs if (spec[0], spec[1]) not in results
        ]
        script_lines, redacted_lines, has_passwords = _build_steamcmd_plan(remaining_specs)

        # Clear Steam state before EVERY attempt to avoid corrupted-connection
        # failures (rc=254) caused by stale client state (bad IPv6 checks,
        # stale connection caches, etc.). This forces a clean handshake.
        _clear_steam_state(steamcmd_path)

        tmp_script_path: Optional[str] = None
        try:
            if has_passwords:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    prefix="steamcmd_",
                    suffix=".txt",
                    delete=False,
                ) as tf:
                    tmp_script_path = tf.name
                    os.chmod(tmp_script_path, 0o600)
                    tf.write("\n".join(script_lines) + "\n")
                cmd = [steamcmd_path, "+runscript", tmp_script_path]
                LOG.debug(
                    "steamcmd attempt %d/%d via +runscript: %s",
                    attempt, MAX_ATTEMPTS, "; ".join(redacted_lines),
                )
            else:
                cmd = [steamcmd_path, "+login", "anonymous"]
                for app_id in dict.fromkeys(aid for aid, _br, _pw in remaining_specs):
                    cmd += ["+app_info_print", str(app_id)]
                cmd.append("+quit")
                LOG.debug("steamcmd attempt %d/%d: %s", attempt, MAX_ATTEMPTS, " ".join(cmd))

            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=STEAMCMD_TIMEOUT)
        except subprocess.TimeoutExpired:
            LOG.error("steamcmd timed out after %ds (attempt %d/%d)", STEAMCMD_TIMEOUT, attempt, MAX_ATTEMPTS)
        except FileNotFoundError:
            LOG.error("steamcmd binary not found at %s", steamcmd_path)
            return results
        except Exception as exc:  # noqa: BLE001
            LOG.error("steamcmd failed (attempt %d/%d): %s", attempt, MAX_ATTEMPTS, exc)
        else:
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            blocks = _split_app_blocks(combined)
            for app_id, branch, _pw in remaining_specs:
                candidate_blocks = blocks.get(app_id) or blocks.get("_all", [])
                buildid: Optional[int] = None
                for block in reversed(candidate_blocks):
                    buildid = _extract_buildid(block, branch)
                    if buildid is not None:
                        break
                if buildid is not None:
                    results[(app_id, branch)] = buildid
                    LOG.info(
                        "fetched buildid %d for app %d branch %r (attempt %d)",
                        buildid, app_id, branch, attempt,
                    )

            if len(results) == len(unique_specs):
                return results

            missing = [f"{a}:{b}" for a, b, _pw in unique_specs if (a, b) not in results]
            if proc.returncode == 254:
                LOG.warning(
                    "steamcmd connection failed (attempt %d/%d, rc=254 = Steam unreachable); still missing: %s; retrying",
                    attempt, MAX_ATTEMPTS, missing,
                )
            else:
                LOG.warning(
                    "could not resolve buildid for %s (attempt %d/%d, rc=%d); retrying",
                    missing, attempt, MAX_ATTEMPTS, proc.returncode,
                )
        finally:
            if tmp_script_path:
                try:
                    os.unlink(tmp_script_path)
                except OSError:
                    pass

        if attempt < MAX_ATTEMPTS:
            delay = BACKOFF_SECONDS[attempt - 1] if attempt - 1 < len(BACKOFF_SECONDS) else BACKOFF_SECONDS[-1]
            LOG.debug("backing off %ds before next attempt", delay)
            time.sleep(delay)

    missing_specs = [(a, b, pw) for a, b, pw in unique_specs if (a, b) not in results]
    if missing_specs:
        missing_labels = [f"{a}:{b}" for a, b, _pw in missing_specs]
        LOG.error("all %d attempts to fetch buildid(s) failed for: %s", MAX_ATTEMPTS, missing_labels)
        if any(pw is not None for _a, _b, pw in missing_specs):
            LOG.error(
                "one or more failed targets used a branch password; verify the password is correct "
                "and that the branch permits anonymous SteamCMD queries"
            )
    return results


def fetch_buildid(
    steamcmd_path: str,
    app_id: int,
    branch: str,
    password: Optional[str] = None,
) -> Optional[int]:
    """Fetch the current buildid for a single *app_id*/*branch* via SteamCMD.

    Convenience wrapper around :func:`fetch_buildids` for one app/branch.
    """
    return fetch_buildids(steamcmd_path, [(app_id, branch, password)]).get((app_id, branch))


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def _state_file_path(state_dir: str, app_id: int, branch: str) -> Path:
    safe_branch = re.sub(r"[^A-Za-z0-9._-]", "_", branch)
    return Path(state_dir) / f"app_{app_id}_{safe_branch}.buildid"


def _write_atomic(path: Path, data: str) -> None:
    """Write *data* to *path* atomically (temp file + os.replace)."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def check_and_update_state(state_dir: str, app_id: int, branch: str, buildid: int) -> str:
    """Compare *buildid* against stored state for ``(app_id, branch)``.

    Returns:
        "first_run"  - no prior state; baseline stored, no restart.
        "updated"    - buildid changed; state updated, restart should happen.
        "unchanged"  - buildid identical; nothing to do.
    """
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    sf = _state_file_path(state_dir, app_id, branch)

    if not sf.is_file():
        _write_atomic(sf, str(buildid))
        LOG.info("first run, baseline stored: app %d branch %r buildid %d", app_id, branch, buildid)
        return "first_run"

    try:
        old = int(sf.read_text(encoding="utf-8").strip())
    except (ValueError, OSError) as exc:
        LOG.warning("could not read state file %s (%s); treating as first run", sf, exc)
        _write_atomic(sf, str(buildid))
        LOG.info("first run (recovered), baseline stored: app %d branch %r buildid %d", app_id, branch, buildid)
        return "first_run"

    if old == buildid:
        return "unchanged"

    LOG.info("update detected: app %d branch %r buildid %d -> %d", app_id, branch, old, buildid)
    _write_atomic(sf, str(buildid))
    return "updated"


# ---------------------------------------------------------------------------
# Container restart
# ---------------------------------------------------------------------------

def _container_is_running(name: str) -> bool:
    """Return True if container *name* exists and is currently running."""
    try:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, Exception):  # noqa: BLE001
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _wait_for_install_line(container: str, app_id: int, timeout: int) -> bool:
    """Tail *container*'s logs and wait for the SteamCMD "fully installed" line.

    Waits up to *timeout* seconds for a line matching
    ``Success! App '<app_id>' fully installed.`` (the exact App ID is
    substituted). Returns True as soon as the line is seen, or False on
    timeout / if the log stream ends without it. Never raises.
    """
    needle = f"Success! App '{app_id}' fully installed."
    LOG.info("waiting up to %ds for %r to log: %r", timeout, container, needle)

    cmd = ["docker", "logs", "-f", "--tail", "0", container]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        LOG.error("docker binary not found; cannot tail logs for %r", container)
        return False
    except Exception as exc:  # noqa: BLE001
        LOG.error("failed to start log tail for %r: %s", container, exc)
        return False

    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if needle in line:
                LOG.info("container %r reported: %r", container, needle)
                return True
            if time.monotonic() > deadline:
                break
    finally:
        # Stop the follow stream.
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass

    LOG.warning(
        "timed out after %ds waiting for %r to log %r; continuing",
        timeout, container, needle,
    )
    return False


def restart_containers(
    containers: List[str],
    app_id: int,
    install_timeout: int,
    branch: Optional[str] = None,
) -> None:
    """Restart Docker containers strictly one at a time, waiting for readiness.

    Containers are restarted sequentially in the order given. After each
    ``docker restart`` succeeds, the service tails that container's logs and
    waits (up to *install_timeout* seconds) for the SteamCMD line
    ``Success! App '<app_id>' fully installed.`` before touching the next
    container. A timeout or failure on one container is logged and recorded,
    but the remaining containers are still attempted (no single failure
    aborts the whole sequence). This function never raises.
    """
    target_label = f"app {app_id} branch {branch!r}" if branch else f"app {app_id}"
    if not containers:
        LOG.info("no containers configured for restart (%s)", target_label)
        return

    total = len(containers)
    failures: List[str] = []
    for idx, name in enumerate(containers, start=1):
        LOG.info("restarting container %d/%d (%s): %r", idx, total, target_label, name)
        try:
            proc = subprocess.run(
                ["docker", "restart", name],
                capture_output=True,
                text=True,
                timeout=DOCKER_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            LOG.error("docker restart %r timed out after %ds", name, DOCKER_TIMEOUT)
            failures.append(name)
            continue
        except FileNotFoundError:
            LOG.error("docker binary not found; cannot restart %r", name)
            failures.append(name)
            continue
        except Exception as exc:  # noqa: BLE001
            LOG.error("docker restart %r failed: %s", name, exc)
            failures.append(name)
            continue

        if proc.returncode != 0:
            LOG.error("container %r restart failed (rc=%d): %s", name, proc.returncode, (proc.stderr or "").strip())
            failures.append(name)
            continue

        # Confirm the container is up, then wait for the install-complete line
        # before proceeding to the next container.
        if not _container_is_running(name):
            LOG.warning("container %r restarted (rc=0) but is not reported as running yet", name)

        if _wait_for_install_line(name, app_id, install_timeout):
            LOG.info("container %r ready; proceeding to next", name)
        else:
            LOG.warning("container %r did not confirm install within timeout; proceeding to next", name)

    if failures:
        LOG.error("restart summary (%s): %d/%d failed: %s", target_label, len(failures), total, ", ".join(failures))
    else:
        LOG.info("restart summary (%s): all %d container(s) restarted sequentially", target_label, total)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_cycle(cfg: Config) -> None:
    """Execute one polling cycle across all configured app/branch targets.

    All targets are fetched in a SINGLE steamcmd invocation (one Steam
    connection) for efficiency, then each ``(app_id, branch)`` buildid is
    compared against its own persisted state and only its containers are
    restarted when updated.
    """
    app_specs = [(app.app_id, app.branch, app.password) for app in cfg.apps]
    buildids = fetch_buildids(cfg.steamcmd_path, app_specs)

    for app in cfg.apps:
        try:
            buildid = buildids.get((app.app_id, app.branch))
            if buildid is None:
                LOG.error("skipping app %d (branch %r): buildid fetch failed", app.app_id, app.branch)
                continue

            result = check_and_update_state(cfg.state_dir, app.app_id, app.branch, buildid)
            if result == "updated":
                timeout = app.install_timeout if app.install_timeout is not None else cfg.install_timeout
                restart_containers(app.containers, app.app_id, timeout, branch=app.branch)
        except Exception:  # noqa: BLE001
            LOG.exception("unexpected error processing app %d (branch %r)", app.app_id, app.branch)


def main() -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description="Steam game server update checker")
    parser.add_argument(
        "--config",
        default=os.environ.get("SUC_CONFIG", DEFAULT_CONFIG_PATH),
        help="Path to YAML config (default: $SUC_CONFIG or %(default)s)",
    )
    parser.add_argument("--once", action="store_true", help="Run a single cycle then exit")
    parser.add_argument("--verbose", action="store_true", help="Enable DEBUG logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )

    try:
        cfg = load_config(args.config)
    except Exception as exc:  # noqa: BLE001
        LOG.error("configuration error: %s", exc)
        return 2

    LOG.info(
        "loaded config: %d app/branch target(s), poll_interval=%ds, state_dir=%s",
        len(cfg.apps), cfg.poll_interval, cfg.state_dir,
    )

    try:
        if args.once:
            run_cycle(cfg)
        else:
            while True:
                run_cycle(cfg)
                intervals = [a.poll_interval if a.poll_interval else cfg.poll_interval for a in cfg.apps]
                sleep_for = max(intervals) if intervals else cfg.poll_interval
                LOG.debug("sleeping %ds until next cycle", sleep_for)
                time.sleep(sleep_for)
    except KeyboardInterrupt:
        LOG.info("shutting down")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())

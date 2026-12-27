# steam-server-watcher

A containerized service that watches a list of Steam dedicated-server App IDs
for build updates (via SteamCMD) and restarts the associated Docker containers
whenever a new build is detected.

## How it works

1. Loads a YAML config listing the apps to watch, their target branch, and the
   containers to restart on update.
2. Every polling interval it runs a **single** steamcmd session that prints all
   configured apps at once —
   `steamcmd +login anonymous +app_info_print <id1> +app_info_print <id2> ... +quit` —
   then parses each app/branch target's `buildid` from its own block (anchored
   on the `AppID : <id>` header) under `depots → <depot> → branches → <branch>`
   using a VDF-aware parse scoped to the exact branch. When any configured
   branch has a beta password, the session is instead issued as a temporary
   `0600` `+runscript` file that runs `set_app_beta_password` →
   `app_info_update 1` → `app_info_print` per protected branch so private
   branch metadata is unlocked and dumped (see
   [Password-protected beta branches](#password-protected-beta-branches)).
   Batching all apps into one Steam connection is faster and more reliable than
   one process per app. Before each attempt the service clears the Steam client
   state (`~/Steam`, `~/.steam`) to avoid corrupted-connection failures
   (`rc=254`) caused by stale client state (bad IPv6 checks, stale connection
   caches). If any target is still missing, only the missing targets are
   retried, with backoff (up to 5 attempts).
3. Compares the buildid against a persisted state file. On the first run it
   stores a baseline (no restart). When the buildid changes it updates the
   state and restarts the configured containers **one at a time** via the
   Docker socket.
4. After each `docker restart`, the service tails that container's logs and
   waits (up to `install_timeout` seconds) for the SteamCMD line
   `Success! App '<app_id>' fully installed.` before restarting the next
   container. On timeout it logs a WARNING and continues with the rest.
5. State is persisted to a named volume so restarts of the service itself do
   not cause false-positive container restarts.

## Files

| File                   | Purpose                                              |
|------------------------|------------------------------------------------------|
| `steam_server_watcher.py`| The monitoring application (Python 3.13, PyYAML)     |
| `Dockerfile`           | Multi-stage build: `steamcmd/steamcmd` → `python:3.13-slim-trixie` |
| `docker-compose.yml`   | Service definition (socket, config, state mounts)    |
| `config.yaml`          | Annotated sample configuration                       |
| `setup.sh`             | One-time setup: detects the host's `docker` group GID and writes it to `.env` |
| `.env.example`         | Template for `.env` (holds `DOCKER_GID`, used by `docker-compose.yml`) |

## Deployment

```bash
# Assuming you've cloned this project to the current directory
cd ./steam-server-watcher

# 1) Run the one-time setup: it detects the host's `docker` group GID and
#    writes it to .env (docker-compose.yml uses DOCKER_GID to grant the
#    container permission on the mounted docker socket).
./setup.sh

# 2) Edit config.yaml — replace the example App IDs / branches / container
#    names with your own.
$EDITOR config.yaml

# 3) Build the image.
docker build -t steam-server-watcher:latest .

# 4) Start the stack.
docker compose up -d

# 5) Watch the logs.
docker compose logs -f steam-server-watcher
```

## Verification

```bash
# Confirm the container is healthy and running.
docker compose ps

# Run a single check cycle manually (does not loop) and watch it fetch buildids.
docker run --rm \
  -v "$PWD/config.yaml:/config/config.yaml:ro" \
  -v steam-server-watcher_steam-state:/state \
  steam-server-watcher:latest --once --verbose

# Inspect the persisted state (one file per app/branch).
docker run --rm -v steam-server-watcher_steam-state:/state \
  steam-server-watcher:latest sh -c 'ls -la /state; cat /state/*.buildid'
```

On first run each app logs `first run, baseline stored: ...` and writes a
`/state/app_<id>_<branch>.buildid` file. Subsequent runs log `No update` or,
when a new build lands, `update detected: ... buildid <old> -> <new>` followed
by `restarting container '<name>'` for each configured container.

## Configuration reference

See `config.yaml` for a fully annotated example. Key fields:

- `poll_interval` — global default polling interval in seconds.
- `steamcmd_path` — path to the steamcmd launcher inside the container.
- `state_dir` — directory for persisted buildid state (must match the compose mount).
- `install_timeout` — global default (seconds) to wait, after a restart, for a
  container's log to emit `Success! App '<app_id>' fully installed.` before
  moving to the next container. On timeout a WARNING is logged and the service
  continues. Can be overridden per-app.
- `apps[]` — list of app/branch targets to watch:
  - `app_id` (required) — Steam App ID (integer).
  - `branch` (optional, default `public`) — target branch.
  - `beta_password` (optional) — beta password for a password-protected
    branch (`password` is accepted as an alias; if both are set they must
    match). See
    [Password-protected beta branches](#password-protected-beta-branches).
  - `poll_interval` (optional) — per-app override of the global interval.
  - `install_timeout` (optional) — per-app override of the global install wait.
  - `containers` (optional) — list of Docker container names to restart on
    update, in the order they should be restarted. An empty list means log-only
    (no restart action).

  The same `app_id` may appear more than once (e.g. once on `public` and once
  on a private beta branch); each `(app_id, branch)` pair is watched
  independently with its own state file, poll interval, and container list.
  Duplicate `(app_id, branch)` entries (and state-file collisions) are
  rejected at config-load time.

## Password-protected beta branches

Any app entry may set `beta_password` (alias: `password`) to monitor a
password-protected beta branch. Example (see `config.yaml` example 4):

```yaml
apps:
  - app_id: 2089300
    branch: public
    containers:
      - icarus-server

  - app_id: 2089300
    branch: my-private-beta
    beta_password: "replace-me-with-your-beta-password"
    containers:
      - icarus-server-beta
```

Behaviour and security notes:

- When **any** target has a password, the whole polling cycle is issued via a
  temporary `+runscript` file created with mode `0600` and deleted immediately
  after the steamcmd run — so passwords never appear in process arguments
  (`ps` output) or container logs.
- The runscript emits `set_app_beta_password <app_id> -beta <branch>
  -betapassword <pw>`, `app_info_update 1`, and `app_info_print <app_id>` for
  each protected branch, so the private branch metadata is unlocked and dumped
  independently for every protected branch (including multiple branches of the
  same app).
- Debug logs show the runscript with the password redacted
  (`-betapassword ***`).
- `beta_password` and `password` are interchangeable; if both are present on
  the same entry they must have the same value. Quote numeric passwords in
  YAML (`beta_password: "12345678"`) and treat empty or whitespace-only values
  as "no password".
- If a password-protected target fails to resolve, the service logs a hint to
  verify the password and that the branch permits anonymous SteamCMD queries.

## Notes

- The container runs as the non-root `steam` user (uid 1000).
- The Docker socket is mounted read-write so the service can issue
  `docker restart`. This grants the container control over the host daemon —
  only deploy on hosts you trust.
- The container's `group_add` uses `DOCKER_GID` from `.env` (written by
  `./setup.sh`). It must match the host's `docker` group GID, otherwise the
  in-container `docker` CLI cannot talk to the socket.
- SteamCMD is a 32-bit binary; the image carries the required i386 runtime
  libraries and exposes the 32-bit dynamic loader at `/lib/ld-linux.so.2`.
- `/opt/steamcmd` is owned by the `steam` user. This is required: the SteamCMD
  bootstrap updater self-updates the install tree in place (package cache,
  binaries). If the tree is not writable by the runtime user, every run fails
  with `rc=254` ("Steam unreachable") even though the network is fine. If you
  move the install elsewhere, keep it writable by the `steam` user.
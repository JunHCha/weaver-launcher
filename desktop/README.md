# Weaver desktop (control panel)

Tauri v2 app for macOS. The Weaver server runs as three launchd agents
(`io.github.junhcha.weaver.api`, `.worker`, `.scheduler`; ADR-054); this app
is their control panel. It never runs a server process as its own child:

- **서버 시작** runs `weaver config check --init-directories --json` and then
  `weaver install-agent --config <file>`, which writes the three plists to
  `~/Library/LaunchAgents` and bootstraps them (RunAtLoad, KeepAlive).
- **재시작** runs the same `install-agent`; the server boots out each loaded
  agent and bootstraps it again, with the current executable path and mode.
- **서버 중지** runs `weaver uninstall-agent --process api --process worker
  --process scheduler`: the three agents are booted out and their plists
  removed, so the server stays stopped across reboots and app launches until
  서버 시작 is pressed. Logs and data are kept.
- **Old `weaver run` agent** (`io.github.junhcha.weaver`): `install-agent`
  stops and deletes it. While its plist exists or launchd has it, the panel
  shows it (running or not, pid, its `--config`) and refuses 시작 and 재시작;
  only **옛 agent를 내리고 새로 시작** (two clicks) installs. 서버 중지 never
  touches it.
- An app opened from a disk image (`/Volumes/...`) or translocated by macOS
  (`.../AppTranslocation/...`) refuses to register: the plists would name a
  binary that disappears. Move it to `/Applications` first. When the
  registered plists name another binary than this app's (moved, updated, or a
  mode switch), the panel says so; 재시작 registers the current one.
- Closing the window or quitting the app stops nothing.
- **UI 열기** opens `http://127.0.0.1:8765/` (served by the `api` agent) in a
  second window, which gets no app IPC.

The plist format stays in the server (`weaver.runtime.launchd`). The app's own
launchd use is read-only: `launchctl print gui/<uid>/<label>` per agent.

## What the panel shows

Every 15 seconds (also while a long action such as an image pull runs) the
panel runs `weaver config check --check-llm --json`,
`launchctl print` for each agent and, when the configuration is valid,
`weaver status`. It shows:

- per process: registered (plist present), running with pid, or waiting for a
  restart; launchd's `runs` and the last exit code with the server's meaning
  (1 error such as an unreachable database or an unassigned tailnet address,
  2 bad argument, 3 already running, 78 configuration hold) and, while it is
  not running or exited unsuccessfully, the end of `launchd-<process>.err.log`.
  When `runs` grows between polls the badge says **재시작 반복 중** even if a
  poll catches the process running;
- configuration errors by field; with agents loaded this is **설정 오류로 대기**
  (each process waits and retries about every ten minutes, exit 78);
- the database: connected, `[database] url` missing, unreachable, schema
  behind the code (button: `weaver db migrate`), schema ahead of the code, or
  old SQLite state not imported (the server refuses to start);
- the LLM gate, whether the worker runs, queued, running and held jobs, and
  recent failures (from `weaver status`);
- the end of `weaver-api.log`, `weaver-worker.log`, `weaver-scheduler.log`
  and `launchd-<process>.err.log` under `log_root`.

Old SQLite state is never imported by the app. The panel shows the commands
to run yourself, with the server stopped: first
`weaver db import-sqlite --dry-run --config <file>`, then without `--dry-run`.

## PostgreSQL

The server needs PostgreSQL 17. The repository's `compose.yaml` runs it:

```sh
cd <weaver repository>
cp .env.example .env              # set WEAVER_POSTGRES_PASSWORD
docker compose up -d postgres
```

Then put the password into the configuration's `[database] url`. When the
database is unreachable the panel shows whether Docker is installed and
running, where `compose.yaml` and its `.env` are, and the command to run. If
Docker runs and both files exist, a button runs
`docker compose -f <compose.yaml> up -d postgres`. Without Docker it only
explains. In development mode `compose.yaml` is the repository's; otherwise
set `compose_file` in `desktop.json`.

Server CLI calls run with launchd's environment, not the app's: only
`HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR` and `PATH=/usr/bin:/bin:/usr/sbin:/sbin`,
so a terminal's `WEAVER_DATABASE_URL` or API key variable cannot make the
panel disagree with the agents. Every command has a timeout (reads 60 s,
install/uninstall and migrate 10 min, `docker compose up` 15 min) after which
its process group is killed.

## Configuration

The server's configuration is found as usual: `WEAVER_CONFIG`, then
`$XDG_CONFIG_HOME/weaver/config.toml`, then `~/.config/weaver/config.toml`.
An app opened from Finder sees none of the shell's variables. If no file
exists, the panel creates nothing: it shows the paths it would use and a
**설정 만들기** button. To keep using a configuration elsewhere, symlink it to
the shown path instead. On the button the app writes `config.toml.partial` with the vault at
`~/Documents/Weaver Vault`, data under `~/Library/Application Support/Weaver`,
`[llm] api_key_file = <config dir>/anthropic-api-key` and
`[database] url` with the placeholder password
`REPLACE_WITH_WEAVER_POSTGRES_PASSWORD`, lets the server validate it with
`weaver config check --init-directories --json` and renames it into place
only on success. An existing configuration is never rewritten.

launchd passes no shell environment to the agents, so the Anthropic key goes
in a file (`chmod 600`), not `ANTHROPIC_API_KEY`:

```sh
umask 077; pbpaste > ~/.config/weaver/anthropic-api-key
```

## Development mode

The app's settings are `desktop.json` next to `config.toml` (each key can be
overridden by an environment variable when the app is started from a
terminal):

```json
{
  "dev_repo": "/Users/me/src/weaver",
  "uv": "/Users/me/.local/bin/uv",
  "compose_file": "/Users/me/src/weaver/compose.yaml"
}
```

| key | variable | meaning |
| --- | --- | --- |
| `dev_repo` | `WEAVER_DESKTOP_DEV_REPO` | repository root; turns on development mode |
| `uv` | `WEAVER_DESKTOP_UV` | absolute uv path (searched in `~/.local/bin`, `~/.cargo/bin`, `/opt/homebrew/bin`, `/usr/local/bin` when absent) |
| `compose_file` | `WEAVER_DESKTOP_COMPOSE` | compose.yaml with the postgres service |

In development mode every server command is
`uv run --no-sync --project <repo>/server python -m weaver.app ...` instead of the
bundled binary. `--no-sync` keeps the panel from ever syncing or re-locking the
venv the agents run from; run `uv sync --project server --locked` yourself
(the panel refuses development mode while `server/.venv` is missing). If the
development setting breaks (repository or uv gone), 서버 중지 still runs the
interpreter the plists name, or shows the `launchctl bootout` commands. `install-agent` writes the interpreter it runs under into the
plists, here `<repo>/server/.venv/bin/python` with `weaver` installed
editable, so after changing server code press **재시작**; nothing is rebuilt.
Switching between modes also takes effect with 재시작.

## Build

Requires Rust (stable), Node 22, pnpm 10.4 and uv. From the repository root:

```sh
pnpm --dir desktop install --frozen-lockfile
pnpm --dir desktop build          # frozen server + web/out + tauri build
```

`scripts/build-sidecar.sh` freezes the server with PyInstaller into
`src-tauri/server/weaver-server` (bundled as `Resources/server`) and builds
`web/out` (bundled as `Resources/web`). The agents run
`<Resources>/server/weaver-server -m weaver.app <process> --config <file>`;
`scripts/sidecar_entry.py` accepts that `-m weaver.app` prefix and points the
api at `Resources/web` through `WEAVER_WEB_DIR`. Because the plists name the
binary inside the app, press 재시작 after moving or updating the app.

Output: `desktop/src-tauri/target/release/bundle/macos/Weaver.app` and `dmg/`.
Ad-hoc signed by default (`signingIdentity: "-"`); set
`APPLE_SIGNING_IDENTITY` and the notarization variables to sign.

## Tests

The panel's logic (`src-tauri/src/control.rs`) runs every process through a
`Host` trait; the tests use a fake host and never run launchctl, docker or
the server. The bundle resources are not needed for tests:

```sh
pnpm --dir desktop test
# or: cd desktop/src-tauri && TAURI_CONFIG='{"bundle":{"resources":[]}}' cargo test
```

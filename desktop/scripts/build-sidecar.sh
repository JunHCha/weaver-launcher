#!/usr/bin/env bash
# Freeze the Weaver server (PyInstaller onedir, no per-launch unpacking) into
# src-tauri/server, bundled as a Tauri resource, and build the static web UI
# the api process serves from Resources/web. Run from anywhere.
#
# The app never starts this binary as a child process: `weaver-server
# install-agent` writes LaunchAgents whose ProgramArguments are
# `<weaver-server> -m weaver.app api|worker|scheduler --config <file>`
# (sidecar_entry.py accepts that `-m weaver.app` prefix).
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
repo="$(cd "$here/.." && pwd)"
work="$here/build/pyinstaller"

pnpm --dir "$repo/web" install --frozen-lockfile
pnpm --dir "$repo/web" build

uv sync --project "$repo/server" --locked
mkdir -p "$work"
# --collect-data: SQL migrations and other package files read at runtime.
# --collect-all psycopg_binary: libpq, which psycopg imports dynamically.
uv run --project "$repo/server" --python 3.12 --with 'pyinstaller==6.21.0' \
  pyinstaller --noconfirm --clean --onedir \
  --name weaver-server \
  --collect-submodules weaver \
  --collect-data weaver \
  --collect-all psycopg_binary \
  --workpath "$work/work" --specpath "$work" --distpath "$work/dist" \
  "$here/scripts/sidecar_entry.py"

rm -rf "$here/src-tauri/server"
cp -R "$work/dist/weaver-server" "$here/src-tauri/server"
exe="$here/src-tauri/server/weaver-server"
# The commands the control panel and the LaunchAgents use must resolve.
for command in "config check" "status" "install-agent" "uninstall-agent" \
  "db migrate" "api" "worker" "scheduler"; do
  # shellcheck disable=SC2086 # split the subcommand words on purpose
  "$exe" -m weaver.app $command --help >/dev/null
done
echo "sidecar: $exe"
du -sh "$here/src-tauri/server"

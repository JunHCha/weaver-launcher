"""PyInstaller entry point: the frozen binary behaves like `python -m weaver.app`.

`weaver install-agent` writes `<sys.executable> -m weaver.app <process> ...`
into each LaunchAgent's ProgramArguments. Frozen, `sys.executable` is this
binary, so a leading `-m weaver.app` is accepted and dropped.

The api serves the web UI bundled next to the server in the app's Resources
(`Resources/web`, beside `Resources/server/weaver-server`) unless
WEAVER_WEB_DIR is already set; launchd passes no such variable to the agent.
"""

import os
import sys
from pathlib import Path

from weaver.app import main

MODULE_PREFIX = ["-m", "weaver.app"]


def _arguments(argv: list[str]) -> list[str]:
    return argv[2:] if argv[:2] == MODULE_PREFIX else argv


def _bundled_web_dir() -> None:
    web = Path(sys.executable).resolve().parent.parent / "web"
    if "WEAVER_WEB_DIR" not in os.environ and web.is_dir():
        os.environ["WEAVER_WEB_DIR"] = str(web)


if __name__ == "__main__":
    _bundled_web_dir()
    sys.exit(main(_arguments(sys.argv[1:])))

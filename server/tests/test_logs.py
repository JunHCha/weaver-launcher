"""Foreground stderr selection, formatting and privacy with isolated handlers.

Each process writes its own rotating file in ``log_root``: ``run`` keeps
``weaver.log`` (the file ``/api/logs`` reads) and the worker and scheduler
write ``weaver-worker.log`` and ``weaver-scheduler.log``.
"""

import io
import logging
import sys

import pytest

from weaver.runtime.logs import configure_logging, log_name


@pytest.mark.parametrize(
    "tty,supervised,override,expected",
    [
        (True, False, None, True),
        (False, False, None, False),
        (True, True, None, False),
        (False, True, None, False),
        (False, True, True, True),
        (True, False, False, False),
    ],
)
def test_console_policy(tmp_path, monkeypatch, tty, supervised, override, expected):
    stream = io.StringIO()
    monkeypatch.setattr(stream, "isatty", lambda: tty)
    monkeypatch.setattr(sys, "stderr", stream)
    if supervised:
        monkeypatch.setenv("WEAVER_SUPERVISED", "1")
    else:
        monkeypatch.delenv("WEAVER_SUPERVISED", raising=False)
    weaver = logging.getLogger("weaver")
    saved, level, hook = list(weaver.handlers), weaver.level, sys.excepthook
    # Keep pytest's/global caller's handlers alive across configuration.
    weaver.handlers = []
    try:
        path = configure_logging(tmp_path, console=override)
        # Reconfiguration must replace handlers, avoiding duplicated output.
        configure_logging(tmp_path, console=override)
        try:
            raise ValueError("synthetic-private-source")
        except ValueError:
            logging.getLogger("weaver.runtime").warning(
                "safe event", exc_info=True, stack_info=True
            )
        file_text = path.read_text()
        assert file_text.count("safe event") == 1
        assert "synthetic-private-source" not in file_text
        assert "Traceback" not in file_text and "Stack" not in file_text
        assert stream.getvalue() == (file_text if expected else "")
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        for handler in weaver.handlers:
            handler.close()
        weaver.handlers = saved
        weaver.setLevel(level)
        sys.excepthook = hook


@pytest.mark.parametrize("process", ["api", "worker", "scheduler"])
def test_each_server_process_exposes_the_console_override(process):
    from typer.testing import CliRunner

    from weaver.app import cli

    result = CliRunner().invoke(cli, [process, "--help"], color=False)
    assert result.exit_code == 0
    assert "console" in result.stdout and "no-console" in result.stdout


@pytest.mark.parametrize(
    "option,expected", [(None, None), ("--console", True), ("--no-console", False)]
)
def test_the_worker_passes_the_console_override(
    database, tmp_path, monkeypatch, option, expected
):
    from typer.testing import CliRunner

    import weaver.app
    import weaver.runtime.logs
    from weaver.jobs.worker import WorkerLock

    calls = []

    def configure(path, *, process=None, console):
        calls.append((process, console))
        return path / "weaver-worker.log"

    monkeypatch.setattr(weaver.runtime.logs, "configure_logging", configure)
    roots = ("archive_root", "vault_root", "state_root", "log_root")
    for key in roots:
        (tmp_path / key).mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(f'{key} = "{key}"' for key in roots)
        + f'\n[database]\nurl = "{database.url}"\n'
    )
    # Another worker holds the lock: the command stops right after logging is set.
    with WorkerLock(database.url):
        result = CliRunner().invoke(
            weaver.app.cli,
            ["worker", "--config", str(config)] + ([option] if option else []),
        )
    assert result.exit_code == 3, result.output
    assert calls == [("worker", expected)]


def test_each_process_writes_its_own_log_file(tmp_path):
    weaver = logging.getLogger("weaver")
    saved, level, hook = list(weaver.handlers), weaver.level, sys.excepthook
    weaver.handlers = []
    try:
        worker = configure_logging(tmp_path, process="worker", console=False)
        logging.getLogger("weaver.worker").warning("from the worker")
        run = configure_logging(tmp_path, console=False)
        logging.getLogger("weaver.runtime").warning("from run")
    finally:
        for handler in weaver.handlers:
            handler.close()
        weaver.handlers = saved
        weaver.setLevel(level)
        sys.excepthook = hook

    assert (worker.name, run.name) == ("weaver-worker.log", "weaver.log")
    assert "from the worker" in worker.read_text()
    assert "from the worker" not in run.read_text()
    assert log_name("scheduler") == "weaver-scheduler.log"
    with pytest.raises(ValueError):
        log_name("../escape")

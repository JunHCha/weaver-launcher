"""LaunchAgent plists (one per server process), fake launchctl and CLI wiring.

Each of ``api``, ``worker`` and ``scheduler`` is its own agent with absolute
paths, a restart limit and a configuration-error hold. Installing removes the
agent of the old ``weaver run``. Offline, the worker archives and parses but
closes the LLM gate with the reason, and ``weaver status`` shows it from the
database.
"""

import hashlib
import json
import logging
import logging.handlers
import plistlib
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from server.tests.harness.loop import capture
from server.tests.harness.loop import start as start_worker
from typer.testing import CliRunner

from weaver.app import cli
from weaver.archive import ArchiveIndex
from weaver.config import load_config
from weaver.jobs.worker import WorkerLock
from weaver.llm.errors import RateLimited
from weaver.runtime import launchd
from weaver.schema import Manifest
from weaver.work.assemble import Plugins
from weaver.work.followups import enqueue_wiki
from weaver.work.gate import LlmStatus

ROOT = Path(__file__).resolve().parents[2]
ROOTS = ("archive_root", "vault_root", "state_root", "log_root")
CAP = "cap_01ARZ3NDEKTSV4RRFFQ69G5FA0"


def write_config(tmp_path: Path, extra: str = "") -> Path:
    config = tmp_path / "config.toml"
    config.write_text("\n".join(f'{k} = "{k}"' for k in ROOTS) + "\n" + extra)
    for key in ROOTS:
        (tmp_path / key).mkdir(exist_ok=True)
    return config


class FakeLaunchctl:
    """Models a job being loaded or not; print/bootout/bootstrap only."""

    def __init__(
        self,
        *,
        loaded: bool = False,
        stdout: str = "",
        bootout_rc: int = 0,
        bootstrap_failures: int = 0,
        bootstrap_rc: int = 5,
    ) -> None:
        self.calls: list[list[str]] = []
        self.loaded, self.stdout = loaded, stdout
        self.bootout_rc = bootout_rc
        self.bootstrap_failures, self.bootstrap_rc = bootstrap_failures, bootstrap_rc

    def __call__(self, args):
        self.calls.append(list(args))
        rc, out = 0, ""
        if args[0] == "print":
            rc, out = (0, self.stdout) if self.loaded else (113, "")
        elif args[0] == "bootout":
            rc = self.bootout_rc
            if rc == 0:
                self.loaded = False
        elif args[0] == "bootstrap":
            if self.bootstrap_failures:
                self.bootstrap_failures -= 1
                rc = self.bootstrap_rc
            else:
                self.loaded = True
        return subprocess.CompletedProcess(args, rc, out, "")


@pytest.fixture
def fake_launchctl(monkeypatch):
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "run_launchctl", fake)
    return fake


@pytest.fixture
def restore_logging():
    root = logging.getLogger("weaver")
    handlers, level, hook = list(root.handlers), root.level, sys.excepthook
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    sys.excepthook = hook


def render(tmp_path: Path, process: str = "worker") -> bytes:
    return launchd.render_plist(
        python=tmp_path / ".venv" / "bin" / "python",
        config_file=tmp_path / "config.toml",
        log_root=tmp_path / "logs",
        working_directory=tmp_path / "state",
        process=process,
    )


@pytest.mark.parametrize("process", launchd.PROCESSES)
def test_plist_uses_absolute_paths_and_restart_limits(tmp_path, process):
    job = plistlib.loads(render(tmp_path, process))
    assert job["Label"] == f"io.github.junhcha.weaver.{process}"
    assert job["ProgramArguments"] == [
        str(tmp_path / ".venv" / "bin" / "python"),
        "-m",
        "weaver.app",
        process,
        "--config",
        str(tmp_path / "config.toml"),
    ]
    assert job["KeepAlive"] == {"SuccessfulExit": False}
    assert job["ThrottleInterval"] == 30
    assert job["ExitTimeOut"] == 300  # above the 120 s LLM deadline
    assert job["EnvironmentVariables"]["WEAVER_SUPERVISED"] == "1"
    assert job["RunAtLoad"] is True
    assert job["StandardOutPath"] == str(
        tmp_path / "logs" / f"launchd-{process}.out.log"
    )
    assert job["StandardErrorPath"] == str(
        tmp_path / "logs" / f"launchd-{process}.err.log"
    )
    assert "PATH" not in job["EnvironmentVariables"]
    assert not any("KEY" in name for name in job["EnvironmentVariables"])
    with pytest.raises(ValueError):
        launchd.render_plist(
            python=Path("python"),
            config_file=tmp_path,
            log_root=tmp_path,
            working_directory=tmp_path,
        )


@pytest.mark.skipif(shutil.which("plutil") is None, reason="macOS plutil only")
def test_plist_passes_plutil_lint(tmp_path):
    path = tmp_path / "agent.plist"
    path.write_bytes(render(tmp_path))
    result = subprocess.run(
        ["plutil", "-lint", str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout


def test_install_and_uninstall_with_fake_launchctl(tmp_path, monkeypatch):
    fake = FakeLaunchctl(loaded=True)
    monkeypatch.setattr(launchd.os, "getuid", lambda: 501)
    label = launchd.label_of("worker")
    job = f"gui/501/{label}"
    target = launchd.install(
        render(tmp_path),
        home=tmp_path,
        launchctl=fake,
        sleep=lambda s: None,
        label=label,
    )
    assert target == tmp_path / f"Library/LaunchAgents/{label}.plist"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert fake.calls == [
        ["print", job],
        ["bootout", job],
        ["print", job],
        ["bootstrap", "gui/501", str(target)],
    ]
    assert launchd.uninstall(home=tmp_path, launchctl=fake, label=label) is True
    assert not target.exists() and not fake.loaded
    assert launchd.uninstall(home=tmp_path, launchctl=fake, label=label) is False


def test_uninstall_keeps_plist_when_bootout_fails(tmp_path):
    fake = FakeLaunchctl()
    target = launchd.install(render(tmp_path), home=tmp_path, launchctl=fake)
    fake.bootout_rc = 5
    with pytest.raises(launchd.LaunchdError, match="bootout exited 5"):
        launchd.uninstall(home=tmp_path, launchctl=fake)
    assert target.exists() and fake.loaded


def test_bootstrap_is_retried_once(tmp_path):
    sleeps = []
    fake = FakeLaunchctl(bootstrap_failures=1)
    launchd.install(
        render(tmp_path), home=tmp_path, launchctl=fake, sleep=sleeps.append
    )
    assert [c[0] for c in fake.calls].count("bootstrap") == 2 and fake.loaded
    assert sleeps == [1.0]


def test_install_reports_bootstrap_failure(tmp_path):
    with pytest.raises(launchd.LaunchdError, match="bootstrap exited 5"):
        launchd.install(
            render(tmp_path),
            home=tmp_path,
            launchctl=FakeLaunchctl(bootstrap_failures=2),
            sleep=lambda s: None,
        )


def test_status_extracts_state_lines_only():
    out = "gui/501/x = {\n\tstate = running\n\tpid = 42\n\tpath = /p\n}\n"
    assert launchd.status(launchctl=FakeLaunchctl(loaded=True, stdout=out)) == (
        "state = running\npid = 42"
    )
    assert launchd.status(launchctl=FakeLaunchctl()) == "not loaded"


def test_cli_install_print_and_uninstall(tmp_path, monkeypatch, fake_launchctl):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = write_config(tmp_path)
    legacy = launchd.plist_path(tmp_path)  # the old `weaver run` agent
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old")
    runner = CliRunner()
    printed = runner.invoke(cli, ["install-agent", "--config", str(config), "--print"])
    assert printed.exit_code == 0, printed.output
    jobs = [
        plistlib.loads(part.encode() + b"</plist>\n")
        for part in printed.stdout.split("</plist>\n")
        if part.strip()
    ]
    assert [job["ProgramArguments"][3] for job in jobs] == list(launchd.PROCESSES)
    for job in jobs:
        assert job["ProgramArguments"][0] == str(Path(sys.executable).absolute())
        assert job["ProgramArguments"][-1] == str(config.resolve())
    assert fake_launchctl.calls == []

    # No key file: launchd has no shell environment, so the LLM is skipped.
    assert "LLM stage will be skipped (api_key_env_unset)" in printed.stderr
    installed = runner.invoke(cli, ["install-agent", "--config", str(config)])
    assert installed.exit_code == 0, installed.output
    assert not legacy.exists()
    for process in launchd.PROCESSES:
        assert launchd.plist_path(tmp_path, launchd.label_of(process)).is_file()
    only = runner.invoke(
        cli, ["install-agent", "--config", str(config), "--process", "scheduler"]
    )
    assert only.exit_code == 0 and only.output.count("Installed") == 1
    removed = runner.invoke(cli, ["uninstall-agent"])
    assert removed.exit_code == 0 and "Removed 3 LaunchAgents" in removed.output


def test_the_worker_refuses_a_second_instance(database, tmp_path, restore_logging):
    config = write_config(tmp_path, f'[database]\nurl = "{database.url}"\n')
    with WorkerLock(database.url):
        result = CliRunner().invoke(cli, ["worker", "--config", str(config)])
    assert result.exit_code == 3
    log = (tmp_path / "log_root" / "weaver-worker.log").read_text()
    assert "another worker" in log
    assert stat.S_IMODE(
        (tmp_path / "log_root" / "weaver-worker.log").stat().st_mode
    ) == (0o600)


def test_an_offline_worker_archives_and_parses_and_reports_the_gate(
    database, tmp_path, caplog, fake_launchctl
):
    body = "합성 공유 텍스트: 아무 일정도 없는 인사".encode()
    raw = json.loads((ROOT / "schema" / "examples" / "Manifest.json").read_text())
    raw |= {"sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
    path = write_config(tmp_path, f'[database]\nurl = "{database.url}"\n')
    config = load_config(path, environ={})
    with caplog.at_level(logging.DEBUG):
        capture(config, database, Manifest.model_validate(raw), body)
        server = start_worker(config, database, Plugins(), environ={})
        server.tick()
    assert ArchiveIndex(database).stored_capture(CAP) is not None
    with database.connection() as conn:
        stages = dict(
            (row["stage"], row["state"])
            for row in conn.execute(
                "SELECT DISTINCT ON (stage) stage, state FROM pipeline_stage_run"
                " ORDER BY stage, attempt DESC"
            )
        )
    assert stages["interpret"] == "done" and stages["summarize"] == "waiting"
    result = CliRunner().invoke(cli, ["status", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert '"reason": "api_key_env_unset"' in result.output
    assert '"state": "closed"' in result.output
    text = body.decode()
    assert all(text not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "backend,wiki_call",
    [("claude_cli", True), ("codex_cli", True), ("anthropic", False)],
)
def test_a_backend_limit_schedule_is_visible_in_cli_status(
    database, tmp_path, monkeypatch, fake_launchctl, backend, wiki_call
):
    """A rate limit closes the gate for five minutes (the CLI's own client, or
    the Wiki job for an API backend) and ``weaver status`` shows until when."""
    path = write_config(
        tmp_path, f'[llm]\nbackend = "{backend}"\n[database]\nurl = "{database.url}"\n'
    )
    config = load_config(path, environ={})
    monkeypatch.setattr(
        "weaver.work.assemble.llm_status", lambda *_: LlmStatus(True, "configured")
    )
    server = start_worker(config, database, Plugins(), environ={})

    def limited():
        if wiki_call:
            # The subscription client's own limit, through the gated client.
            server.services.llm.client = Limited()  # type: ignore[assignment]
            from weaver.llm.policy import provenance_scope

            with provenance_scope(["synthetic"]):
                server.services.llm.generate_text("wiki.compile_batch", "s", "u")
        raise RateLimited()

    class Limited:
        def generate_text(self, task, system, user):
            raise RateLimited()

    class Wiki:
        def run(self):
            limited()

        def settles_at(self):
            return None

    server.services.llm.policy = None
    server.services.wiki.wiki = Wiki()  # type: ignore[assignment]
    with database.uow() as uow:
        enqueue_wiki(uow)
    server.drain()
    result = CliRunner().invoke(cli, ["status", "--config", str(path)])
    assert result.exit_code == 0, result.output
    report = json.loads(
        result.output[result.output.index("{") : result.output.rindex("}") + 1]
    )
    assert report["llm_gate"]["reason"] == RateLimited.code
    resume = datetime.fromisoformat(report["llm_gate"]["resume_at"])
    assert resume == database.clock() + timedelta(seconds=300)


def test_cli_install_with_private_key_file_has_no_llm_warning(
    tmp_path, monkeypatch, fake_launchctl
):
    monkeypatch.setenv("HOME", str(tmp_path))
    key = tmp_path / "anthropic.key"
    key.write_text("sk-test\n")
    key.chmod(0o600)
    config = write_config(tmp_path, f'[llm]\napi_key_file = "{key}"\n')
    result = CliRunner().invoke(
        cli, ["install-agent", "--config", str(config), "--print"]
    )
    assert result.exit_code == 0
    assert "Warning" not in result.stderr


def test_install_refuses_invalid_config_with_ex_config(tmp_path, fake_launchctl):
    (tmp_path / "config.toml").write_text('archive_root = "x"\n')
    result = CliRunner().invoke(
        cli, ["install-agent", "--config", str(tmp_path / "config.toml")]
    )
    assert result.exit_code == 78
    assert fake_launchctl.calls == []


@pytest.mark.parametrize("process", launchd.PROCESSES)
def test_config_error_under_launchd_waits_before_exit(tmp_path, monkeypatch, process):
    import time

    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setenv("WEAVER_SUPERVISED", "1")
    (tmp_path / "config.toml").write_text("not toml [")
    result = CliRunner().invoke(
        cli, [process, "--config", str(tmp_path / "config.toml")]
    )
    assert result.exit_code == 78
    assert slept == [launchd.CONFIG_ERROR_HOLD_SECONDS]
    assert "invalid TOML" in result.stderr


def test_logging_attaches_only_to_weaver_loggers(tmp_path):
    from weaver.runtime.logs import configure_logging

    weaver = logging.getLogger("weaver")
    saved, hook = list(weaver.handlers), sys.excepthook
    try:
        path = configure_logging(tmp_path / "logs")
        logging.getLogger("httpx").warning("GET https://example.invalid")
        logging.getLogger("weaver.runtime").info("weaver line")
        for handler in weaver.handlers:
            handler.flush()
        text = path.read_text()
        assert "weaver line" in text and "example.invalid" not in text
        assert logging.getLogger("httpx").level == logging.WARNING
        assert not any(
            isinstance(h, logging.handlers.RotatingFileHandler)
            for h in logging.getLogger().handlers
        )
    finally:
        for handler in list(weaver.handlers):
            weaver.removeHandler(handler)
            handler.close()
        for handler in saved:
            weaver.addHandler(handler)
        weaver.setLevel(logging.NOTSET)
        sys.excepthook = hook


def test_plist_persists_backend_override(tmp_path):
    plist = launchd.render_plist(
        python=tmp_path / "python",
        config_file=tmp_path / "config.toml",
        log_root=tmp_path,
        working_directory=tmp_path,
        llm_backend="codex_cli",
    )
    assert plistlib.loads(plist)["ProgramArguments"][-2:] == ["--llm", "codex_cli"]
    with pytest.raises(ValueError):  # only the worker calls the LLM
        launchd.render_plist(
            python=tmp_path / "python",
            config_file=tmp_path / "config.toml",
            log_root=tmp_path,
            working_directory=tmp_path,
            process="api",
            llm_backend="codex_cli",
        )

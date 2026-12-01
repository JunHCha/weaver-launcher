"""Configuration uses temporary directories and fake environments only."""

import os
from pathlib import Path

import pytest

from weaver.config import (
    ConfigError,
    ReferenceVault,
    load_config,
    reference_clone_dir,
)

ROOTS = ("archive_root", "vault_root", "state_root", "log_root")


def write_config(tmp_path: Path, extra: str = "", *, create: bool = True) -> Path:
    config = tmp_path / "config.toml"
    config.write_text("\n".join(f'{key} = "{key}"' for key in ROOTS) + "\n" + extra)
    if create:
        for key in ROOTS:
            (tmp_path / key).mkdir(exist_ok=True)
    return config


def test_normalized_shared_settings(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    config = load_config(path, environ={})
    assert config.archive_root == (tmp_path / "archive_root").resolve()
    assert config.vault_root == (tmp_path / "vault_root").resolve()
    assert config.llm.backend == "anthropic"
    assert config.spinner.llm is config.llm


@pytest.mark.parametrize(
    "backend", ["none", "anthropic", "agent_sdk", "claude_cli", "openai_compatible"]
)
def test_backends_do_not_read_credentials(tmp_path: Path, backend: str) -> None:
    path = write_config(
        tmp_path, f'[llm]\nbackend = "{backend}"\napi_key_env = "FAKE_KEY"\n'
    )
    config = load_config(path, environ={"FAKE_KEY": "sensitive-value"})
    assert config.llm.backend == backend
    assert config.llm.api_key_env == "FAKE_KEY"
    assert "sensitive-value" not in repr(config)


@pytest.mark.parametrize(
    "replacement",
    [
        "archive_root = 1",
        "archive_root = true",
        "archive_root = []",
        'archive_root = ""',
        'archive_root = "$HOME/data"',
    ],
)
def test_bad_path_types(tmp_path: Path, replacement: str) -> None:
    path = write_config(tmp_path)
    path.write_text(
        path.read_text().replace('archive_root = "archive_root"', replacement)
    )
    with pytest.raises(ConfigError, match="archive_root"):
        load_config(path, environ={})


@pytest.mark.parametrize(
    "extra",
    [
        '[llm]\nbackend = "secret-unknown"',
        "[llm]\nbackend = 1",
        'llm = "secret-value"',
        '[llm]\napi_key = "secret-value"',
        '[llm]\napi_key_env = "secret-value!"',
        '[llm]\nextra = "secret-value"',
        'typo = "secret-value"',
    ],
)
def test_reject_invalid_settings_without_values(tmp_path: Path, extra: str) -> None:
    path = write_config(tmp_path, extra)
    with pytest.raises(ConfigError) as error:
        load_config(path, environ={})
    assert "secret-" not in str(error.value)
    assert error.value.__cause__ is None


def test_missing_field_and_parse_errors_are_safe(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    path.write_text('archive_root = "secret-value"\n')
    with pytest.raises(ConfigError, match="missing"):
        load_config(path, environ={})
    path.write_text('api_key = "secret-value" invalid')
    with pytest.raises(ConfigError) as error:
        load_config(path, environ={})
    assert "secret-value" not in str(error.value)


def test_selection_priority(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    xdg = tmp_path / "xdg"
    (xdg / "weaver").mkdir(parents=True)
    (xdg / "weaver" / "config.toml").write_text("invalid")
    env = {"WEAVER_CONFIG": str(path), "XDG_CONFIG_HOME": str(xdg)}
    assert load_config(environ=env).config_file == path
    assert load_config(path, environ={"WEAVER_CONFIG": "/missing"}).config_file == path
    with pytest.raises(ConfigError, match="TOML"):
        load_config(environ={"XDG_CONFIG_HOME": str(xdg)})


def test_default_location_and_home_expansion(tmp_path: Path) -> None:
    folder = tmp_path / ".config" / "weaver"
    folder.mkdir(parents=True)
    path = write_config(folder)
    path.write_text(
        path.read_text().replace(
            'archive_root = "archive_root"', 'archive_root = "~/archive"'
        )
    )
    (tmp_path / "archive").mkdir()
    config = load_config(environ={"HOME": str(tmp_path)})
    assert config.archive_root == tmp_path / "archive"
    assert config.config_file == path


@pytest.mark.parametrize("private", ["archive_root", "state_root", "log_root"])
@pytest.mark.parametrize("kind", ["nested", "ancestor", "alias", "home"])
def test_reject_overlap(tmp_path: Path, private: str, kind: str) -> None:
    path = write_config(tmp_path)
    if kind == "nested":
        target = tmp_path / "vault_root" / "nested"
        target.mkdir()
    elif kind == "ancestor":
        target = tmp_path
    elif kind == "alias":
        target = tmp_path / "alias"
        target.symlink_to(tmp_path / "vault_root", target_is_directory=True)
    else:
        target = tmp_path / "vault_root"
    value = "~/vault_root" if kind == "home" else str(target)
    path.write_text(
        path.read_text().replace(f'{private} = "{private}"', f'{private} = "{value}"')
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(path, environ={"HOME": str(tmp_path)})


@pytest.mark.parametrize("private", ["archive_root", "state_root", "log_root"])
def test_private_roots_cannot_overlap_vault(tmp_path: Path, private: str) -> None:
    path = write_config(tmp_path)
    path.write_text(
        path.read_text().replace(
            f'{private} = "{private}"', f'{private} = "vault_root"'
        )
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(path, environ={})


def test_missing_directories_require_explicit_initialization(tmp_path: Path) -> None:
    path = write_config(tmp_path, create=False)
    with pytest.raises(ConfigError, match="exist"):
        load_config(path, environ={})
    assert not (tmp_path / "archive_root").exists()
    config = load_config(path, environ={}, init_directories=True)
    marker = config.archive_root / "existing.txt"
    marker.write_text("preserve")
    load_config(path, environ={}, init_directories=True)
    assert marker.read_text() == "preserve"


def test_all_validation_precedes_creation(tmp_path: Path) -> None:
    path = write_config(tmp_path, create=False)
    path.write_text(
        path.read_text().replace(
            'archive_root = "archive_root"', 'archive_root = "vault_root/nested"'
        )
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(path, environ={}, init_directories=True)
    assert not (tmp_path / "vault_root").exists()


def test_file_instead_of_directory(tmp_path: Path) -> None:
    path = write_config(tmp_path, create=False)
    (tmp_path / "log_root").write_text("existing")
    with pytest.raises(ConfigError, match="directory"):
        load_config(path, environ={}, init_directories=True)
    assert not (tmp_path / "archive_root").exists()


def test_unwritable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_config(tmp_path)
    monkeypatch.setattr(os, "access", lambda *_args: False)
    with pytest.raises(ConfigError, match="writable"):
        load_config(path, environ={})


def test_missing_configuration(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="read"):
        load_config(tmp_path / "missing.toml", environ={})


def test_cwd_and_field_environment_do_not_change_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    config = load_config(path, environ={"WEAVER_ARCHIVE_ROOT": "/ignored"})
    assert config.archive_root == tmp_path / "archive_root"


def test_cli_check_and_explicit_initialization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from weaver.app import main

    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_config(tmp_path, create=False)
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(path)])
    assert error.value.code == 78  # EX_CONFIG
    assert not (tmp_path / "archive_root").exists()
    assert main(["config", "check", "--config", str(path), "--init-directories"]) == 0
    assert main(["config", "check", "--config", str(path)]) == 0
    assert "valid" in capsys.readouterr().out


def test_example_configuration(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "config.example.toml"
    path = tmp_path / "config.toml"
    path.write_bytes(example.read_bytes())
    config = load_config(path, environ={}, init_directories=True)
    assert config.llm.backend == "anthropic"
    assert config.archive_root.is_dir()


def test_unwritable_initialization_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, create=False)
    monkeypatch.setattr(os, "access", lambda *_args: False)
    with pytest.raises(ConfigError, match="writable"):
        load_config(path, environ={}, init_directories=True)
    assert not (tmp_path / "archive_root").exists()


def test_invalid_encoding_is_redacted(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes(b'key = "secret-value"\xff')
    with pytest.raises(ConfigError) as error:
        load_config(path, environ={})
    assert "secret-value" not in str(error.value)


def test_reject_symlink_loop_without_leaking_value(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    (tmp_path / "secret-loop").symlink_to(tmp_path / "secret-loop")
    path.write_text(
        path.read_text().replace(
            'archive_root = "archive_root"', 'archive_root = "secret-loop"'
        )
    )
    with pytest.raises(ConfigError) as error:
        load_config(path, environ={})
    assert "secret-loop" not in str(error.value)


def test_permission_bits_are_checked_on_real_directory(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    root = tmp_path / "archive_root"
    root.chmod(0o500)
    try:
        if os.access(root, os.W_OK):
            pytest.skip("current user bypasses directory write permissions")
        with pytest.raises(ConfigError, match="writable"):
            load_config(path, environ={})
    finally:
        root.chmod(0o700)


def test_private_roots_may_nest(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    path.write_text(
        path.read_text().replace(
            'log_root = "log_root"', 'log_root = "state_root/logs"'
        )
    )
    config = load_config(path, environ={}, init_directories=True)
    assert config.log_root.parent == config.state_root


def test_relative_xdg_root_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="absolute"):
        load_config(environ={"HOME": str(tmp_path), "XDG_CONFIG_HOME": "relative"})


_BOUNDARY_PAIRS = [
    (public, other) for public in ("vault_root",) for other in ROOTS if other != public
]


@pytest.mark.parametrize(("public", "other"), _BOUNDARY_PAIRS)
@pytest.mark.parametrize("preexisting", [True, False])
def test_case_insensitive_boundary_aliases(
    tmp_path: Path, public: str, other: str, preexisting: bool
) -> None:
    probe = tmp_path / "case-probe"
    probe.mkdir()
    alias = tmp_path / "CASE-PROBE"
    if not alias.exists() or not alias.samefile(probe):
        pytest.skip("requires a case-insensitive filesystem")
    path = write_config(tmp_path, create=False)
    root = tmp_path / "protected"
    if preexisting:
        root.mkdir()
    path.write_text(
        path.read_text()
        .replace(f'{public} = "{public}"', f'{public} = "protected"')
        .replace(f'{other} = "{other}"', f'{other} = "Protected/nested"')
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(path, environ={}, init_directories=True)
    if preexisting:
        assert not (root / "nested").exists()


@pytest.mark.parametrize(("public", "other"), _BOUNDARY_PAIRS)
def test_firmlink_boundary_aliases(tmp_path: Path, public: str, other: str) -> None:
    alias = Path("/System/Volumes/Data") / str(tmp_path.resolve()).lstrip("/")
    if not alias.exists() or not alias.samefile(tmp_path):
        pytest.skip("requires the macOS data-volume firmlink")
    path = write_config(tmp_path)
    target = alias / public / "nested"
    path.write_text(
        path.read_text().replace(f'{other} = "{other}"', f'{other} = "{target}"')
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(path, environ={}, init_directories=True)
    assert not target.exists()


@pytest.mark.parametrize(
    ("value", "env", "message"),
    [
        ("~/private", {}, "home expansion requires absolute HOME"),
        ("~/private", {"HOME": "relative"}, "home expansion requires absolute HOME"),
        ("~bob/private", {}, "named-user home expansion is unsupported"),
        ("$HOME/private", {}, "expected a nonempty path without variables"),
    ],
)
def test_specific_path_errors_are_preserved(
    tmp_path: Path, value: str, env: dict[str, str], message: str
) -> None:
    path = write_config(tmp_path)
    path.write_text(
        path.read_text().replace(
            'archive_root = "archive_root"', f'archive_root = "{value}"'
        )
    )
    with pytest.raises(ConfigError, match=message) as error:
        load_config(path, environ=env)
    assert value not in str(error.value)


def test_empty_config_environment_policies(tmp_path: Path) -> None:
    folder = tmp_path / ".config" / "weaver"
    folder.mkdir(parents=True)
    path = write_config(folder)
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": ""}
    assert load_config(environ=env).config_file == path
    with pytest.raises(ConfigError, match="config_file"):
        load_config(environ={**env, "WEAVER_CONFIG": ""})


def test_removed_stt_table_is_rejected(tmp_path: Path) -> None:
    config = write_config(tmp_path, '[stt]\nmodel_path = "model"\n')
    with pytest.raises(ConfigError, match="config_file: unknown fields"):
        load_config(config, environ={})


def test_shared_time_settings_default_and_override(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path), environ={})
    assert config.time.timezone == "Asia/Seoul"
    assert config.time.zone.key == "Asia/Seoul"
    config = load_config(
        write_config(tmp_path, '[time]\ntimezone = "America/New_York"'), environ={}
    )
    assert config.time.zone.key == "America/New_York"


@pytest.mark.parametrize(
    "settings",
    [
        'time = "secret-value"',
        "[time]\ntimezone = false",
        '[time]\ntimezone = ""',
        '[time]\ntimezone = "secret-value"',
        '[time]\ntimezone = "/secret-value"',
        '[time]\nunknown = "secret-value"',
    ],
)
def test_invalid_time_settings_redact_values(tmp_path: Path, settings: str) -> None:
    with pytest.raises(ConfigError, match="time") as error:
        load_config(write_config(tmp_path, settings), environ={})
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("zone", ["Asia", "Factory", "posixrules", "localtime"])
def test_timezone_rejects_directory_and_nonregional_keys(
    tmp_path: Path, zone: str
) -> None:
    with pytest.raises(
        ConfigError, match="^time.timezone: unknown IANA timezone$"
    ) as error:
        load_config(write_config(tmp_path, f'[time]\ntimezone = "{zone}"'), environ={})
    assert error.value.__cause__ is None


def test_timezone_oserror_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_key: str) -> None:
        raise OSError("private path must not appear")

    monkeypatch.setattr("weaver.config.ZoneInfo", fail)
    with pytest.raises(
        ConfigError, match="^time.timezone: unknown IANA timezone$"
    ) as error:
        load_config(write_config(tmp_path), environ={})
    assert "private" not in str(error.value)


def test_all_shared_config_tables_coexist(tmp_path: Path) -> None:
    config = load_config(
        write_config(
            tmp_path,
            '[llm]\nbackend = "none"\n[time]\ntimezone = "America/New_York"\n',
        ),
        environ={},
    )
    assert config.llm.backend == "none"
    assert config.time.timezone == "America/New_York"


def test_spinner_retry_config_and_factory(tmp_path: Path, database) -> None:
    from weaver.spinner import Spinner

    path = write_config(
        tmp_path,
        "[spinner]\nmax_attempts=4\nbackoff_seconds=0.5\nmax_backoff_seconds=2\n",
    )
    config = load_config(path, environ={})
    assert config.spinner.retry.max_attempts == 4
    assert config.spinner.retry.backoff_seconds == 0.5
    assert config.spinner.retry.max_backoff_seconds == 2

    class NoReads:
        def locate(self, source_id):
            raise AssertionError("factory must not read payloads")

    spinner = Spinner.from_config(
        NoReads(), config, database=database, configuration_version="test-v1"
    )
    assert spinner.version.startswith("test-v1:")


@pytest.mark.parametrize(
    "extra",
    [
        'spinner="secret-value"',
        '[spinner]\nunknown="secret-value"',
        "[spinner]\nmax_attempts=true",
        "[spinner]\nbackoff_seconds=nan",
    ],
)
def test_invalid_spinner_config(tmp_path: Path, extra: str) -> None:
    path = write_config(tmp_path, extra)
    with pytest.raises(ConfigError) as caught:
        load_config(path, environ={})
    assert "secret-value" not in str(caught.value)


@pytest.mark.parametrize(
    "extra",
    [
        "[refiner]\nbefore = 1",
        "[loom]\nfeedback_examples = false",
        "[publish]\nenabled = true",
    ],
)
def test_removed_tables_are_rejected(tmp_path: Path, extra: str) -> None:
    with pytest.raises(ConfigError, match="unknown fields"):
        load_config(write_config(tmp_path, extra), environ={})


def test_claude_cli_settings(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        '[llm]\nbackend = "claude_cli"\nclaude_path = "/opt/claude"\n'
        "max_cli_calls_per_day = 7\n",
    )
    llm = load_config(path, environ={}).llm
    assert llm.claude_path == Path("/opt/claude") and llm.max_cli_calls_per_day == 7
    default = load_config(write_config(tmp_path), environ={}).llm
    assert default.max_cli_calls_per_day == 30 and default.claude_path is None


@pytest.mark.parametrize(
    "extra",
    [
        "max_cli_calls_per_day = 0",
        "max_cli_calls_per_day = true",
        'claude_path = "claude"',
    ],
)
def test_claude_cli_settings_rejected(tmp_path: Path, extra: str) -> None:
    path = write_config(tmp_path, f'[llm]\nbackend = "claude_cli"\n{extra}\n')
    with pytest.raises(ConfigError):
        load_config(path, environ={})


def test_the_worker_wires_claude_cli_and_closes_the_gate_without_login(
    database, tmp_path: Path
) -> None:
    from weaver.llm import ClaudeCliClient, create_client
    from weaver.work.assemble import build_services

    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    path = write_config(
        tmp_path, f'[llm]\nbackend = "claude_cli"\nclaude_path = "{fake}"\n'
    )
    config = load_config(path, environ={})
    services = build_services(config, database=database, environ={})
    assert isinstance(services.llm.client, ClaudeCliClient)
    services.start()
    with database.connection() as conn:
        gate = conn.execute("SELECT state, reason FROM llm_gate").fetchone()
    # The fake binary reports no login.
    assert (gate["state"], gate["reason"]) == ("closed", "claude_not_logged_in")
    client = create_client(config.llm, state_root=config.state_root, database=database)
    assert isinstance(client, ClaudeCliClient)


def test_review_retry_settings(tmp_path: Path) -> None:
    default = load_config(write_config(tmp_path), environ={}).review_settings
    assert default.max_attempts == 5
    configured = load_config(
        write_config(
            tmp_path,
            "[review]\nmax_attempts = 2\nbackoff_seconds = 5\nmax_backoff_seconds = 10",
        ),
        environ={},
    ).review_settings
    assert (
        configured.max_attempts,
        configured.backoff_seconds,
        configured.max_backoff_seconds,
    ) == (2, 5, 10)


def test_the_old_courier_table_still_sets_review_retries_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger="weaver.config"):
        configured = load_config(
            write_config(
                tmp_path,
                "[courier]\nmax_attempts = 2\nbackoff_seconds = 5"
                "\nmax_backoff_seconds = 10",
            ),
            environ={},
        ).review_settings
    assert (configured.max_attempts, configured.backoff_seconds) == (2, 5)
    assert [r.getMessage() for r in caplog.records] == [
        "[courier] is the old name of [review]; rename the table"
    ]


def test_review_and_courier_tables_together_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="keep only \\[review\\]"):
        load_config(
            write_config(tmp_path, "[review]\nmax_attempts = 2\n[courier]\n"),
            environ={},
        )


@pytest.mark.parametrize(
    ("settings", "table"),
    [
        ("review = 1", "review"),
        ("[review]\nunknown = 1", "review"),
        ("[review]\nmax_attempts = 0", "review"),
        ("courier = 1", "courier"),
        ("[courier]\nmax_attempts = 0", "courier"),
    ],
)
def test_invalid_review_settings_name_their_table(
    tmp_path: Path, settings: str, table: str
) -> None:
    with pytest.raises(ConfigError, match=f"^{table}"):
        load_config(write_config(tmp_path, settings), environ={})


def test_codex_settings_and_invocation_override(tmp_path):
    from weaver.app import LlmBackend, _load

    path = write_config(
        tmp_path,
        """[llm]
backend = "codex_cli"
codex_path = "/opt/bin/codex"
codex_model = "fake-model"
codex_effort = "high"
max_cli_calls_per_day = 8
""",
    )
    settings = load_config(path, environ={})
    assert settings.llm.codex_model == "fake-model"
    assert settings.llm.codex_effort == "high"
    assert settings.llm.codex_path == Path("/opt/bin/codex")
    overridden = _load(str(path), llm=LlmBackend.claude_cli)
    assert overridden.llm.backend == "claude_cli"
    assert overridden.spinner.llm.backend == "claude_cli"
    assert load_config(path, environ={}).llm.backend == "codex_cli"


@pytest.mark.parametrize(
    "setting",
    [
        'codex_path = "relative"',
        'codex_model = ""',
        "codex_model = 1",
        'codex_effort = "secret-invalid"',
        "codex_effort = []",
    ],
)
def test_invalid_codex_settings(tmp_path, setting):
    path = write_config(tmp_path, "[llm]\n" + setting)
    with pytest.raises(ConfigError, match="llm.codex") as error:
        load_config(path, environ={})
    assert "secret-invalid" not in str(error.value)


def test_llm_option_with_config_check_and_initialization(tmp_path):
    from typer.testing import CliRunner

    from weaver.app import cli

    path = write_config(tmp_path, '[llm]\nbackend = "none"', create=False)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "config",
            "check",
            "--config",
            str(path),
            "--llm",
            "codex_cli",
            "--init-directories",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        cli, ["config", "check", "--config", str(path), "--llm", "claude_cli"]
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        cli, ["config", "check", "--config", str(path), "--llm", "bad"]
    )
    assert result.exit_code == 2


def test_cli_timeouts_load_defaults_and_overrides(tmp_path):
    defaults = load_config(write_config(tmp_path), environ={}).llm
    assert defaults.cli_idle_timeout_seconds == 600
    assert defaults.wiki_cli_idle_timeout_seconds == 600
    assert defaults.cli_max_runtime_seconds == 14400
    settings = load_config(
        write_config(
            tmp_path,
            "[llm]\ncli_idle_timeout_seconds = 450\nwiki_cli_idle_timeout_seconds = 900\n"
            "cli_max_runtime_seconds = 28800\n",
        ),
        environ={},
    ).llm
    assert settings.cli_idle_timeout_seconds == 450
    assert settings.wiki_cli_idle_timeout_seconds == 900
    assert settings.cli_max_runtime_seconds == 28800


@pytest.mark.parametrize(
    "field",
    [
        "cli_timeout_seconds",
        "wiki_cli_timeout_seconds",
        "cli_idle_timeout_seconds",
        "wiki_cli_idle_timeout_seconds",
    ],
)
@pytest.mark.parametrize("value", ["true", "0", "-1", "901", "nan", "inf", '"secret"'])
def test_cli_timeouts_reject_invalid_toml(tmp_path, field, value):
    with pytest.raises(ConfigError, match=field):
        load_config(write_config(tmp_path, f"[llm]\n{field} = {value}\n"), environ={})


@pytest.mark.parametrize("new_keys", [False, True])
def test_legacy_cli_timeouts_warn_once_and_new_keys_win(
    tmp_path, caplog, monkeypatch, new_keys
):
    import weaver.config as config_module

    monkeypatch.setattr(config_module, "_warned_cli_timeout_aliases", False)
    settings = "[llm]\ncli_timeout_seconds = 300\nwiki_cli_timeout_seconds = 600\n"
    if new_keys:
        settings += (
            "cli_idle_timeout_seconds = 600\nwiki_cli_idle_timeout_seconds = 750\n"
        )
    path = write_config(tmp_path, settings)
    for _ in range(2):
        config = load_config(path, environ={}).llm
        assert config.cli_idle_timeout_seconds == (600 if new_keys else 300)
        assert config.wiki_cli_idle_timeout_seconds == (750 if new_keys else 600)
    # Loading is silent: the file log handler is not installed yet.
    assert "Deprecated llm.cli_timeout_seconds" not in caplog.text
    for _ in range(2):
        config_module.warn_deprecated_cli_timeouts(config)
    assert caplog.text.count("Deprecated llm.cli_timeout_seconds") == 1
    assert "stdout inactivity" in caplog.text
    assert "new keys take precedence" in caplog.text


def test_new_cli_timeout_keys_do_not_warn(tmp_path, caplog, monkeypatch):
    import weaver.config as config_module

    monkeypatch.setattr(config_module, "_warned_cli_timeout_aliases", False)
    config = load_config(
        write_config(tmp_path, "[llm]\ncli_idle_timeout_seconds = 600\n"), environ={}
    ).llm
    config_module.warn_deprecated_cli_timeouts(config)
    assert "Deprecated llm.cli_timeout_seconds" not in caplog.text


@pytest.mark.parametrize(
    "value", ["true", "0", "-1", "86401", "nan", "inf", '"secret"']
)
def test_cli_overall_runtime_rejects_invalid_toml(tmp_path, value):
    with pytest.raises(ConfigError, match="cli_max_runtime_seconds"):
        load_config(
            write_config(tmp_path, f"[llm]\ncli_max_runtime_seconds = {value}\n"),
            environ={},
        )


@pytest.mark.parametrize("initialize", [False, True])
def test_an_old_sync_root_is_ignored_with_a_warning(tmp_path, initialize, caplog):
    path = write_config(tmp_path, '[mobile]\ntransport = "http"\n')
    path.write_text('sync_root = "sync_root"\n' + path.read_text())
    with caplog.at_level("WARNING", logger="weaver.config"):
        config = load_config(path, environ={}, init_directories=initialize)
    assert not hasattr(config, "sync_root")
    assert not (tmp_path / "sync_root").exists()
    assert caplog.text.count("sync_root is ignored") == 1


@pytest.mark.parametrize(
    "mobile",
    [
        'transport = "http"',
        '[mobile.features]\ncapture = "http"\npipeline = "http"',
        'transport = "http"\n[mobile.features]\nalert = "http"\npipeline = "http"',
    ],
)
def test_http_transport_settings_are_still_accepted(tmp_path, mobile):
    mobile = mobile if mobile.startswith("[") else "[mobile]\n" + mobile
    load_config(write_config(tmp_path, mobile), environ={})


@pytest.mark.parametrize(
    "mobile, field",
    [
        ('[mobile]\ntransport = "files"', "mobile.transport"),
        ('[mobile.features]\nreview = "files"', "mobile.features.review"),
        ('[mobile.features]\npipeline = "files"', "mobile.features.pipeline"),
    ],
)
def test_the_removed_files_transport_is_a_clear_config_error(tmp_path, mobile, field):
    with pytest.raises(ConfigError) as error:
        load_config(write_config(tmp_path, mobile), environ={})
    assert str(error.value) == (
        f'{field}: the files transport was removed; set transport = "http"'
    )


@pytest.mark.parametrize(
    "mobile",
    [
        '[mobile]\ntransport = "tcp"',
        '[mobile.features]\nreview = "tcp"',
        '[mobile.features]\nmaps = "http"',
    ],
)
def test_unknown_transport_values_and_features_are_rejected(tmp_path, mobile):
    with pytest.raises(ConfigError, match="mobile"):
        load_config(write_config(tmp_path, mobile), environ={})


REFERENCE_TOML = """
[reference]
default_sphere = "회사"
[[reference.vault]]
sphere = "회사"
source = "git"
git_remote = "file:///x"
branch = "main"
[[reference.vault]]
sphere = "가족"
source = "home"
include = ["2. Area/가족"]
"""


def test_reference_vaults_parse(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, REFERENCE_TOML), environ={})
    assert config.reference.vaults[0] == ReferenceVault(
        "회사", "git", "file:///x", "main", ()
    )
    assert config.reference.vaults[1] == ReferenceVault(
        "가족", "home", None, "main", ("2. Area/가족",)
    )
    assert config.reference.default_sphere == "회사"
    assert load_config(write_config(tmp_path), environ={}).reference.vaults == ()


def _vault(*lines: str) -> str:
    return "[[reference.vault]]\n" + "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    "extra",
    [
        _vault('sphere = "a"', 'source = "git"', 'git_remote = "x"', 'path = "/p"'),
        _vault('sphere = "a"', 'source = "git"'),
        _vault('sphere = "a"', 'source = "home"', 'git_remote = "x"'),
        _vault('sphere = "회사/x"', 'source = "home"'),
        _vault('sphere = ""', 'source = "home"'),
        _vault('sphere = "a"', 'source = "git"', 'git_remote = "x"')
        + _vault('sphere = "a"', 'source = "git"', 'git_remote = "y"'),
        _vault('sphere = "a"', 'source = "git"', 'git_remote = "x"')
        + _vault('sphere = "a"', 'source = "home"'),
        _vault('sphere = "a"', 'source = "home"')
        + _vault('sphere = "a"', 'source = "home"', 'include = ["d"]'),
        _vault('sphere = "a"', 'source = "git"', 'git_remote = "x"', 'include = ["d"]'),
        _vault('sphere = "a"', 'source = "ftp"'),
        '[reference]\ndefault_sphere = "없음"\n'
        + _vault('sphere = "a"', 'source = "home"'),
    ],
)
def test_reference_rejects_path_and_bad_combinations(
    tmp_path: Path, extra: str
) -> None:
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, extra), environ={})


def test_reference_clone_dir_is_stable_per_sphere(tmp_path: Path) -> None:
    first = reference_clone_dir(tmp_path, "회사")
    assert first == reference_clone_dir(tmp_path, "회사")
    assert first != reference_clone_dir(tmp_path, "가족")
    assert first.relative_to(tmp_path).parts[0] == "reference"
    assert first.name == "repo"


def test_cli_json_reports_field_without_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from weaver.app import main

    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_config(tmp_path, create=False)
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(path), "--json"])
    assert error.value.code == 78
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["ok"] is False
    assert report["field"] in ROOTS
    assert report["error"] == f"{report['field']}: {report['reason']}"
    assert str(tmp_path) not in captured.out
    assert captured.err == ""
    assert (
        main(["config", "check", "--config", str(path), "--init-directories", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_config_check_reports_and_initializes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from weaver.app import main

    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_config(tmp_path, create=False)
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(path), "--json"])
    assert error.value.code == 78
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert not (tmp_path / "archive_root").exists()
    assert main(["config", "check", "--config", str(path), "--init-directories"]) == 0
    assert capsys.readouterr().out == "Configuration valid.\n"
    assert main(["config", "check", "--config", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}


@pytest.mark.parametrize(
    ("env", "available", "reason"),
    [({}, False, "api_key_missing"), ({"WEAVER_TEST_KEY": "k"}, True, "configured")],
)
def test_cli_check_llm_reports_key_state_without_calling(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    available: bool,
    reason: str,
) -> None:
    import json

    from weaver.app import main

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WEAVER_TEST_KEY", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    path = write_config(
        tmp_path, '[llm]\nbackend = "anthropic"\napi_key_env = "WEAVER_TEST_KEY"\n'
    )
    args = ["config", "check", "--config", str(path), "--check-llm"]
    assert main([*args, "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {
        "ok": True,
        "llm": {"backend": "anthropic", "available": available, "reason": reason},
    }
    assert '"k"' not in out
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "Configuration valid." in text
    assert reason in text


def test_batch_summary_settings_defaults_and_overrides(tmp_path):
    defaults = load_config(write_config(tmp_path), environ={}).llm
    assert defaults.batch_summary_min_backlog == 5
    assert defaults.batch_summary_max_sources == 5
    configured = load_config(
        write_config(
            tmp_path,
            "[llm]\nbatch_summary_min_backlog = 0\nbatch_summary_max_sources = 20\n",
        ),
        environ={},
    ).llm
    assert configured.batch_summary_min_backlog == 0
    assert configured.batch_summary_max_sources == 20


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("batch_summary_min_backlog", "-1"),
        ("batch_summary_min_backlog", "true"),
        ("batch_summary_max_sources", "1"),
        ("batch_summary_max_sources", "21"),
        ("batch_summary_max_sources", "true"),
    ],
)
def test_batch_summary_settings_reject_invalid_values(tmp_path, field, value):
    with pytest.raises(ConfigError, match=field):
        load_config(write_config(tmp_path, f"[llm]\n{field} = {value}\n"), environ={})

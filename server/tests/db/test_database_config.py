"""The database location comes from ``[database] url`` or WEAVER_DATABASE_URL.

The environment variable wins over the file so services can share one config.
A malformed URL is rejected naming only the field, never echoing the URL,
and the URL (which may hold a password) never appears in the settings' repr.
Outbox events stay replayable for ``outbox_retention_days`` (14 by default).
"""

from pathlib import Path

import pytest

from weaver.config import ConfigError, DatabaseSettings, load_config

ROOTS = ("sync_root", "archive_root", "vault_root", "state_root", "log_root")
CHANNELS = ("outbox", "receipts", "proposals", "decisions")
FILE_URL = "postgresql://weaver:file-secret@127.0.0.1:5432/weaver"
ENV_URL = "postgresql://weaver:env-secret@db.internal/weaver"


def write_config(tmp_path: Path, extra: str = "") -> Path:
    for key in ROOTS:
        (tmp_path / key).mkdir(exist_ok=True)
    for channel in CHANNELS:
        (tmp_path / "sync_root" / channel).mkdir(exist_ok=True)
    config = tmp_path / "config.toml"
    config.write_text("\n".join(f'{key} = "{key}"' for key in ROOTS) + "\n" + extra)
    return config


def test_database_is_unconfigured_by_default(tmp_path):
    assert load_config(write_config(tmp_path), environ={}).database.url is None


def test_reads_the_url_from_the_database_table(tmp_path):
    path = write_config(tmp_path, f'[database]\nurl = "{FILE_URL}"\n')

    assert load_config(path, environ={}).database.url == FILE_URL


def test_environment_url_overrides_the_file(tmp_path):
    path = write_config(tmp_path, f'[database]\nurl = "{FILE_URL}"\n')

    settings = load_config(path, environ={"WEAVER_DATABASE_URL": ENV_URL})

    assert settings.database.url == ENV_URL


def test_settings_repr_never_shows_the_url(tmp_path):
    path = write_config(tmp_path, f'[database]\nurl = "{FILE_URL}"\n')

    assert "file-secret" not in repr(load_config(path, environ={}))


@pytest.mark.parametrize(
    ("extra", "environ", "message"),
    [
        ('[database]\nurl = "mysql://u:pw-secret@h/db"\n', {}, "database.url"),
        ("[database]\nurl = 5\n", {}, "database.url"),
        ('[database]\nhost = "pw-secret"\n', {}, "database"),
        ("", {"WEAVER_DATABASE_URL": ""}, "WEAVER_DATABASE_URL"),
        (
            "",
            {"WEAVER_DATABASE_URL": "postgresql://u:pw-secret@h/db?bogus_key=1"},
            "WEAVER_DATABASE_URL",
        ),
    ],
)
def test_rejects_invalid_database_settings_without_echoing_them(
    tmp_path, extra, environ, message
):
    with pytest.raises(ConfigError, match=message) as raised:
        load_config(write_config(tmp_path, extra), environ=environ)

    assert "pw-secret" not in str(raised.value)


def test_outbox_events_are_kept_fourteen_days_unless_configured(tmp_path):
    assert load_config(write_config(tmp_path), environ={}).database == (
        DatabaseSettings(None, 14)
    )
    path = write_config(tmp_path, "[database]\noutbox_retention_days = 30\n")
    assert load_config(path, environ={}).database.outbox_retention_days == 30


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true", '"14"'])
def test_rejects_a_retention_that_is_not_a_positive_day_count(tmp_path, value):
    path = write_config(tmp_path, f"[database]\noutbox_retention_days = {value}\n")

    with pytest.raises(ConfigError, match="database.outbox_retention_days"):
        load_config(path, environ={})

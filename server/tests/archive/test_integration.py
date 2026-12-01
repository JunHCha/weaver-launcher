"""ArchiveStore across real process crashes, concurrent processes and config.

Separate processes share the archive directory and one PostgreSQL database,
as the server's processes do. A process killed after the index commit leaves
a stored capture whose retry returns the same Receipt; concurrent commits of
the same body converge on one Source.
"""

import subprocess
import sys
import textwrap

from weaver.archive import ArchiveStore
from weaver.config import load_config

from .conftest import CAP, CAP2, TEXT, manifest

PUT_SCRIPT = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from weaver.archive import ArchiveStore, store as module
    from weaver.db.database import Database
    from weaver.schema import Manifest

    url, archive, manifest, payload, mode = sys.argv[1:6]
    store = ArchiveStore(Database(url), Path(archive))
    if mode == "crash-after-index":
        original = store._index_capture
        def crash(*args, **kwargs):
            original(*args, **kwargs)
            module.os._exit(9)  # power loss: no cleanup, no response
        store._index_capture = crash
    m = Manifest.model_validate_json(Path(manifest).read_text())
    print(store.commit(m, Path(payload)).source_id)
    """
)


def run_put(tmp_path, url, m, mode="normal"):
    manifest_path = tmp_path / f"{m.capture_id}.manifest"
    manifest_path.write_text(m.model_dump_json())
    payload = tmp_path / "body.txt"
    if not payload.exists():  # never rewrite while another process reads it
        payload.write_bytes(TEXT)
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            PUT_SCRIPT,
            url,
            str(tmp_path / "archive"),
            str(manifest_path),
            str(payload),
            mode,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_process_killed_after_index_commit_recovers(tmp_path, database):
    (tmp_path / "archive").mkdir()
    m = manifest()
    crashed = run_put(tmp_path, database.url, m, "crash-after-index")
    crashed.wait(timeout=30)
    assert crashed.returncode == 9

    store = ArchiveStore(database, tmp_path / "archive")
    stored = store.stored_capture(CAP)
    assert stored is not None and stored[0] == m
    retried = run_put(tmp_path, database.url, m)
    out, err = retried.communicate(timeout=60)
    assert retried.returncode == 0, err
    assert out.strip() == stored[1].source_id
    assert store.stored_capture(CAP) == stored


def test_concurrent_processes_converge(tmp_path, database):
    (tmp_path / "archive").mkdir()
    procs = [
        run_put(tmp_path, database.url, manifest(c)) for c in (CAP, CAP, CAP2, CAP2)
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outputs.append(out.strip())
    assert len(set(outputs)) == 1
    store = ArchiveStore(database, tmp_path / "archive")
    assert len(store.sources()) == 1
    assert len(store.captures_for(outputs[0])) == 2


def test_from_config_keeps_archive_outside_vault(tmp_path, database):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        'archive_root = "archive"\nvault_root = "vault"\n'
        'state_root = "state"\nlog_root = "state/logs"\n'
    )
    config = load_config(config_file, environ={}, init_directories=True)
    store = ArchiveStore.from_config(database, config)
    m = manifest()
    staged = config.state_root / m.payload
    staged.write_bytes(TEXT)
    source = store.commit(m, staged)

    located = store.locate(source.source_id).payload_path
    assert located.is_relative_to(config.archive_root)
    assert not located.is_relative_to(config.vault_root)
    assert list(config.vault_root.iterdir()) == []

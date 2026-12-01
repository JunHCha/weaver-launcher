import json

from weaver.courier.atomic import temporary_name

from .conftest import BODY, CAP, manifest_for


def test_interrupted_write_leaves_only_ignored_temp(courier, paths, captures):
    # Simulate a crash after the temp was written but before os.replace.
    (paths.outbox / f"{CAP}.txt").write_bytes(BODY)
    final = paths.outbox / f"{CAP}.json"
    temp = temporary_name(final)
    temp.write_text(json.dumps(manifest_for())[:40])
    assert temp.parent == final.parent and temp.name.startswith(".")
    assert not final.exists()
    report = courier.scan_once()
    assert report.accepted == [] and report.problems == {}

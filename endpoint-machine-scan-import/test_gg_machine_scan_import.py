import gzip
import hashlib
import json
import time
import zipfile
from datetime import datetime
from pathlib import Path

import gg_machine_scan_import as script
import pytest


DATA = Path(__file__).parent / "testdata"
GOLDEN = {  # SHA-256 of the frozen request bodies: a change makes re-imports 409
    "minimal": [
        ("POST", "75a4908d35e5aef1173a4e3f7074b7c583170427f0cff38df40f75bcede7a03c"),
        ("PUT", "57636e197bd99833bbc73c5ac96e05aca97e32d0c0bbe1ecb0922b73a8c028d5"),
    ],
    "satori_two_users": [  # `repositories` refused, then sent without them
        ("POST", "ee4c9869fb76b92707fb9277c4e7b4c7f2e765550a2fead775f3d711dddd0dd8"),
        ("POST", "f7d265554d3c4971cb894f7edddf565fb061223b27be4e44d0a5d12fe17d35d6"),
        ("PUT", "ab4e5ded93946709ce67e9f8130624b1c55fead387a149afd80cff79130dcd45"),
    ],
}


class FakeInstance:
    """The upload API: idempotent on the scan id and the SHA-256 of each body."""

    failing_puts = 0
    accepted_puts = 0  # puts accepted before the failing ones

    def __init__(self) -> None:
        self.uploads: dict = {}
        self.requests: list = []
        self.refused_fields: dict = {}

    def send(self, method, url, headers, body):
        """Answer one request like the platform (bodies stay under the gzip size)."""
        digest = hashlib.sha256(body).hexdigest() if body else None
        self.requests.append((method, digest))
        if url.endswith("/api_tokens/self"):
            return answer(200, {"type": "service_account", "scopes": [script.SCOPE]})
        if method == "POST":
            init = json.loads(body)
            if self.refused_fields:
                extra = self.refused_fields
                return answer(400, {"detail": "Invalid payload", "extra": extra})
            if "repositories" in init:
                return answer(400, {"code": "invalid"})
            new = {"sha": digest, "expected": init["expected_batches"], "held": {}}
            upload = self.uploads.setdefault(scan_id := init["client_scan_id"], new)
            if upload["sha"] != digest:
                return answer(409, {})
            return answer(200, dict(state(upload), upload_id=scan_id))
        upload = self.uploads[url.split("/inventory-uploads/")[1].split("/")[0]]
        if method == "GET":
            return answer(200, state(upload))
        if self.accepted_puts:
            self.accepted_puts -= 1
        elif self.failing_puts:
            self.failing_puts -= 1
            return answer(503, {})
        held = upload["held"].setdefault(url.rsplit("/", 1)[1], digest)
        return answer(409 if held != digest else 200, {"status": "accepted"})


def state(upload):
    ids = [f"{i:06d}" for i in range(upload["expected"])]
    missing = [batch_id for batch_id in ids if batch_id not in upload["held"]]
    return {
        "status": "open" if missing else "completed",
        "expected_batches": upload["expected"],
        "batches_received": len(upload["held"]),
        "missing_batch_ids": missing,
    }


def answer(status, body):
    return status, {}, json.dumps(body).encode()


@pytest.fixture
def instance(monkeypatch):
    monkeypatch.setenv("GITGUARDIAN_API_KEY", "gg_sat_test")
    return FakeInstance()


def run(instance, *args):
    argv = ["--instance", "https://gg.example.com", *map(str, args)]
    return script.main(argv, send=instance.send, sleep=lambda seconds: None)


def export(tmp_path, source=None, **changes):
    document = json.loads(gzip.decompress((DATA / "minimal.json.gz").read_bytes()))
    document.update(changes)
    document["source"].update(source or {})
    path = tmp_path / f"export-{len(list(tmp_path.iterdir()))}.json"
    path.write_text(json.dumps(document, indent=1))
    return path


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_request_bodies_are_frozen(instance, tmp_path, name):
    """
    GIVEN an export
    WHEN it is imported
    THEN the request bodies match the frozen ones, byte for byte
    """
    report = tmp_path / "report.json"
    assert run(instance, DATA / f"{name}.json.gz", "--report", report) == 0
    assert [(m, d) for m, d in instance.requests if m != "GET"] == GOLDEN[name]
    assert json.loads(report.read_text())["summary"] == {"imported": 1}


def test_a_failed_upload_resumes_then_conflicts(instance, tmp_path, capsys):
    """
    GIVEN an export whose batch keeps failing
    WHEN it is imported three times, then a modified copy of it
    THEN it fails, is imported, is already imported, and the copy is a conflict
    """
    instance.failing_puts = script.ATTEMPTS
    path = export(tmp_path)
    assert [run(instance, path) for _ in range(3)] == [1, 0, 0]
    assert run(instance, export(tmp_path, agent_version="edited")) == 1
    lines = capsys.readouterr().out.splitlines()
    statuses = [line.split()[0] for line in lines if line[0].islower()]
    assert statuses == ["failed", "imported", "already_imported", "conflict"]


def test_a_resume_sends_every_batch_in_order(instance, tmp_path, monkeypatch, capsys):
    """
    GIVEN an export of three batches whose upload stopped after the first one
    WHEN a copy with another first entry is imported, then the export
    THEN the copy is a conflict that adds no batch, and the export is imported
    """
    monkeypatch.setattr(script, "MAX_BATCH_ENTRIES", 1)
    entry = json.loads(export(tmp_path).read_text())["entries"][0]
    entries = [dict(entry, entry_id=str(i)) for i in range(3)]
    path = export(tmp_path, entries=entries)
    instance.accepted_puts, instance.failing_puts = 1, script.ATTEMPTS
    assert run(instance, path) == 1
    (upload,) = instance.uploads.values()
    assert sorted(upload["held"]) == ["000000"]

    edited = [dict(entries[0], entry_id="edited"), *entries[1:]]
    assert run(instance, export(tmp_path, entries=edited)) == 1
    assert "batch 000000 is on the platform" in capsys.readouterr().out
    assert sorted(upload["held"]) == ["000000"]

    assert run(instance, path) == 0
    assert sorted(upload["held"]) == ["000000", "000001", "000002"]


def test_a_refusal_names_the_fields_only(instance, tmp_path, capsys):
    """
    GIVEN a platform that refuses a field of the export
    WHEN the export is imported
    THEN the output names the field, without the message or an unsafe key
    """
    instance.refused_fields = {"machine.cpu_count": ["bad value"], "a b": ["x"]}
    assert run(instance, export(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "rejected at init: HTTP 400, fields machine.cpu_count\n" in out
    assert "bad value" not in out


@pytest.mark.parametrize(("hours", "code"), [(23, 0), (25, 1)])
def test_a_scan_from_the_future_is_invalid(instance, tmp_path, capsys, hours, code):
    """
    GIVEN an export of a server whose clock is ahead
    WHEN it is checked
    THEN it is invalid when the clock is more than 24 hours ahead
    """
    date = datetime.fromtimestamp(time.time() + hours * 3600).astimezone()
    path = export(tmp_path, collected_on=date.isoformat())
    assert run(instance, path, "--dry-run") == code
    assert ("collected_on is in the future" in capsys.readouterr().out) == bool(code)


def test_globs_are_expanded(instance, tmp_path, capsys):
    """
    GIVEN two exports and another file in a directory
    WHEN a glob of the exports is checked, then a glob that matches nothing
    THEN the two exports are validated, and the second run is a usage error
    """
    export(tmp_path)
    export(tmp_path, client_scan_id="b")
    (tmp_path / "notes.txt").write_text("")
    assert run(instance, tmp_path / "*.json", "--dry-run") == 0
    assert capsys.readouterr().out.count("validated ") == 2
    assert run(instance, tmp_path / "*.zip", "--dry-run") == 2
    report = tmp_path / "export-0.json"
    assert run(instance, tmp_path / "*.json", "--dry-run", "--report", report) == 2


def test_invalid_files_are_reported_and_the_others_checked(instance, tmp_path, capsys):
    """
    GIVEN findings, a foreign file, an export without scan id, a cloned machine id
    WHEN they are checked with --dry-run, next to a valid export in a zip
    THEN each is invalid with its reason, and the zip's export is validated
    """
    (tmp_path / "findings.json").write_text('[{"detector": "aws"}]')
    (tmp_path / "other.json").write_text('{"schema_version": "v0"}')
    export(tmp_path, client_scan_id="")
    export(tmp_path, client_scan_id="a")
    export(tmp_path, client_scan_id="b", source={"hostname": "clone"})
    with zipfile.ZipFile(tmp_path / "exports.zip", "w") as archive:
        archive.write(DATA / "satori_two_users.json.gz", "srv.json.gz")
    assert run(instance, tmp_path, "--dry-run") == 1
    out = capsys.readouterr().out
    assert "machine submit --no-upload -o FILE" in out and "cloned image" in out
    assert out.count("invalid ") == 5 and out.count("validated ") == 1
    assert not instance.requests


def test_a_machine_token_is_refused_before_any_request(instance, monkeypatch):
    """
    GIVEN a machine access token
    WHEN the import runs
    THEN it stops with exit code 2 before any request
    """
    monkeypatch.setenv("GITGUARDIAN_API_KEY", "gg_mat_x")
    assert run(instance, DATA) == 2
    assert not instance.requests

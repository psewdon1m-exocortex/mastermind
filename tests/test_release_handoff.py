import io
import json
import os
import tarfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
REVISION = "a" * 40
REPOSITORY = "psewdon1m-exocortex/mastermind"
RECORD = {"schema": "mastermind.release-qualification.v1", "revision": REVISION}


@pytest.fixture
def handoff(monkeypatch):
    import importlib

    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("release_handoff")


@pytest.fixture
def directory(tmp_path):
    candidate = tmp_path / "qualified"
    (candidate / "logs").mkdir(parents=True)
    (candidate / "qualification.json").write_text(json.dumps(RECORD), encoding="utf-8")
    (candidate / "logs/linux-tests.log").write_bytes(b"synthetic evidence for this unit test")
    return candidate


def test_candidate_archive_is_reproducible_and_binds_revision_and_checksum(handoff, directory, tmp_path):
    first = tmp_path / "first.tar.gz"
    second = tmp_path / "second.tar.gz"
    packed = handoff.pack(directory, first, REVISION)
    os.utime(directory / "qualification.json", (10, 10))
    assert handoff.pack(directory, second, REVISION) == packed
    assert first.read_bytes() == second.read_bytes()
    output = tmp_path / "unpacked"
    with pytest.raises(ValueError, match="SHA-256"):
        handoff.unpack(first, output, REVISION, "0" * 64)
    with pytest.raises(ValueError, match="another revision|does not belong"):
        handoff.unpack(first, output, "c" * 40, packed["sha256"])
    assert not output.exists()
    handoff.unpack(first, output, REVISION, packed["sha256"])
    assert (output / "logs/linux-tests.log").read_bytes() == (directory / "logs/linux-tests.log").read_bytes()
    assert (output / "qualification.json").read_bytes() == (directory / "qualification.json").read_bytes()


def test_sealed_qualification_authenticates_bytes_key_and_revision_before_extraction(handoff, directory, tmp_path):
    archive = tmp_path / "qualification.tar.gz"
    sealed = tmp_path / "qualification.tar.gz.sealed"
    destination = tmp_path / "unsealed"
    key = os.urandom(32)
    (directory / "logs/linux-tests.log").write_bytes(os.urandom(1024 * 1024 + 17))
    packed = handoff.pack(directory, archive, REVISION)
    transfer = handoff.seal(archive, sealed, REVISION, key)
    assert transfer["sha256"] == packed["sha256"]
    assert transfer["sealed_sha256"] == handoff.digest(sealed)
    assert transfer["bytes"] == packed["bytes"] + 28
    ciphertext = bytearray(sealed.read_bytes())
    ciphertext[20] ^= 1
    modified = tmp_path / "modified.sealed"
    modified.write_bytes(ciphertext)
    for path, revision, wrong_key in (
        (modified, REVISION, key),
        (sealed, "c" * 40, key),
        (sealed, REVISION, os.urandom(32)),
    ):
        with pytest.raises(ValueError, match="authentication failed"):
            handoff.unseal(path, destination, revision, packed["sha256"], wrong_key)
        assert not destination.exists()
    with pytest.raises(ValueError, match="SHA-256"):
        handoff.unseal(sealed, destination, REVISION, "0" * 64, key)
    assert not destination.exists()
    handoff.unseal(sealed, destination, REVISION, packed["sha256"], key)
    assert (destination / "logs/linux-tests.log").read_bytes() == (directory / "logs/linux-tests.log").read_bytes()


@pytest.mark.parametrize(("name", "member_type"), [
    ("../escape", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
    ("qualification.json", tarfile.REGTYPE), ("Qualification.json", tarfile.REGTYPE),
    ("logs/symlink", tarfile.SYMTYPE), ("logs/hardlink", tarfile.LNKTYPE),
])
def test_candidate_unpack_rejects_escaping_linked_or_duplicate_files(handoff, tmp_path, name, member_type):
    archive = tmp_path / "untrusted.tar.gz"
    body = json.dumps(RECORD).encode()
    with tarfile.open(archive, "w:gz") as bundle:
        record = tarfile.TarInfo("qualification.json")
        record.size = len(body)
        bundle.addfile(record, io.BytesIO(body))
        other = tarfile.TarInfo(name)
        other.type = member_type
        other.linkname = "/escape-target"
        bundle.addfile(other)
    with pytest.raises(ValueError, match="Unsafe or duplicate|non-regular"):
        handoff.unpack(archive, tmp_path / "unpacked", REVISION, handoff.digest(archive))
    assert not (tmp_path / "unpacked").exists() and not (tmp_path / "escape").exists()


def test_registry_package_is_never_executed_and_uses_a_temporary_config(handoff, directory, tmp_path, monkeypatch):
    archive = tmp_path / "payload.tar.gz"
    packed = handoff.pack(directory, archive, REVISION)
    ref = f"ghcr.io/{REPOSITORY}/qualification@sha256:" + "d" * 64
    monkeypatch.setenv("GHCR_TOKEN", "synthetic-job-token")
    monkeypatch.setenv("GITHUB_ACTOR", "fixture-owner")
    calls = []

    def run(args, **kwargs):
        assert "synthetic-job-token" not in args and args[:2] == ["docker", "--config"]
        calls.append(args[3])
        if args[3] == "login":
            assert kwargs["input"] == b"synthetic-job-token"
            assert "GHCR_TOKEN" not in os.environ
        if args[3] == "cp":
            assert args[4] == "e" * 64 + ":/qualification.tar.gz"
            Path(args[5]).write_bytes(archive.read_bytes())
        if args[3] == "rm":
            assert args[4:] == ["--volumes", "e" * 64]

    def inspect(args, **kwargs):
        if args[0] == "gh":
            assert args == ["gh", "api", "--hostname", "github.com",
                            "orgs/psewdon1m-exocortex/packages/container/mastermind%2Fqualification"]
            assert kwargs["env"]["GH_TOKEN"] == "synthetic-job-token"
            calls.append("metadata")
            return '{"visibility":"private"}'
        calls.append(args[3])
        assert args[-1] == ref
        if args[3] == "create":
            assert args[4:6] == ["--entrypoint", "/must-not-execute"]
            return "e" * 64
        return REVISION

    monkeypatch.setattr(handoff.subprocess, "run", run)
    monkeypatch.setattr(handoff.subprocess, "check_output", inspect)
    with pytest.raises(ValueError, match="digest-pinned"):
        handoff.retrieve(ref.split("@")[0] + ":latest", REPOSITORY, REVISION, packed["sha256"], tmp_path / "candidate")
    handoff.retrieve(ref, REPOSITORY, REVISION, packed["sha256"], tmp_path / "candidate")
    assert calls == ["metadata", "login", "pull", "image", "create", "cp", "rm"]
    assert (tmp_path / "candidate/qualification.json").is_file()


def test_public_package_is_rejected_before_registry_login(handoff, tmp_path, monkeypatch):
    ref = f"ghcr.io/{REPOSITORY}/qualification@sha256:" + "d" * 64
    monkeypatch.setenv("GHCR_TOKEN", "synthetic-job-token")
    monkeypatch.setenv("GITHUB_ACTOR", "fixture-owner")
    monkeypatch.setattr(handoff.subprocess, "check_output", lambda *args, **kwargs: '{"visibility":"public"}')

    def unexpected(*args, **kwargs):
        pytest.fail("Public candidate package reached Docker")

    monkeypatch.setattr(handoff.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="private GitHub package"):
        handoff.retrieve(ref, REPOSITORY, REVISION, "a" * 64, tmp_path / "candidate")

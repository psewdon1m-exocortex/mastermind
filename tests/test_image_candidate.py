import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("image_candidate", Path(__file__).resolve().parents[1] / "scripts/image_candidate.py")
candidate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidate)


def archive_fixture(tmp_path, *, platform=None, tamper=False, omit=(), native_ids=False, ambiguous=False):
    path = tmp_path / "candidate.tar"
    with tarfile.open(path, "w") as archive:
        def write(name, body):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))

        def add(value, alter=False):
            body = json.dumps(value).encode()
            digest = hashlib.sha256(body).hexdigest()
            write("blobs/sha256/" + digest, body + b" " if alter else body)
            return {"digest": "sha256:" + digest, "size": len(body)}

        index_type = "application/vnd.oci.image.index.v1+json"
        manifest_type = "application/vnd.oci.image.manifest.v1+json"
        config_type = "application/vnd.oci.image.config.v1+json"
        descriptors = []
        images = {}
        for role in ("core", "runtime", "worker"):
            image_platform = platform or {"architecture": "amd64", "os": "linux"}
            config = add({**image_platform, "config": {"Env": ["ROLE=" + role]}, "rootfs": {"type": "layers", "diff_ids": []}},
                         alter=tamper and role == "core")
            manifest = add({"schemaVersion": 2, "config": {**config, "mediaType": config_type}, "layers": []})
            tagged = {**manifest, "mediaType": manifest_type, "platform": image_platform}
            if role == "runtime":
                # BuildKit exports image indexes that include a separate unknown-platform attestation.
                provenance = {**tagged, "platform": {"architecture": "unknown", "os": "unknown"}}
                entries = [provenance, tagged]
                if ambiguous:
                    variant = add({**image_platform, "config": {"Env": ["ROLE=other-runtime"]},
                                   "rootfs": {"type": "layers", "diff_ids": []}})
                    alternative = add({"schemaVersion": 2, "config": {**variant, "mediaType": config_type}, "layers": []})
                    entries.append({**alternative, "mediaType": manifest_type, "platform": image_platform})
                index = add({"schemaVersion": 2, "manifests": entries})
                tagged = {**index, "mediaType": index_type}
            images[role] = tagged["digest"] if native_ids else config["digest"]
            if role not in omit:
                descriptors.append(tagged)
        write("index.json", json.dumps({"schemaVersion": 2, "manifests": descriptors}).encode())
    return path, images


def reuse_fixture(tmp_path, **archive_options):
    archive, images = archive_fixture(tmp_path, **archive_options)
    revision = "a" * 40
    components = {"bridge": {"version": "0.1.1"}, "weaver": {"version": "0.0.1"}}
    report = tmp_path / "result.json"
    report.write_text(json.dumps({
        "revision": revision, "images": images, "component_inputs": components,
        "steps": [{"name": "image-" + role, "exit_code": 0} for role in images],
    }), encoding="utf-8")
    record = tmp_path / "reuse.json"
    record.write_text(json.dumps({
        "source_revision": revision, "build_report": str(report),
        "build_report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(), "oci_archive": str(archive),
    }), encoding="utf-8")
    return record, images, components


@pytest.mark.parametrize("native_ids", [False, True])
def test_reuse_resolves_original_docker_ids_from_oci_index(tmp_path, monkeypatch, native_ids):
    record, expected, components = reuse_fixture(tmp_path, native_ids=native_ids)
    inspected = []

    def check(command, **kwargs):
        if command[0] == "git":
            return b""
        assert command[:4] == ["docker", "image", "inspect", "--format"]
        inspected.append(command[-1])
        return command[-1] + " linux/amd64\n"

    monkeypatch.setattr(candidate.subprocess, "check_output", check)
    actual, evidence = candidate.reuse(tmp_path, record, "b" * 40, component_inputs=components)
    assert actual == evidence["original_oci_images"] == expected
    assert set(inspected) == set(expected.values())


@pytest.mark.parametrize("arguments", [
    {"tamper": True}, {"platform": {"architecture": "arm64", "os": "linux"}}, {"omit": ("runtime",)},
    {"native_ids": True, "ambiguous": True},
])
def test_oci_reuse_rejects_modified_unreachable_or_other_platform_images(tmp_path, monkeypatch, arguments):
    record, _, components = reuse_fixture(tmp_path, **arguments)

    def check(command, **kwargs):
        assert command[0] == "git", "Rejected archive must not reach Docker"
        return b""

    monkeypatch.setattr(candidate.subprocess, "check_output", check)
    with pytest.raises(ValueError, match="OCI"):
        candidate.reuse(tmp_path, record, "b" * 40, component_inputs=components)


def test_reuse_rejects_different_published_inputs_or_loaded_identity(tmp_path, monkeypatch):
    record, _, components = reuse_fixture(tmp_path)
    monkeypatch.setattr(candidate.subprocess, "check_output",
                        lambda command, **kwargs: b"" if command[0] == "git" else "sha256:" + "c" * 64 + " linux/amd64")
    with pytest.raises(ValueError, match="published component inputs"):
        candidate.reuse(tmp_path, record, "b" * 40, component_inputs={"bridge": {"version": "0.1.0"}})
    with pytest.raises(ValueError, match="Loaded image identity"):
        candidate.reuse(tmp_path, record, "b" * 40, component_inputs=components)


def test_service_code_change_requires_new_image_before_reading_evidence(tmp_path, monkeypatch):
    record = tmp_path / "reuse.json"
    record.write_text(json.dumps({"source_revision": "a" * 40}), encoding="utf-8")
    commands = []
    def changed(command, **kwargs):
        commands.append(command)
        return b"src/mastermind/api.py\n"
    monkeypatch.setattr(candidate.subprocess, "check_output", changed)
    with pytest.raises(ValueError, match="build inputs changed"):
        candidate.reuse(tmp_path, record, "b" * 40)
    assert len(commands) == 1
    assert {"src", "runtime", "bridge", "Dockerfile.runtime", "requirements.worker.lock"}.issubset(commands[0])

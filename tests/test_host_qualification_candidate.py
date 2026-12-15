import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "integration"
REVISION = "a" * 40
VERSION = "0.1.0"
IMAGES = {role: "sha256:" + ordinal * 64 for role, ordinal in zip(("core", "runtime", "worker"), "123", strict=True)}
MANIFEST = "sha256:" + "f" * 64
PINS = {"bridge": {"version": "0.1.1"}, "weaver": {"version": "0.0.1"}}


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ci_report(folder, revision=REVISION):
    report = folder / "ci.json"
    report.write_text(json.dumps({"schema": "mastermind.ci.v1", "status": "PASS", "revision": revision,
                                  "component_inputs": PINS, "images": IMAGES}), encoding="utf-8")
    return report


def test_rejects_a_ci_receipt_from_another_revision_before_docker(tmp_path, monkeypatch):
    candidate = load_script("build_host_candidate")
    monkeypatch.setattr(candidate, "run", lambda *unused: pytest.fail("A stale receipt reached Docker"))
    with pytest.raises(ValueError, match="exact source"):
        candidate.verified_images(ci_report(tmp_path, "b" * 40), REVISION, PINS)


def test_rejects_a_local_image_with_stale_source_metadata(tmp_path, monkeypatch):
    candidate = load_script("build_host_candidate")
    monkeypatch.setattr(candidate, "run", lambda *arguments: f"{arguments[-1]} {'b' * 40}")
    with pytest.raises(ValueError, match="identity or source"):
        candidate.verified_images(ci_report(tmp_path), REVISION, PINS)


@pytest.mark.parametrize("failed_assembly", [False, True])
def test_published_host_fixture_reuses_tested_images_and_stages_only_a_signed_bundle(tmp_path, monkeypatch, failed_assembly):
    candidate = load_script("build_host_candidate")
    checkout = tmp_path / "source"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text(f'[project]\nversion = "{VERSION}"\n', encoding="utf-8")
    fixture = tmp_path / "host-fixture"
    fixture.mkdir()
    for key_name in ("mastermind.pem", "mastermind-signing.key"):
        (fixture / key_name).touch()
    monkeypatch.setattr(candidate, "ROOT", checkout)
    monkeypatch.setattr(candidate, "FIXTURE", fixture)
    monkeypatch.setattr(sys, "argv", [
        "build_host_candidate.py", VERSION, "--servitor-installer", str(tmp_path / "installer.tar.gz"),
        "--host-helper-bundles", str(tmp_path / "helpers"), "--wyvern-bundle", str(tmp_path / "wyvern"),
        "--component-inputs", str(tmp_path / "components"), "--verified-ci", str(ci_report(tmp_path)),
    ])
    docker_commands = []
    transport_flags = []

    def mock_docker(command, *, stdout, **kwargs):
        docker_commands.append(command)
        if command[:2] == ["docker", "push"]:
            stdout.write(f"qualification-{VERSION}: digest: {MANIFEST} size: 123\n")
        return subprocess.CompletedProcess(command, 0)

    def mock_run(*arguments, cwd=checkout):
        if arguments[:2] == ("git", "status"):
            return ""
        if arguments[:2] == ("git", "rev-parse"):
            return REVISION
        if arguments[1:3] == ("scripts/component_inputs.py", "check"):
            return json.dumps({"components": PINS})
        if arguments[:2] == ("docker", "inspect"):
            return "mastermind-qualification-host mastermind-host-qualification\n"
        if arguments[:3] == ("docker", "image", "inspect"):
            item = arguments[-1]
            if item in IMAGES.values():
                return f"{item} {REVISION}"
            return json.dumps([item.rsplit(":", 1)[0] + "@" + MANIFEST])
        if arguments[1:3] == ("scripts/build_release.py", "build"):
            assert "--servitor-installer" in arguments and "--updater-bundle" not in arguments
            staged = Path(arguments[arguments.index("--output") + 1])
            staged.mkdir()
            (staged / "mastermind-release.json").write_text("{}", encoding="utf-8")
            if failed_assembly:
                raise subprocess.CalledProcessError(1, arguments)
            return ""
        if arguments[1:3] == ("scripts/build_release.py", "sign"):
            Path(arguments[3] + ".sig.json").touch()
            return ""
        if arguments[1] == "scripts/integration/prepare_release_transport.py":
            transport_flags.extend(arguments[2:])
            return ""
        if arguments[:2] == ("docker", "cp"):
            return ""
        pytest.fail(f"Unexpected command {arguments!r}")

    monkeypatch.setattr(candidate, "run", mock_run)
    monkeypatch.setattr(candidate.subprocess, "run", mock_docker)
    if failed_assembly:
        with pytest.raises(subprocess.CalledProcessError):
            candidate.main()
        assert not list(fixture.glob("release-*"))
        assert not list(fixture.glob("components-*.json"))
        assert not transport_flags
        return
    candidate.main()
    assert [command[2] for command in docker_commands if command[1] == "tag"] == list(IMAGES.values())
    assert all(command[1] != "build" for command in docker_commands)
    assert transport_flags == ["--mastermind-only"]
    assert (fixture / f"release-{VERSION}" / "mastermind-release.json.sig.json").is_file()


def test_signed_transport_is_complete_repeatable_and_rejects_rebinding(tmp_path):
    transport = load_script("prepare_release_transport")
    source = tmp_path / "candidate"
    source.mkdir()
    for name in transport.MASTERMIND_ASSETS - {"mastermind-release.json.sig.json"}:
        (source / name).write_text(name, encoding="utf-8")
    (source / "local-signing.key").touch()
    target = tmp_path / "releases" / "download" / f"mastermind-v{VERSION}"
    with pytest.raises(ValueError, match="incomplete"):
        transport.stage_signed_mastermind(source, target)
    assert not target.exists()
    (source / "mastermind-release.json.sig.json").write_text("signed fixture", encoding="utf-8")
    transport.stage_signed_mastermind(source, target)
    assert {path.name for path in target.iterdir()} == transport.MASTERMIND_ASSETS
    transport.stage_signed_mastermind(source, target)
    (source / "mastermind-compose.tar.gz").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="bytes differ"):
        transport.stage_signed_mastermind(source, target)
    assert (target / "mastermind-compose.tar.gz").read_text(encoding="utf-8") == "mastermind-compose.tar.gz"

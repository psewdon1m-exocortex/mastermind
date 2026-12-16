import hashlib
import importlib
import io
import json
import re
import shutil
import tarfile
from pathlib import Path

import pytest
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def promotion(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("release_promote"), importlib.import_module("release_candidate")


@pytest.fixture
def qualified(tmp_path, promotion):
    _, gate = promotion
    revision, manifest = "a" * 40, "b" * 64
    images = {name: "sha256:" + str(number) * 64 for number, name in enumerate(sorted(gate.COMPONENTS), 1)}
    components = {name: "ghcr.io/example/" + name + "@" + value for name, value in images.items()}
    def save(name, data):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return {"path": name, "sha256": gate.digest(path)}
    steps = []
    for name in ("repository", "exposure", "catalog", "python-lint", "bridge-check", "bridge-tests", "bridge-build",
                 "core-cli", "linux-tests", "real-worker-sandbox", "real-worker-browser", "secret-history", "secret-source",
                 "syntax-probe_host_update"):
        path = tmp_path / (name + ".log")
        path.write_text("Synthetic adversarial-test evidence; never release qualification.\n")
        steps.append({"name": name, "exit_code": 0, "command": ["synthetic-unit-fixture"], "log_sha256": gate.digest(path)})
    record = {"schema": "mastermind.release-qualification.v1", "revision": revision,
              "manifest_sha256": manifest, "components": components, "image_ids": images,
              "ci": save("ci.json", {"schema": "mastermind.ci.v1", "revision": revision, "status": "PASS", "images": images, "steps": steps})}
    record["checks"] = {name: save(name + ".json", {"schema": "mastermind.verification.v1", "revision": revision,
        "manifest_sha256": manifest, "components": components, "status": "PASS", "checks": [name], "exit_code": 0,
        "command": "synthetic-unit-fixture", "raw_evidence": [{"path": "linux-tests.log", "sha256": gate.digest(tmp_path / "linux-tests.log")} ]})
        for name in gate.CHECKS}
    record["native_runtime"] = save("soak.json", {"schema": "mastermind.native-runtime-regression.v1", "revision": revision,
        "status": "PASS", "elapsed_ms": 120_000, "checkpoints": 6, "frames": 1000, "connections": 4,
        "coordinated_mutations": 2, "portable_exports": 1, "export_bytes": 350 * 1024**2,
        "content_preserved": True, "single_copy_markers": True, "activity_delivered": True, "long_duration_stability": "NOT_TESTED_BY_OWNER_DECISION",
        "containers": [{"name": name, "image": images[name], "oom": False, "restarts": 0} for name in ("core", "runtime")]})
    security = {"schema": "mastermind.supply-chain.v1", "status": "PASS", "images": images, "reports": {}}
    for name, image_id in images.items():
        files = {}
        for suffix in (".syft.json", ".cdx.json", ".vulnerabilities.json"):
            files[suffix] = save(name + suffix, {"fixture": "unit"})["sha256"]
        security["reports"][name] = {"image_id": image_id, "severities": {}, "files": files}
    record["supply_chain"] = save("security.json", security)
    return record, tmp_path, revision, manifest, components, save


def test_complete_qualification_receipts_are_verified(qualified, promotion):
    record, path, revision, manifest, components, _ = qualified
    assert promotion[1].validate_results(record, path, revision, manifest, components) == record["image_ids"]


def test_first_stable_requires_every_profile_except_the_oldest_release_update(qualified, promotion):
    record, path, revision, manifest, components, _ = qualified
    gate = promotion[1]
    record["checks"].pop("oldest_supported_update")
    assert gate.validate_results(record, path, revision, manifest, components, first_stable=True) == record["image_ids"]
    with pytest.raises(ValueError, match="Complete profile qualification"):
        gate.validate_results(record, path, revision, manifest, components)
    record["checks"].pop("host_update")
    with pytest.raises(ValueError, match="Complete profile qualification"):
        gate.validate_results(record, path, revision, manifest, components, first_stable=True)


def test_first_stable_ignores_component_and_prerelease_tags(promotion):
    gate = promotion[1]
    rows = [
        {"tag_name": "bridge-v0.1.1", "draft": False, "prerelease": False},
        {"tag_name": "weaver-v0.0.1", "draft": False, "prerelease": False},
        {"tag_name": "mastermind-v0.1.0", "draft": False, "prerelease": True},
        {"tag_name": "mastermind-v0.0.6", "draft": True, "prerelease": False},
    ]
    gate.require_first_stable("mastermind-v0.1.0", lambda page: rows)
    with pytest.raises(ValueError, match="reserved for mastermind-v0.1.0"):
        gate.require_first_stable("mastermind-v0.1.1", lambda page: [])


def test_first_stable_checks_later_release_pages_and_fails_closed(promotion):
    gate = promotion[1]
    first_page = [{"tag_name": f"bridge-v1.0.{i}", "draft": False, "prerelease": False} for i in range(100)]
    existing = {"tag_name": "mastermind-v0.0.6", "draft": False, "prerelease": False}
    with pytest.raises(ValueError, match="mastermind-v0.0.6"):
        gate.require_first_stable("mastermind-v0.1.0", lambda page: {1: first_page, 2: [existing]}[page])
    with pytest.raises(ValueError, match="Invalid GitHub release"):
        gate.require_first_stable("mastermind-v0.1.0", lambda page: [{"tag_name": "mastermind-v0.0.6"}])


def test_ci_log_name_cannot_select_a_path(qualified, promotion):
    record, path, revision, manifest, components, save = qualified
    ci = json.loads((path / "ci.json").read_text())
    ci["steps"][-1]["name"] = "../syntax-probe_host_update"
    record["ci"] = save("ci.json", ci)
    with pytest.raises(ValueError, match="Invalid CI log name"):
        promotion[1].validate_results(record, path, revision, manifest, components)


@pytest.mark.parametrize("fault", ["stale", "missing_check", "missing_log", "changed_log", "failed_ci", "missing_ci_step",
    "changed_raw_evidence", "unbounded_soak", "smoke_soak", "interrupted_soak", "wrong_soak_image", "restart_soak",
    "oom_soak", "no_frames", "few_checkpoints", "stale_soak", "missing_mutation_soak", "missing_export_soak",
    "missing_reconnect_soak", "changed_content_soak", "duplicate_content_soak", "hidden_exclusion_soak", "small_export_soak", "lost_activity_soak",
    "unreviewed_security", "forged_security_pass", "changed_sbom", "path_escape"])
def test_incomplete_or_mismatched_evidence_never_opens_signing(qualified, promotion, fault):
    record, path, revision, manifest, components, save = qualified
    if fault == "stale":
        record["revision"] = "c" * 40
    elif fault == "missing_check":
        record["checks"].pop("host_bootstrap")
    elif fault == "missing_log":
        (path / "linux-tests.log").unlink()
    elif fault in {"changed_log", "changed_raw_evidence"}:
        (path / "linux-tests.log").write_text("altered")
    elif fault in {"failed_ci", "missing_ci_step"}:
        ci = json.loads((path / "ci.json").read_text())
        if fault == "failed_ci":
            ci["steps"][0]["exit_code"] = 1
        else:
            ci["steps"] = [step for step in ci["steps"] if step["name"] != "linux-tests"]
        record["ci"] = save("ci.json", ci)
    elif "soak" in fault or fault in {"no_frames", "few_checkpoints"}:
        soak = json.loads((path / "soak.json").read_text())
        if fault == "unbounded_soak":
            soak["elapsed_ms"] = 900_001
        elif fault in {"smoke_soak", "interrupted_soak"}:
            soak["status"] = "SMOKE_PASS" if fault == "smoke_soak" else "ENVIRONMENT_INTERRUPTED"
        elif fault == "wrong_soak_image":
            soak["containers"][0]["image"] = "sha256:" + "f" * 64
        elif fault == "restart_soak":
            soak["containers"][0]["restarts"] = 1
        elif fault == "oom_soak":
            soak["containers"][0]["oom"] = True
        elif fault == "stale_soak":
            soak["revision"] = "d" * 40
        elif fault == "missing_mutation_soak":
            soak["coordinated_mutations"] = 0
        elif fault == "missing_export_soak":
            soak["portable_exports"] = 0
        elif fault == "small_export_soak":
            soak["export_bytes"] = 1
        elif fault == "missing_reconnect_soak":
            soak["connections"] = 0
        elif fault == "changed_content_soak":
            soak["content_preserved"] = False
        elif fault == "duplicate_content_soak":
            soak["single_copy_markers"] = False
        elif fault == "hidden_exclusion_soak":
            soak.pop("long_duration_stability")
        elif fault == "lost_activity_soak":
            soak["activity_delivered"] = False
        else:
            soak["frames" if fault == "no_frames" else "checkpoints"] = 0
        record["native_runtime"] = save("soak.json", soak)
    elif fault in {"unreviewed_security", "forged_security_pass"}:
        security = json.loads((path / "security.json").read_text())
        if fault == "unreviewed_security":
            security["status"] = "REVIEW_REQUIRED"
        else:
            security["reports"]["core"]["severities"]["Critical"] = 1
        record["supply_chain"] = save("security.json", security)
    elif fault == "changed_sbom":
        (path / "core.cdx.json").write_text("{}")
    else:
        record["ci"]["path"] = "../outside.json"
    with pytest.raises((ValueError, OSError)):
        promotion[1].validate_results(record, path, revision, manifest, components)


@pytest.mark.parametrize("mismatch", [None, "dependency", "stale_proof", "missing_manifest", "changed_manifest"])
def test_producer_qualification_binds_the_published_host_tuple(qualified, promotion, monkeypatch, mismatch):
    record, candidate, _, _, _, save = qualified
    _, gate = promotion
    source = candidate / "source"
    lock = source / ".release/host-services.json"
    lock.parent.mkdir(parents=True)
    monkeypatch.setattr(gate, "ROOT", source)
    services, manifests = {}, {}
    names = ("kernel", "volt", "saturn", "chronos")
    for name in names:
        manifests[name] = save(f"{name}-release.json", {"version": "1.0.0"})
        services[name] = {"version": "1.0.0", "tag": f"{name}-v1.0.0", "revision": "c" * 40,
                          "manifest_sha256": manifests[name]["sha256"]}
    lock.write_text(json.dumps({"schema": "mastermind.host-services.v1", "services": services}), encoding="utf-8")
    for name in ("servitor", "gryphon", "wyvern"):
        (lock.parent / (name + ".version")).write_text("2.0.0\n", encoding="ascii")
    deps = dict.fromkeys(names, "1.0.0")
    deps.update(dict.fromkeys(("servitor", "updater", "servitor_backup", "gryphon", "wyvern"), "2.0.0"))
    manifest = {"qualification": {"producer_release_lock": ".release/host-services.json"},
                "files": {".release/host-services.json": gate.digest(lock)},
                "mastermind": {"host_services": services, "dependencies": deps}}
    proof, _ = gate.referenced(candidate, record["checks"]["producer_contracts"])
    proof.update(dependencies=dict(deps), producer_manifests=manifests)
    if mismatch == "dependency":
        deps["chronos"] = "0.2.7"
    elif mismatch == "stale_proof":
        proof["dependencies"]["kernel"] = "0.3.7"
    elif mismatch == "missing_manifest":
        manifests.pop("saturn")
    elif mismatch == "changed_manifest":
        (candidate / "volt-release.json").write_text("{}", encoding="utf-8")
    if mismatch:
        with pytest.raises(ValueError):
            gate.verify_producer_contracts(candidate, proof, manifest)
    else:
        gate.verify_producer_contracts(candidate, proof, manifest)


@pytest.fixture
def signed_candidate(tmp_path, promotion):
    promoter, gate = promotion
    folder = tmp_path / "public"
    folder.mkdir()
    private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    key = tmp_path / "fixture-private.pem"
    key.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / "mastermind.pem").write_bytes(private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    revision, tag, repo = "a" * 40, "mastermind-v0.0.1", "example/mastermind"
    components = {name: "ghcr.io/example/" + name + "@sha256:" + "b" * 64 for name in gate.COMPONENTS}
    body = b"Synthetic fixture bundle.\n"
    with tarfile.open(folder / "mastermind-compose.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo("README.md")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    manifest = {"schema_version": 1, "service": "mastermind", "version": "0.0.1", "database_schema": 1,
        "minimum_updater_version": "0.4.7", "files": {"README.md": hashlib.sha256(body).hexdigest()},
        "image": {"reference": components["core"].split("@")[0], "digest": "sha256:" + "b" * 64},
        "compose_bundle": {"url": f"https://github.com/{repo}/releases/download/{tag}/mastermind-compose.tar.gz",
                           "sha256": gate.digest(folder / "mastermind-compose.tar.gz")},
        "mastermind": {"profile": "mastermind.components.v1", "platform": "linux/amd64", "source_sha": revision,
            "bridge_version": "0.0.1", "obsidian_version": "1.13.7", "health_profile": "mastermind.functional.v1",
            "components": components, "model_sha256": "c" * 64, "minimum_source_schema": 1, "maximum_source_schema": 1, "saved_copy_protocol": 2,
            "dependencies": {name: "0.0.1" for name in ("kernel", "volt", "saturn", "chronos", "neptune", "updater")}}}
    (folder / "mastermind-release.json").write_text(json.dumps(manifest))
    (folder / "bootstrap.sh").write_text(promoter.bootstrap(f"https://github.com/{repo}/releases/download/{tag}",
        (folder / "mastermind.pem").read_bytes(), "0.0.1"), newline="\n")
    for name in ("core.cdx.json", "runtime.cdx.json", "worker.cdx.json", "provenance.json", "known-problems-pre-signing.json", "attestation.sigstore.json"):
        (folder / name).write_text('{"fixture":"unit; no real GitHub attestation"}')
    summary = {"schema": "mastermind.release-preflight.v1", "status": "PASS", "revision": revision, "tag": tag,
        "repository": repo, "manifest_sha256": gate.digest(folder / "mastermind-release.json"), "components": components,
        "candidate_assets": {name: gate.digest(folder / name) for name in gate.ASSETS}}
    (folder / "qualification-summary.json").write_text(json.dumps(summary))
    promoter.protect_sign(folder, key, revision, tag, repo)
    return folder, key, revision, tag, repo


@pytest.mark.skipif(not shutil.which("openssl"), reason="The real deployment verifier requires OpenSSL")
def test_real_signatures_bundle_and_bootstrap_are_bound(signed_candidate, promotion):
    folder, _, revision, tag, repo = signed_candidate
    assert promotion[0].verify_local(folder, revision, tag, repo, attestation=False)["status"] == "PASS"
    original = (folder / "bootstrap.sh").read_bytes()
    (folder / "bootstrap.sh").write_bytes(original + b"echo altered\n")
    with pytest.raises(ValueError, match="artifact changed"):
        promotion[0].verify_local(folder, revision, tag, repo, attestation=False)


@pytest.mark.parametrize("fault", ["manifest", "checksums", "signature", "missing_sbom", "wrong_key", "plain_tag", "stale_sha"])
def test_signed_asset_substitution_and_wrong_identity_fail(signed_candidate, promotion, fault):
    folder, key, revision, tag, repo = signed_candidate
    promoter, _ = promotion
    if fault == "wrong_key":
        key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=3072).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        with pytest.raises(ValueError, match="signing key differs"):
            promoter.protect_sign(folder, key, revision, tag, repo)
        return
    if fault == "plain_tag":
        tag = "v0.0.1"
    elif fault == "stale_sha":
        revision = "f" * 40
    elif fault == "missing_sbom":
        (folder / "worker.cdx.json").unlink()
    else:
        name = {"manifest": "mastermind-release.json", "checksums": "SHA256SUMS", "signature": "mastermind-release.json.sig.json"}[fault]
        path = folder / name
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises((ValueError, OSError, InvalidSignature)):
        promoter.identity(folder, revision, tag, repo)
        promoter.signed_inventory(folder)


def test_stage_never_moves_latest_and_rejects_existing_asset_changes(signed_candidate, promotion, monkeypatch):
    folder, _, revision, tag, repo = signed_candidate
    promoter, _ = promotion
    monkeypatch.setattr(promoter, "verify_local", lambda *a: None)
    class Remote:
        def __init__(self):
            self.current, self.calls = None, []
        def verify_tag(self, actual_tag, actual_revision):
            assert (actual_tag, actual_revision) == (tag, revision)
        def release(self, actual_tag):
            return self.current
        def request(self, method, route, data):
            assert method == "POST" and route == "/releases"
            assert data["make_latest"] == "false" and data["prerelease"] is True
            self.calls.append(data)
            self.current = {"id": 1, "tag_name": tag, "draft": False, "prerelease": True, "assets": []}
            return self.current
        def upload(self, release_id, path):
            assert release_id == 1
            self.current["assets"].append({"name": path.name, "size": path.stat().st_size, "digest": "sha256:" + promoter.digest(path)})
    remote = Remote()
    assert promoter.stage(folder, revision, tag, repo, remote) == 1
    count = len(remote.current["assets"])
    assert count == len(promoter.SIGNED_ASSETS)
    assert promoter.stage(folder, revision, tag, repo, remote) == 1
    assert len(remote.current["assets"]) == count and len(remote.calls) == 1
    remote.current["assets"][0]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="replacement is forbidden"):
        promoter.stage(folder, revision, tag, repo, remote)
    remote.current["prerelease"] = False
    with pytest.raises(ValueError, match="cannot be replaced"):
        promoter.stage(folder, revision, tag, repo, remote)


def test_anonymous_download_rejects_changed_bytes_with_no_retry(promotion, tmp_path, monkeypatch):
    promoter, _ = promotion
    url = "https://github.com/example/mastermind/releases/download/mastermind-v0.1.0/mastermind-compose.tar.gz"
    payload = b"bad"
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            response = io.BytesIO(payload)
            response.headers = {"Content-Length": str(len(payload))}
            return response

    monkeypatch.setattr(promoter.urllib.request, "build_opener", lambda *_: Opener())
    with pytest.raises(ValueError, match="Anonymous download differs from the signed candidate"):
        promoter.anonymous_download(url, tmp_path / "bundle.tar.gz", len(payload), hashlib.sha256(b"old").hexdigest())
    assert calls == [url]


def test_final_alias_never_moves_when_anonymous_smoke_fails(signed_candidate, promotion, monkeypatch):
    folder, _, revision, tag, repo = signed_candidate
    promoter, _ = promotion
    def unavailable(*args):
        raise ValueError("Anonymous required asset returned HTTP 404")
    monkeypatch.setattr(promoter, "anonymous_verify", unavailable)
    with pytest.raises(ValueError, match="HTTP 404"):
        promoter.finalize(folder, revision, tag, repo, object())


def test_first_stable_rechecks_release_history_before_publication(signed_candidate, promotion, monkeypatch):
    folder, _, revision, _, repo = signed_candidate
    promoter, _ = promotion
    summary = folder / "qualification-summary.json"
    summary.write_text(json.dumps({"update_qualification": "first-stable"}), encoding="utf-8")
    monkeypatch.setattr(promoter, "anonymous_verify", lambda *args: None)

    class GitHub:
        def request(self, method, path):
            assert method == "GET" and path == "/releases?per_page=100&page=1"
            return [{"tag_name": "mastermind-v0.0.6", "draft": False, "prerelease": False}]

    with pytest.raises(ValueError, match="mastermind-v0.0.6"):
        promoter.finalize(folder, revision, "mastermind-v0.1.0", repo, GitHub())


def test_registry_must_deliver_exact_tested_image_without_saved_credentials(promotion, monkeypatch):
    _, gate = promotion
    calls = []
    def pull(command, **options):
        assert command[0:2] == ["docker", "--config"]
        assert not list(Path(command[2]).iterdir())
        assert command[3:7] == ["pull", "--platform", "linux/amd64", "--quiet"]
        calls.append(command)
    monkeypatch.setattr(gate.subprocess, "run", pull)
    monkeypatch.setattr(gate.subprocess, "check_output", lambda *a, **k: "sha256:" + "a" * 64 + " linux/amd64\n")
    monkeypatch.setattr(gate, "registry_image_identities", lambda *a: {"sha256:" + "a" * 64})
    images = {"core": "ghcr.io/example/core@sha256:" + "b" * 64}
    gate.verify_registry_images(images, {"core": "sha256:" + "a" * 64})
    assert len(calls) == 1
    with pytest.raises(ValueError, match="differs from the tested"):
        gate.verify_registry_images(images, {"core": "sha256:" + "f" * 64})


def test_registry_connects_containerd_id_and_classic_id_through_verified_manifest(promotion, monkeypatch):
    _, gate = promotion
    config = "sha256:" + "c" * 64

    def entry(data):
        raw = json.dumps(data).encode()
        return "sha256:" + hashlib.sha256(raw).hexdigest(), raw

    leaf, manifest = entry({"schemaVersion": 2, "config": {"digest": config}})
    top, index = entry({"schemaVersion": 2, "manifests": [
        {"digest": leaf, "platform": {"os": "linux", "architecture": "amd64"}},
        {"digest": "sha256:" + "d" * 64, "platform": {"os": "unknown", "architecture": "unknown"}},
    ]})
    documents = {leaf: manifest, top: index}
    registry = "ghcr.io/example/core@"
    calls = []

    def command(arguments, **kwargs):
        assert arguments[:2] == ["docker", "--config"]
        assert not list(Path(arguments[2]).iterdir())
        if arguments[3:5] == ["image", "inspect"]:
            return config + " linux/amd64\n"
        assert arguments[3:7] == ["buildx", "imagetools", "inspect", "--raw"]
        identity = arguments[-1].removeprefix(registry)
        calls.append(identity)
        return documents[identity] + b"\n"

    monkeypatch.setattr(gate.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(gate.subprocess, "check_output", command)
    gate.verify_registry_images({"core": registry + top}, {"core": top})
    assert calls == [top, leaf]
    documents[leaf] = manifest.replace(config.encode(), ("sha256:" + "e" * 64).encode())
    with pytest.raises(ValueError, match="OCI digest"):
        gate.verify_registry_images({"core": registry + top}, {"core": top})


def test_final_signed_checks_preserve_both_catalog_ids(signed_candidate, promotion, monkeypatch):
    folder, _, revision, tag, repo = signed_candidate
    promoter, _ = promotion
    summary = json.loads((folder / "qualification-summary.json").read_text())
    summary["image_ids"] = {}
    monkeypatch.setattr(promoter, "verify_local", lambda *args: summary)
    monkeypatch.setattr(promoter, "verify_registry_images", lambda *args: None)
    monkeypatch.setattr(promoter, "policy_catalog", lambda *args: ({}, b"offline catalog fixture"))
    monkeypatch.setattr(promoter, "anonymous_download", lambda url, target, *a: shutil.copyfile(folder / target.name, target))
    report = {"checks": [{"id": identifier, "status": "DEFERRED"} for identifier in ("REL-06", "REL-09")]}
    (folder / "known-problems-pre-signing.json").write_text(json.dumps(report))
    verified = []
    def verify(report, catalog, lock, **kwargs):
        assert kwargs["phase"] == "final"
        assert [row["id"] for row in report["checks"]] == ["REL-06", "REL-09"]
        assert all(row["status"] == "PASS" for row in report["checks"])
        proof = json.loads((folder / "evidence/final-signed-artifacts.json").read_text())
        assert proof["problem_ids"] == ["REL-06", "REL-09"]
        verified.append(report)
    monkeypatch.setattr(promoter, "known_verify", verify)
    assert promoter.anonymous_verify(folder, revision, tag, repo)["status"] == "PASS"
    assert len(verified) == 1
    assert json.loads((folder / "known-problems-report.json").read_text()) == verified[0]


def test_release_workflow_has_no_plain_tag_or_preflight_signing_permissions():
    # BaseLoader preserves YAML's `on` key instead of interpreting it as bool.
    workflow = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"push": {"tags": ["mastermind-v*"]}}
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert jobs["preflight"]["runs-on"] == "ubuntu-24.04"
    assert jobs["preflight"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["preflight"]["environment"] == "mastermind-release-preflight"
    assert any("scripts/release_images.py resolve" in step.get("run", "") for step in jobs["preflight"]["steps"])
    assert any("scripts/release_handoff.py unseal" in step.get("run", "") for step in jobs["preflight"]["steps"])
    assert jobs["sign"]["needs"] == "preflight" and jobs["sign"]["environment"] == "mastermind-release-signing"
    assert jobs["publish"]["needs"] == "sign" and jobs["publish"]["environment"] == "mastermind-release-publication"
    assert re.findall(r"secrets\.([A-Z_]+)", json.dumps(jobs["preflight"])) == ["MASTERMIND_QUALIFICATION_TRANSFER_KEY"]
    assert "secrets." not in json.dumps(jobs["publish"])
    assert jobs["sign"]["permissions"]["contents"] == "read"
    assert jobs["publish"]["permissions"]["contents"] == "write"
    for job in ("preflight", "sign"):
        scans = [step["run"] for step in jobs[job]["steps"] if "gitleaks@" in step.get("run", "")]
        assert len(scans) == 1 and 'dir /release --config /gitleaks.toml --redact' in scans[0]
    locks = json.loads((ROOT / ".github/actions.lock.json").read_text())
    for job in jobs.values():
        for step in job["steps"]:
            if "uses" in step:
                action, commit = step["uses"].split("@")
                assert commit == locks[action]["sha"]

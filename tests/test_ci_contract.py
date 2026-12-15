import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("ref", ["refs/tags/v0.0.0", "refs/tags/mastermind-v0.0.2", "refs/tags/saturn-v0.0.1", "refs/tags/v01.0.1", "refs/tags/mastermind-v0.0.1-rc.1"])
def test_ci_rejects_foreign_malformed_or_different_version_tag(ref):
    with pytest.raises(ValueError):
        load("ci").validate_ref(ref, "0.0.1")


def test_plain_validation_cannot_publish_and_actions_match_immutable_lock():
    ci = load("ci")
    assert ci.validate_ref("refs/tags/v0.0.1", "0.0.1") == "verification"
    assert ci.validate_ref("refs/tags/mastermind-v0.0.1", "0.0.1") == "release-candidate"
    lock = json.loads((ROOT / ".github/actions.lock.json").read_text("utf-8"))
    body = (ROOT / ".github/workflows/ci.yml").read_text("utf-8")
    workflow = yaml.safe_load(body)
    read_only = {"contents": "read", "attestations": "read"}
    assert workflow["permissions"] == read_only
    assert "secrets." not in body
    for job in workflow["jobs"].values():
        assert job.get("permissions", read_only) == read_only
        for step in job["steps"]:
            if "uses" in step:
                action, digest = step["uses"].split("@")
                assert digest == lock[action]["sha"]


def test_candidate_workflow_uses_the_same_read_only_ci_before_registry_write():
    def read(name):
        return yaml.load((ROOT / (".github/workflows/" + name + ".yml")).read_text(), Loader=yaml.BaseLoader)

    ci, workflow = read("ci"), read("candidate")
    assert workflow["on"] == {"push": {"tags": ["mastermind-candidate-v*"]}}
    assert "mastermind-candidate-v*" not in ci["on"]["push"]["tags"]
    jobs = workflow["jobs"]
    assert jobs["verify"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["verify"]["with"] == {"release_candidate": "true"}
    assert jobs["verify"]["permissions"] == {"contents": "read", "attestations": "read"}
    assert jobs["registry"]["needs"] == "verify"
    assert jobs["registry"]["permissions"] == {"contents": "read", "packages": "write"}
    assert "secrets." not in json.dumps(workflow)
    assert sum("GHCR_TOKEN" in step.get("env", {}) for step in jobs["registry"]["steps"]) == 1
    assert any(step.get("with", {}).get("artifact-ids") == "${{ needs.verify.outputs.images }}"
               for step in jobs["registry"]["steps"])
    steps = ci["jobs"]["verify"]["steps"]
    for command in ("release_images.py export", "hosted_native_regression.py"):
        assert any(command in step.get("run", "") and step.get("if") == "inputs.release_candidate" for step in steps)
    lock = json.loads((ROOT / ".github/actions.lock.json").read_text("utf-8"))
    for step in jobs["registry"]["steps"]:
        if "uses" in step:
            action, digest = step["uses"].split("@")
            assert digest == lock[action]["sha"]


def test_candidate_tag_binds_exact_committed_version_and_source():
    ci, images = load("ci"), load("release_images")
    revision = "b" * 40
    tag = images.candidate_tag("0.1.0", revision)
    assert ci.validate_ref("refs/tags/" + tag, "0.1.0", revision) == "release-candidate"
    for tag_revision, version in (("c" * 40, "0.1.0"), (revision, "0.1.1")):
        with pytest.raises(ValueError):
            ci.validate_ref("refs/tags/" + tag, version, tag_revision)


def test_stable_promotion_requires_the_selected_hosted_receipt():
    images = load("release_images")
    revision, repository = "b" * 40, "example/mastermind"
    tag = images.candidate_tag("0.1.0", revision)
    run = {"event": "push", "conclusion": "success", "path": images.WORKFLOW, "head_sha": revision,
           "head_branch": tag, "id": 4, "run_attempt": 2}
    assert images.find_run([{**run, "head_branch": "main"}, {**run, "event": "workflow_dispatch"}, run],
                           revision, tag) == (4, 2)
    with pytest.raises(ValueError):
        images.find_run([{**run, "conclusion": "failure"}], revision, tag)
    qualification = {"components": {"core": "image"}, "image_ids": {"core": "id"},
                     **{key: {"sha256": "a" * 64} for key in ("ci", "native_runtime", "supply_chain")}}
    receipt = {"schema": images.SCHEMA, "status": "PASS", "workflow": images.WORKFLOW, "repository": repository,
               "revision": revision, "tag": tag, "run_id": 4, "run_attempt": 2,
               "image_ids": qualification["image_ids"], "components": qualification["components"],
               **dict.fromkeys(("ci_sha256", "native_sha256", "supply_chain_sha256"), "a" * 64)}
    images.verify_receipt(receipt, qualification, revision, repository, "0.1.0", 4, 2)
    for change in ({"run_attempt": 1}, {"image_ids": {}}, {"components": {}}, {"native_sha256": "e" * 64}):
        with pytest.raises(ValueError):
            images.verify_receipt({**receipt, **change}, qualification, revision, repository, "0.1.0", 4, 2)


@pytest.mark.parametrize("component", ["bridge", "weaver"])
def test_component_build_is_read_only_and_only_its_tag_can_publish_verified_artifacts(component):
    body = (ROOT / f".github/workflows/{component}.yml").read_text("utf-8")
    workflow = yaml.load(body, Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"pull_request", "push", "workflow_dispatch"}
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert workflow["on"]["push"]["tags"] == [f"{component}-v*"]
    assert workflow["on"]["pull_request"]["paths"] == workflow["on"]["push"]["paths"]
    assert workflow["permissions"] == {"contents": "read"}
    build, publish = workflow["jobs"]["build"], workflow["jobs"]["publish"]
    assert build.get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert "github.token" not in json.dumps(build) and "secrets." not in body
    assert publish["needs"] == "build"
    assert publish["permissions"] == {"contents": "write", "id-token": "write", "attestations": "write"}
    assert publish["if"] == f"github.event_name == 'push' && startsWith(github.ref, 'refs/tags/{component}-v')"
    assert all(not job["runs-on"].startswith("self-hosted") for job in (build, publish))
    assert not any("npm " in step.get("run", "") for step in publish["steps"])
    verification = next(step for step in publish["steps"] if f"{component}_release.py verify" in step.get("run", ""))
    assert "GH_TOKEN" not in verification.get("env", {})
    assert publish["steps"][-2]["uses"].startswith("actions/attest-build-provenance@")
    assert publish["steps"][-1]["env"]["GH_TOKEN"] == "${{ github.token }}"
    lock = json.loads((ROOT / ".github/actions.lock.json").read_text("utf-8"))
    for job in (build, publish):
        for step in job["steps"]:
            if "uses" in step:
                action, digest = step["uses"].split("@")
                assert digest == lock[action]["sha"]
                if action == "actions/checkout":
                    assert step["with"]["persist-credentials"] == "false"


@pytest.fixture
def audit(tmp_path, monkeypatch):
    gate = load("pre_push")
    revision, base = "a" * 40, "b" * 40
    monkeypatch.setattr(gate, "changed_paths", lambda *_: ["src/mastermind/api.py"])
    proof = {"schema": "mastermind.verification.v1", "status": "PASS", "revision": revision,
             "command": "python scripts/qualification.py", "exit_code": 0, "areas": sorted(gate.AREAS)}
    path = tmp_path / "proof.json"
    path.write_text(json.dumps(proof))
    rows = [{"area": area, "status": "PASS", "assessment": "Inspected route changes and exercised the applicable boundary.",
             "inspected_paths": ["src/mastermind/api.py"],
             "evidence": [{"path": "proof.json", "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]} for area in sorted(gate.AREAS)]
    record = {"schema": "mastermind.pre-push.v1", "revision": revision, "base_revision": base,
              "changed_paths": ["src/mastermind/api.py"], "areas": rows}
    return record, lambda value: gate.verify(value, root=tmp_path, evidence_root=tmp_path, base=base, revision=revision)


@pytest.mark.parametrize("fault", ["security_na", "private_na", "missing_area", "stale_diff", "unknown", "no_proof", "wrong_proof", "unreviewed_path"])
def test_incomplete_outgoing_review_blocks_push(audit, fault):
    original, verify = audit
    assert verify(original)["status"] == "PASS"
    value = copy.deepcopy(original)
    if fault.endswith("_na"):
        next(row for row in value["areas"] if row["area"] == ("security" if fault == "security_na" else "private_exposure"))["status"] = "N/A"
    elif fault == "missing_area":
        value["areas"].pop()
    elif fault == "stale_diff":
        value["changed_paths"] = []
    elif fault == "unknown":
        value["areas"][0]["status"] = "UNKNOWN"
    elif fault == "no_proof":
        value["areas"][0]["evidence"] = []
    elif fault == "wrong_proof":
        value["areas"][0]["evidence"][0]["sha256"] = "e" * 64
    else:
        value["areas"][0]["inspected_paths"] = ["unreviewed"]
    with pytest.raises(ValueError):
        verify(value)

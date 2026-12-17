"""Exercise a real signed group upgrade and data-preserving return on a disposable host."""
import hashlib
import json
import sys
from pathlib import Path

from hosted_signed_bootstrap import FIXTURE_ORIGIN, HOST, HOST_ROOT, run
from hosted_update_discovery import configure_discovery


def verify_fixture_preparation(output, version, manifest_sha256):
    script = Path(__file__).with_name("probe_host_update_preparation.py")
    remote = FIXTURE_ORIGIN + "/probe_host_update_preparation.py"
    run("docker", "cp", str(script), f"{HOST}:{remote}")
    log = run("docker", "exec", HOST, "python3", remote, version, manifest_sha256, timeout=520)
    (output / f"preparation-{version}.log").write_text(log, encoding="utf-8")


def verify_update_receipt(path, expected_version, previous_version, expected_sha):
    receipt = json.loads(path.read_bytes())
    if (receipt["state"]["phase"] != "COMPLETED" or receipt["previous_version"] != previous_version
            or not any(event["phase"] == "OPERATOR_COPY_VERIFIED" for event in receipt["events"])
            or not receipt["preservation"]["path"]):
        raise ValueError(f"The signed {expected_version} update and verified operator copy did not complete")
    installed = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/mastermind-release.json"))
    actual_sha = run("docker", "exec", HOST, "sha256sum", HOST_ROOT + "/mastermind-release.json").split()[0]
    if installed["version"] != expected_version or expected_sha != actual_sha:
        raise ValueError("Group update activated a different signed release")
    return receipt


def exercise_signed_update(stage, output, installed, installer, helpers, wyvern, *, large_sample=None):
    version = installed["version"]
    major, minor, patch = version.split(".")
    target = f"{major}.{minor}.{int(patch) + 1}"
    command = (
        sys.executable, "scripts/integration/build_host_candidate.py", target, "--base", str(Path.cwd()),
        "--servitor-installer", str(installer), "--host-helper-bundles", str(helpers), "--wyvern-bundle", str(wyvern),
        "--component-inputs", ".local/verify-components",
    )
    (output / "update-build.log").write_text(run(*command, timeout=1200), encoding="utf-8")
    target_manifest = Path(".local/host-fixture") / ("release-" + target) / "mastermind-release.json"
    target_sha = hashlib.sha256(target_manifest.read_bytes()).hexdigest()
    configured = configure_discovery(stage, installed, [version, target])
    if configured != ["mastermind-v" + version, "mastermind-v" + target]:
        raise ValueError("Unexpected signed update discovery inventory")
    verify_fixture_preparation(output, target, target_sha)
    (output / "group-update.log").write_text(run("node", "scripts/probe_host_update.cjs", target, timeout=1250), encoding="utf-8")
    updated = verify_update_receipt(Path(f"artifacts/host-update-{target}.json"), target, version, target_sha)
    if large_sample is not None:
        from hosted_large_handoff import check_large_copy
        outbound = check_large_copy(updated, large_sample)
    (output / "group-return.log").write_text(
        run("node", "scripts/probe_host_update.cjs", version, "--manual-rollback", timeout=1250), encoding="utf-8",
    )
    returned = verify_update_receipt(Path(f"artifacts/host-manual-rollback-{version}.json"), version, target,
                                     installed["manifest_sha256"])
    proof = {"schema": "mastermind.hosted-group-update.v1", "status": "PASS", "revision": installed["revision"],
             "manifest_sha256": installed["manifest_sha256"], "components": installed["components"],
             "fixture_version": target, "fixture_manifest_sha256": target_sha, "update": updated, "return": returned}
    (output / "group-update.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    if large_sample is not None:
        from hosted_large_handoff import LIMIT_BYTES
        inbound = check_large_copy(returned, large_sample)
        large = {key: proof[key] for key in ("status", "revision", "manifest_sha256", "components")}
        large.update(schema="mastermind.hosted-large-handoff.v1", configured_limit=LIMIT_BYTES, attachment=large_sample,
                     operator_copies=[outbound, inbound])
        (output / "large-handoff.json").write_text(json.dumps(large, indent=2) + "\n", encoding="utf-8")
    return proof

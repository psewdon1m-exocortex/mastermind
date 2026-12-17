"""Verify saved-copy recovery after interrupting an owned signed fault candidate."""
import json
import subprocess
import sys
from pathlib import Path

from hosted_signed_bootstrap import FIXTURE_ORIGIN, HOST, HOST_ROOT, PROJECT, digest, run
from hosted_update_discovery import configure_discovery
from hosted_update_fixture import verify_fixture_preparation


def exercise_fault_recovery(stage, output, installed, installer, helpers, wyvern):
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST).strip()
    if identity != f"{HOST} {PROJECT}":
        raise ValueError("Fault recovery requires the disposable qualification host")
    version = installed["version"]
    major, minor, patch = version.split(".")
    target = f"{major}.{minor}.{int(patch) + 2}"
    command = (sys.executable, "scripts/integration/build_host_candidate.py", target, "--fault", "delay",
               "--base", str(Path.cwd()), "--servitor-installer", str(installer), "--host-helper-bundles", str(helpers),
               "--wyvern-bundle", str(wyvern), "--component-inputs", ".local/verify-components")
    (output / "fault-build.log").write_text(run(*command, timeout=1200), encoding="utf-8")
    fault_manifest = Path(".local/host-fixture") / ("release-" + target) / "mastermind-release.json"
    if json.loads(fault_manifest.read_bytes())["version"] != target:
        raise ValueError("The signed delay fixture uses the wrong version")
    channel = stage / "fault-release-discovery"
    channel.mkdir(mode=0o700)
    configure_discovery(channel, installed, [version, target])
    verify_fixture_preparation(output, target, digest(fault_manifest))
    probe = FIXTURE_ORIGIN + "/interrupt_host_update.py"
    run("docker", "cp", "scripts/integration/interrupt_host_update.py", f"{HOST}:{probe}")
    with (
        (output / "fault-systemd.log").open("w", encoding="utf-8") as journal,
        subprocess.Popen(["docker", "exec", HOST, "python3", probe, target],
                         stdout=journal, stderr=subprocess.STDOUT) as interrupt,
    ):
        try:
            browser = run("node", "scripts/probe_host_update.cjs", target, "--recover-saved-copy", timeout=420)
            if interrupt.wait(timeout=300) != 0:
                raise ValueError("The observed Servitor fault did not reach verified rollback")
            (output / "fault-browser.log").write_text(browser, encoding="utf-8")
        finally:
            if interrupt.poll() is None:
                interrupt.terminate()
    evidence = json.loads(Path(f"artifacts/host-update-{target}.json").read_bytes())
    observed = [json.loads(line) for line in (output / "fault-systemd.log").read_text().splitlines() if line.startswith("{")]
    original = [row for row in evidence["events"] if row["phase"] == "OPERATOR_COPY_VERIFIED"]
    returned = [row for row in evidence["events"] if row["phase"] == "ORIGINAL_COPY_RETURNED"]
    job_id = evidence["state"]["job_id"]
    injected = [row for row in observed if row.get("status") == "INJECTED"]
    rolled_back = [row for row in observed if row.get("state") == "ROLLED_BACK"]
    if (len(original) != 1 or len(returned) != 1 or original[0]["sha256"] != returned[0]["sha256"]
            or original[0]["request_id"] != returned[0]["request_id"]
            or evidence["state"]["request_id"] != original[0]["request_id"]
            or evidence["state"]["phase"] != "ROLLED_BACK" or not job_id
            or len(injected) != 1 or injected[0].get("candidate_write_observed") is not True
            or injected[0].get("job_id") != job_id or injected[0].get("version") != target
            or len(rolled_back) != 1 or rolled_back[0].get("job_id") != job_id):
        raise ValueError("The interruption receipt does not prove recovery from the original saved bytes")
    actual = run("docker", "exec", HOST, "sha256sum", HOST_ROOT + "/mastermind-release.json").split()[0]
    if actual != installed["manifest_sha256"]:
        raise ValueError("The recovered host has a different signed component group")
    proof = {"schema": "mastermind.hosted-fault-recovery.v1", "status": "PASS", "revision": installed["revision"],
             "manifest_sha256": actual, "components": installed["components"], "fault_manifest_sha256": digest(fault_manifest),
             "retained_copy": original[0], "recovery": evidence, "process": observed}
    (output / "fault-recovery.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    return proof

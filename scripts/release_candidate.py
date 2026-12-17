"""Validate an already qualified candidate before a job can access release secrets.

The candidate directory contains immutable outputs from the completed local,
host and native qualification. Promotion verifies those outputs and reuses the
tested images.
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from image_candidate import DIGEST, index_entries
from known_problems_gate import evidence_file, policy_catalog, read_json, require
from known_problems_gate import verify as known_verify
from pre_push import verify as push_verify
from supply_chain import vulnerability_summary
from validate_repository import versions

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = {"core", "runtime", "worker"}
CHECKS = {"storage_recovery", "native_runtime", "producer_contracts", "shell_browser", "crusher",
          "security_boundaries", "host_bootstrap", "host_install_repair", "host_update",
          "oldest_supported_update", "fault_recovery", "large_handoff", "reader_pipelines", "resource_limits"}
FIRST_STABLE = "mastermind-v0.1.0"
STABLE_TAG = re.compile(r"mastermind-v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
ASSETS = {"mastermind-release.json", "mastermind-compose.tar.gz", "mastermind.pem", "bootstrap.sh",
          "core.cdx.json", "runtime.cdx.json", "worker.cdx.json", "provenance.json"}
SHA = re.compile(r"[a-f0-9]{64}")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def referenced(candidate, reference):
    require(isinstance(reference, dict) and SHA.fullmatch(reference.get("sha256", "")), "Hashed evidence reference required")
    path = evidence_file(candidate, reference.get("path"))
    require(digest(path) == reference["sha256"], "Candidate evidence digest differs: " + path.name)
    return read_json(path), path


def verify_producer_contracts(candidate, proof, manifest):
    lock_name = ".release/host-services.json"
    lock_path = ROOT / lock_name
    lock = read_json(lock_path)
    services = lock.get("services", {})
    require(lock.get("schema") == "mastermind.host-services.v1" and
            set(services) == {"kernel", "volt", "saturn", "chronos"}, "Invalid host service release pins")
    versions = {name: entry["version"] for name, entry in services.items()}
    versions.update({name: (ROOT / ".release" / (name + ".version")).read_text("ascii").strip()
                     for name in ("servitor", "gryphon", "wyvern")})
    versions.update(updater=versions["servitor"], servitor_backup=versions["servitor"])
    group = manifest["mastermind"]
    require(manifest.get("qualification", {}).get("producer_release_lock") == lock_name and
            manifest.get("files", {}).get(lock_name) == digest(lock_path) and
            group.get("host_services") == services and group.get("dependencies") == versions,
            "Candidate producer tuple differs from the pinned host releases")
    require(proof.get("dependencies") == versions, "Producer qualification used a different dependency tuple")
    manifests = proof.get("producer_manifests", {})
    require(isinstance(manifests, dict) and set(manifests) == set(services),
            "Exact published producer manifests are required for host qualification")
    for name, pin in services.items():
        reference = manifests[name]
        require(isinstance(reference, dict) and reference.get("sha256") == pin["manifest_sha256"],
                "Producer qualification used a different published manifest: " + name)
        published, _ = referenced(candidate, reference)
        require(published.get("version") == pin["version"], "Producer manifest version differs: " + name)


def registry_image_identities(docker, reference):
    """Bind store-specific Docker IDs to the same immutable Linux amd64 registry image."""
    repository, separator, current = reference.rpartition("@")
    require(separator and re.fullmatch(r"ghcr\.io/[a-z0-9_.-]+/[a-z0-9_./-]+", repository) and DIGEST.fullmatch(current),
            "An immutable GHCR image is required for identity resolution")
    identities = set()
    for _ in range(8):
        raw = subprocess.check_output([*docker, "buildx", "imagetools", "inspect", "--raw", repository + "@" + current],
                                      timeout=120)
        require(len(raw) <= 2 * 1024**2 and any("sha256:" + hashlib.sha256(body).hexdigest() == current
                for body in (raw, raw.removesuffix(b"\n"))), "Registry OCI digest differs from the qualified image")
        document = json.loads(raw)
        require(isinstance(document, dict) and document.get("schemaVersion") == 2, "Invalid registry OCI document")
        identities.add(current)
        if "manifests" not in document:
            descriptor = document.get("config")
            require(isinstance(descriptor, dict), "Missing registry OCI configuration descriptor")
            config = descriptor.get("digest", "")
            require(isinstance(config, str) and DIGEST.fullmatch(config), "Invalid registry OCI configuration identity")
            return identities | {config}
        manifests = [entry for entry in index_entries(document) if isinstance(entry.get("platform"), dict) and
                     (entry["platform"].get("os"), entry["platform"].get("architecture")) == ("linux", "amd64")]
        require(len(manifests) == 1, "Registry OCI index must identify exactly one Linux amd64 image")
        current = manifests[0].get("digest", "")
        require(isinstance(current, str) and DIGEST.fullmatch(current), "Invalid registry OCI manifest identity")
    raise ValueError("Registry OCI index exceeds the allowed depth")


def verify_registry_images(components, identities):
    # Empty Docker client configuration proves anonymous installer access. The
    # image manifests are immutable; this never creates/moves a registry tag.
    with tempfile.TemporaryDirectory(prefix="mastermind-anonymous-registry-") as temporary:
        docker = ["docker", "--config", temporary]
        for name, reference in sorted(components.items()):
            subprocess.run([*docker, "pull", "--platform", "linux/amd64", "--quiet", reference],
                           check=True, capture_output=True, timeout=900)
            actual, platform = subprocess.check_output([*docker, "image", "inspect", "--format",
                "{{.Id}} {{.Os}}/{{.Architecture}}", reference], text=True, timeout=120).split()
            require(platform == "linux/amd64", "Registry image has a different platform: " + name)
            if actual != identities[name]:
                require({actual, identities[name]} <= registry_image_identities(docker, reference),
                        "Registry image differs from the tested object: " + name)


def require_first_stable(tag, read_page):
    require(tag == FIRST_STABLE, "First stable qualification is reserved for " + FIRST_STABLE)
    for page in range(1, 101):
        releases = read_page(page)
        require(isinstance(releases, list) and len(releases) <= 100, "Invalid GitHub releases page")
        for release in releases:
            require(isinstance(release, dict) and isinstance(release.get("tag_name"), str) and
                    type(release.get("draft")) is bool and type(release.get("prerelease")) is bool,
                    "Invalid GitHub release metadata")
            release_tag = release["tag_name"]
            if not release["draft"] and not release["prerelease"] and STABLE_TAG.fullmatch(release_tag):
                raise ValueError("Existing stable Mastermind requires update qualification: " + release_tag)
        if len(releases) < 100:
            return
    raise ValueError("Mastermind release history exceeds the verified page limit")


def validate_ci(ci, ci_path, candidate, revision, identities):
    require(set(identities) == COMPONENTS and all(re.fullmatch(r"sha256:[a-f0-9]{64}", v) for v in identities.values()),
            "Complete tested image identities are required")
    require(ci.get("schema") == "mastermind.ci.v1" and ci.get("revision") == revision and
            ci.get("status") == "PASS" and ci.get("images") == identities, "Full exact-image CI did not pass")
    steps = ci.get("steps", [])
    names = {step.get("name") for step in steps}
    module_checks = {"published-components"} if ci.get("component_inputs") else {"bridge-check", "bridge-tests", "bridge-build"}
    require(len(names) == len(steps) and {"repository", "exposure", "catalog", "python-lint", "core-cli",
            "linux-tests", "real-worker-sandbox", "real-worker-browser", "secret-history", "secret-source", *module_checks} <= names,
            "Required CI commands are missing or repeated")
    for step in steps:
        require(type(step.get("exit_code")) is int and step["exit_code"] == 0 and step.get("command"), "CI command failed or was not executed")
        name = step["name"]
        require(re.fullmatch(r"[a-z0-9_-]+", name), "Invalid CI log name")
        log = evidence_file(candidate, (ci_path.parent / (name + ".log")).relative_to(candidate).as_posix())
        require(digest(log) == step.get("log_sha256"), "Executed CI log changed")
    return names


def validate_native(soak, revision, identities):
    require(soak.get("schema") == "mastermind.native-runtime-regression.v1" and
            soak.get("revision") == revision and soak.get("status") == "PASS" and
            0 < soak.get("elapsed_ms", 0) <= 900_000 and soak.get("checkpoints", 0) >= 6 and
            soak.get("frames", 0) > 0 and soak.get("connections", 0) >= 3 and
            soak.get("coordinated_mutations", 0) >= 2 and soak.get("portable_exports", 0) >= 1 and
            soak.get("export_bytes", 0) >= 350 * 1024**2 and
            soak.get("content_preserved") is True and soak.get("single_copy_markers") is True and soak.get("activity_delivered") is True and
            soak.get("long_duration_stability") == "NOT_TESTED_BY_OWNER_DECISION",
            "Complete bounded native regression and explicit long-duration exclusion are required")
    containers = soak.get("containers", [])
    require(len(containers) == 2 and {item.get("name") for item in containers} == {"core", "runtime"} and
            all(item.get("image") == identities[item["name"]] and item.get("oom") is False and
                item.get("restarts") == 0 for item in containers), "Native regression used different images or had a container failure")


def validate_supply_chain(security, security_path, candidate, identities):
    require(security.get("schema") == "mastermind.supply-chain.v1" and security.get("status") == "PASS" and
            security.get("images") == identities and set(security.get("reports", {})) == COMPONENTS,
            "Unresolved supply-chain findings block release signing")
    for component, report in security["reports"].items():
        require(report.get("image_id") == identities[component] and
                all(report.get("severities", {}).get(level, 0) == 0 for level in ("High", "Critical")),
                "High/Critical findings require remediation and a fresh scan")
        for suffix in (".syft.json", ".cdx.json", ".vulnerabilities.json"):
            path = evidence_file(candidate, (security_path.parent / (component + suffix)).relative_to(candidate).as_posix())
            require(digest(path) == report.get("files", {}).get(suffix), "Security report changed")
            if suffix == ".vulnerabilities.json" and "vendor_fixed" in report:
                raw = json.loads(path.read_bytes())
                counts, fixes = vulnerability_summary(raw)
                require(counts == report["severities"] and fixes == report["vendor_fixed"],
                        "Vendor-fixed findings differ from the raw scanner report and Canonical advisory")


def validate_results(record, candidate, revision, manifest_digest, components, *, first_stable=False):
    require(record.get("schema") == "mastermind.release-qualification.v1" and record.get("revision") == revision and
            record.get("manifest_sha256") == manifest_digest and record.get("components") == components,
            "Qualification belongs to another source or artifact set")
    identities = record.get("image_ids", {})
    ci, ci_path = referenced(candidate, record.get("ci"))
    validate_ci(ci, ci_path, candidate, revision, identities)
    expected_checks = CHECKS - {"oldest_supported_update"} if first_stable else CHECKS
    require(set(record.get("checks", {})) == expected_checks, "Complete profile qualification is required")
    for name, reference in record["checks"].items():
        proof, _ = referenced(candidate, reference)
        require(proof.get("schema") == "mastermind.verification.v1" and proof.get("revision") == revision and
                proof.get("manifest_sha256") == manifest_digest and proof.get("status") == "PASS" and
                proof.get("components") == components and name in proof.get("checks", []) and
                type(proof.get("exit_code")) is int and proof["exit_code"] == 0 and proof.get("command"),
                name + ": missing, failed or stale executed qualification")
        require(proof.get("raw_evidence"), name + ": raw executed output is required")
        for raw in proof["raw_evidence"]:
            path = evidence_file(candidate, raw.get("path"))
            require(digest(path) == raw.get("sha256"), name + ": original execution output changed")
    soak, _ = referenced(candidate, record.get("native_runtime"))
    validate_native(soak, revision, identities)
    security, security_path = referenced(candidate, record.get("supply_chain"))
    validate_supply_chain(security, security_path, candidate, identities)
    return identities


def prepare(candidate, output, central, revision, tag, repository, registry, run, attempt):
    require(re.fullmatch(r"[a-f0-9]{40}", revision), "Full candidate revision required")
    require(tag == "mastermind-v" + versions(ROOT) and tag != "mastermind-v0.0.0", "Exact service release tag required")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository), "Exact repository required")
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    tagged = subprocess.check_output(["git", "rev-parse", "refs/tags/" + tag + "^{commit}"], cwd=ROOT, text=True).strip()
    require(actual == tagged == revision and not subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT), "Clean immutable tagged source required")
    candidate = candidate.resolve()
    record = read_json(candidate / "qualification.json")
    from release_images import verify_receipt

    verify_receipt(read_json(registry), record, revision, repository, tag.removeprefix("mastermind-v"), run, attempt)
    payload = candidate / "payload"
    require(set(record.get("assets", {})) == ASSETS and
            {path.name for path in payload.iterdir()} == ASSETS, "Public candidate asset inventory must be exact")
    for name, checksum in record["assets"].items():
        path = evidence_file(candidate, "payload/" + name)
        require(digest(path) == checksum, "Candidate asset changed: " + name)
    manifest = read_json(payload / "mastermind-release.json")
    manifest_digest = digest(payload / "mastermind-release.json")
    require(manifest.get("service") == "mastermind" and manifest.get("version") == tag.removeprefix("mastermind-v") and
            manifest.get("mastermind", {}).get("source_sha") == revision, "Manifest identity differs from tag")
    dependencies = manifest["mastermind"].get("dependencies", {})
    servitor_version = (ROOT / ".release/servitor.version").read_text("ascii").strip()
    backup_name = "vendor/servitor-backup/servitor-" + servitor_version + "-linux-amd64.tar.gz"
    require(dependencies.get("servitor") == dependencies.get("servitor_backup") == servitor_version and
            manifest.get("files", {}).get(backup_name) ==
            (ROOT / ".release/servitor-backup.sha256").read_text("ascii").strip(),
            "Production candidate must include the tested signed Servitor and backup payload")
    components = manifest["mastermind"]["components"]
    require(set(components) == COMPONENTS and all(re.fullmatch(
        r"ghcr\.io/[a-z0-9_.-]+/[a-z0-9_./-]+@sha256:[a-f0-9]{64}", value) for value in components.values()),
        "Production qualification requires the three immutable registry references")
    require(manifest.get("compose_bundle") == {
        "url": f"https://github.com/{repository}/releases/download/{tag}/mastermind-compose.tar.gz",
        "sha256": digest(payload / "mastermind-compose.tar.gz")}, "Bundle URL or bytes differ from this immutable release")
    from component_inputs import gh
    from component_inputs import read_lock as read_component_pins

    pins = read_component_pins()["components"]
    ci, _ = referenced(candidate, record["ci"])
    require(manifest["mastermind"].get("embedded") == pins and ci.get("component_inputs") == pins and
            manifest["mastermind"].get("bridge_version") == pins["bridge"]["version"] and
            manifest["mastermind"].get("weaver_version") == pins["weaver"]["version"],
            "Tested group and release manifest must share the exact published component inputs")
    first_stable = "oldest_supported_update" not in record.get("checks", {})
    if first_stable:
        require_first_stable(tag, lambda page: json.loads(
            gh("api", "--hostname", "github.com", f"repos/{repository}/releases?per_page=100&page={page}")))
    identities = validate_results(record, candidate, revision, manifest_digest, components, first_stable=first_stable)
    security, _ = referenced(candidate, record["supply_chain"])
    for name in COMPONENTS:
        require(record["assets"][name + ".cdx.json"] == security["reports"][name]["files"][".cdx.json"],
                "Public SBOM differs from the exact image scan")
    provenance = read_json(payload / "provenance.json")
    require(provenance.get("schema") == "mastermind.image-provenance.v1" and provenance.get("revision") == revision and
            provenance.get("components") == components and provenance.get("image_ids") == identities and
            provenance.get("ci_sha256") == record["ci"]["sha256"] and provenance.get("manifest_sha256") == manifest_digest,
            "Image build provenance differs from the tested source, CI output or manifest")
    producer_proof, _ = referenced(candidate, record["checks"]["producer_contracts"])
    verify_producer_contracts(candidate, producer_proof, manifest)
    lock, catalog = policy_catalog(ROOT, central)
    known, _ = referenced(candidate, record.get("known_problems"))
    known_result = known_verify(known, catalog, lock, revision=revision, tag=tag, phase="pre-signing",
                                evidence_root=candidate, manifest_sha256=manifest_digest)
    audit, _ = referenced(candidate, record.get("pre_push"))
    push_verify(audit, root=ROOT, evidence_root=candidate, base=audit.get("base_revision"), revision=revision)
    verify_registry_images(components, identities)
    require(not output.exists(), "Promotion output is immutable; use a fresh directory")
    output.mkdir(parents=True)
    for name in ASSETS:
        shutil.copyfile(payload / name, output / name)
    summary = {"schema": "mastermind.release-preflight.v1", "status": "PASS", "revision": revision, "tag": tag,
               "repository": repository, "manifest_sha256": manifest_digest, "components": components,
               "image_ids": identities, "checks": sorted(record["checks"]), "qualification_sha256": digest(candidate / "qualification.json"),
               "update_qualification": "first-stable" if first_stable else "supported-source",
               "native_runtime": record["native_runtime"]["sha256"], "supply_chain": record["supply_chain"]["sha256"],
               "known_problems": known_result, "candidate_assets": record["assets"]}
    summary["hosted_image_run"] = {"id": run, "attempt": attempt, "receipt_sha256": digest(registry)}
    (output / "qualification-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    (output / "known-problems-pre-signing.json").write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8", newline="\n")
    # Only public, individually checked outputs enter the GitHub job artifact.
    public_evidence = output / "evidence"
    for row in known["checks"]:
        for reference in row.get("evidence", []):
            source = evidence_file(candidate, reference["path"])
            target = public_evidence / reference["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    require(all(digest(output / name) == checksum for name, checksum in record["assets"].items()),
            "Candidate changed during promotion copy")
    known_verify(known, catalog, lock, revision=revision, tag=tag, phase="pre-signing",
                 evidence_root=public_evidence, manifest_sha256=manifest_digest)
    return summary


def main():
    parser = argparse.ArgumentParser()
    for name in ("candidate", "output", "central", "registry"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("revision", "tag", "repository"):
        parser.add_argument("--" + name, required=True)
    for name in ("run", "attempt"):
        parser.add_argument("--" + name, type=int, required=True)
    args = parser.parse_args()
    try:
        result = prepare(args.candidate, args.output, args.central, args.revision, args.tag, args.repository,
                         args.registry, args.run, args.attempt)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = {"status": "FAIL", "reason": str(error)}
    print(json.dumps(result))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

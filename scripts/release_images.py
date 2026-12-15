"""Transfer and publish the three images built by release candidate CI."""
import argparse
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from image_candidate import DIGEST, archive_image_ids
from known_problems_gate import read_json, require
from release_candidate import (
    COMPONENTS,
    digest,
    registry_image_identities,
    validate_ci,
    validate_native,
    validate_supply_chain,
)
from validate_repository import versions

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "mastermind.hosted-release-images.v1"
WORKFLOW = ".github/workflows/candidate.yml"
REVISION = re.compile(r"[a-f0-9]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ARCHIVE = "images.tar"


def candidate_tag(version, revision):
    require(re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version)
            and version != "0.0.0" and REVISION.fullmatch(revision), "Exact nonzero version and full candidate revision required")
    return f"mastermind-candidate-v{version}-{revision[:12]}"


def checkout(revision, tag):
    require(tag == candidate_tag(versions(ROOT), revision), "Candidate tag differs from version or source")
    require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip() == revision,
            "Candidate checkout differs from the run revision")
    require(subprocess.check_output(["git", "rev-parse", "refs/tags/" + tag + "^{commit}"],
                                   cwd=ROOT, text=True).strip() == revision, "Candidate tag differs from the checkout")
    subprocess.run(["git", "merge-base", "--is-ancestor", revision, "origin/main"], cwd=ROOT, check=True)


def image_tags(revision, images):
    require(set(images) == COMPONENTS and all(isinstance(value, str) and DIGEST.fullmatch(value)
            for value in images.values()), "The complete, exact image tuple is required")
    tags = {}
    for role, image in sorted(images.items()):
        tag = f"mastermind-{role}:ci-{revision[:12]}"
        actual = subprocess.check_output(["docker", "image", "inspect", "--format",
            '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}',
            tag], text=True, timeout=120).split()
        require(actual == [image, "linux/amd64", revision], "Image tag does not identify the tested Linux image: " + role)
        tags[role] = tag
    return tags


def export(output, revision, tag, ci_path, native_path, supply_path):
    ci = read_json(ci_path)
    images = ci.get("images", {})
    from component_inputs import read_lock
    require(ci.get("profile") == "release-candidate" and not ci.get("image_reuse") and
            ci.get("component_inputs") == read_lock()["components"], "Candidate CI must build with the pinned component releases")
    steps = validate_ci(ci, ci_path, ci_path.parent, revision, images)
    require({"image-" + role for role in COMPONENTS} <= steps, "All three images must be built by this run")
    validate_native(read_json(native_path), revision, images)
    validate_supply_chain(read_json(supply_path), supply_path, supply_path.parent, images)
    tags = image_tags(revision, images)
    output.mkdir()
    archive = output / ARCHIVE
    subprocess.run(["docker", "save", "--output", str(archive), *tags.values()], check=True, timeout=900)
    record = {"schema": SCHEMA, "revision": revision, "tag": tag, "image_ids": images,
              "archive_sha256": digest(archive), "ci_sha256": digest(ci_path),
              "native_sha256": digest(native_path), "supply_chain_sha256": digest(supply_path)}
    with tarfile.open(archive) as bundle:
        require(set(images.values()) <= archive_image_ids(bundle), "Exported OCI archive does not contain the tested tuple")
    write(output / "build.json", record)


def write(path, record):
    with path.open("x", encoding="utf-8", newline="\n") as output:
        json.dump(record, output, indent=2)
        output.write("\n")


def publish(folder, output, revision, tag, repository):
    require(REPOSITORY.fullmatch(repository), "Exact GitHub repository required")
    build = read_json(folder / "build.json")
    require(build.get("schema") == SCHEMA and build.get("revision") == revision and build.get("tag") == tag,
            "Image transfer belongs to another candidate")
    archive = folder / ARCHIVE
    require(digest(archive) == build.get("archive_sha256"), "Transferred archive digest differs")
    with tarfile.open(archive) as bundle:
        require(set(build["image_ids"].values()) <= archive_image_ids(bundle), "Transferred archive lacks the tested image tuple")
    subprocess.run(["docker", "load", "--input", str(archive)], check=True, timeout=900)
    tags = image_tags(revision, build["image_ids"])
    token = os.environ.pop("GHCR_TOKEN", "")
    actor = os.environ.get("GITHUB_ACTOR", "")
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    evidence = os.environ["CI_EVIDENCE_ARTIFACT_ID"]
    require(token and actor and all(value.isdigit() and int(value) > 0 for value in (run, attempt, evidence)),
            "GitHub-hosted registry credentials, run and verification artifact identity required")
    references = {}
    with tempfile.TemporaryDirectory(prefix="mastermind-publish-registry-") as config:
        docker = ["docker", "--config", config]
        subprocess.run([*docker, "login", "ghcr.io", "--username", actor, "--password-stdin"],
                       input=token.encode(), capture_output=True, check=True, timeout=120)
        del token
        version = f"sha-{revision}-{run}-{attempt}"
        for role, local in tags.items():
            package = f"ghcr.io/{repository.lower()}/{role}"
            tag_reference = f"{package}:{version}"
            subprocess.run([*docker, "tag", local, tag_reference], check=True, timeout=120)
            pushed = subprocess.check_output([*docker, "push", tag_reference], text=True, timeout=900)
            manifest = re.findall(r"(?m)^" + re.escape(version) + r": digest: (sha256:[a-f0-9]{64}) size: [0-9]+\s*$", pushed)
            require(len(manifest) == 1, "Registry did not return a unique manifest digest: " + role)
            reference = package + "@" + manifest[0]
            require(build["image_ids"][role] in registry_image_identities(docker, reference),
                    "Registry manifest differs from the tested Linux image: " + role)
            references[role] = reference
            print("Verified pushed image " + reference, flush=True)
    write(output, {**build, "status": "PASS", "repository": repository, "workflow": WORKFLOW, "run_id": int(run),
                   "run_attempt": int(attempt), "evidence_artifact_id": int(evidence), "components": references})


def find_run(runs, revision, tag):
    for run in runs:
        if (run.get("event"), run.get("conclusion"), run.get("path"), run.get("head_sha"), run.get("head_branch")) != (
                "push", "success", WORKFLOW, revision, tag):
            continue
        if all(type(run.get(name)) is int and run[name] > 0 for name in ("id", "run_attempt")):
            return run["id"], run["run_attempt"]
    raise ValueError("A successful candidate-tag image workflow for the release commit is required")


def resolve(revision, repository, tag):
    from component_inputs import gh
    version = versions(ROOT)
    require(REPOSITORY.fullmatch(repository) and tag == "mastermind-v" + version, "Exact stable release tag required")
    expected = candidate_tag(version, revision)
    endpoint = f"repos/{repository}/actions/workflows/candidate.yml/runs?event=push&status=success&head_sha={revision}"
    runs = json.loads(gh("api", "--hostname", "github.com", endpoint))["workflow_runs"]
    run, attempt = find_run(runs, revision, expected)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"run={run}\nattempt={attempt}\n")


def verify_receipt(registry, qualification, revision, repository, version, run, attempt):
    require(registry.get("schema") == SCHEMA and registry.get("status") == "PASS" and registry.get("workflow") == WORKFLOW and
            registry.get("repository") == repository and registry.get("revision") == revision and
            registry.get("tag") == candidate_tag(version, revision) and registry.get("run_id") == run and
            registry.get("run_attempt") == attempt, "Hosted registry receipt differs from the selected workflow run")
    require(registry.get("components") == qualification.get("components") and
            registry.get("image_ids") == qualification.get("image_ids"),
            "Promotion must use the exact images published by the hosted candidate workflow")
    for name, receipt_key in (("ci", "ci_sha256"), ("native_runtime", "native_sha256"),
                              ("supply_chain", "supply_chain_sha256")):
        expected = registry.get(receipt_key, "")
        require(isinstance(expected, str) and DIGEST.fullmatch("sha256:" + expected) and
                qualification[name]["sha256"] == expected, "Qualification differs from hosted " + name + " evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check-tag", "export", "publish", "resolve"))
    parser.add_argument("--revision", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--output", type=Path)
    for name in ("ci", "native", "supply-chain", "folder"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--repository")
    args = parser.parse_args()
    try:
        if args.command == "resolve":
            resolve(args.revision, args.repository, args.tag)
            return
        checkout(args.revision, args.tag)
        if args.command == "export":
            export(args.output, args.revision, args.tag, args.ci, args.native, args.supply_chain)
        if args.command == "publish":
            publish(args.folder, args.output, args.revision, args.tag, args.repository)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(1, f"Release image handoff failed: {error}\n")


if __name__ == "__main__":
    main()

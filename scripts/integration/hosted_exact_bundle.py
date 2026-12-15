"""Stage the real hosted image digests for an unpublished signed-host test."""
import json
import os
import sys
from pathlib import Path

from hosted_signed_bootstrap import HOST, digest, run


def stage_exact(root, registry, expected, revision, version, installer, helpers, wyvern, fixture, stage, output):
    sys.path.insert(0, str(root / "scripts"))
    from known_problems_gate import read_json, require
    from release_candidate import validate_ci, validate_native, validate_supply_chain
    from release_images import verify_receipt

    repository = "psewdon1m-exocortex/mastermind"
    receipt = read_json(registry)
    evidence = Path(".local/hosted-image-evidence")
    ci = evidence / "ci" / revision / "result.json"
    native = evidence / "native-runtime-hosted/result.json"
    (supply,) = (evidence / "supply-chain").glob("*/result.json")
    images = receipt.get("image_ids", {})
    references = receipt.get("components", {})
    validate_ci(read_json(ci), ci, evidence, revision, images)
    validate_native(read_json(native), revision, images)
    validate_supply_chain(read_json(supply), supply, evidence, images)
    material = {"components": references, "image_ids": images, "ci": {"sha256": digest(ci)},
                "native_runtime": {"sha256": digest(native)}, "supply_chain": {"sha256": digest(supply)}}
    verify_receipt(receipt, material, revision, repository, version, int(os.environ["HOSTED_BUILD_RUN"]),
                   int(os.environ["HOSTED_BUILD_ATTEMPT"]))
    for role, reference in references.items():
        package = f"ghcr.io/{repository}/{role}@sha256:"
        require(reference.startswith(package), "Expected the release package in the matching role namespace")
    components = stage / "production-refs.json"
    components.write_text(json.dumps(references) + "\n", encoding="utf-8")
    bundle = fixture / ("release-" + version)
    run(sys.executable, "scripts/build_release.py", "build", "--output", str(bundle), "--components", str(components),
        "--public-key", str(fixture / "mastermind.pem"), "--servitor-installer", str(installer),
        "--host-helper-bundles", str(helpers), "--wyvern-bundle", str(wyvern),
        "--repository", repository, "--source-sha", revision, timeout=420)
    manifest = bundle / "mastermind-release.json"
    require(digest(manifest) == expected, "Hosted test did not reproduce the exact unsigned release manifest")
    run(sys.executable, "scripts/build_release.py", "sign", str(manifest),
        "--key-file", str(fixture / "mastermind-signing.key"), timeout=60)
    run(sys.executable, "scripts/integration/prepare_release_transport.py", "--mastermind-only")
    run("docker", "cp", str(fixture / "release-assets") + "/.", HOST + ":/opt/qualification/release-assets/", timeout=180)
    proof = {"status": "PASS", "revision": revision, "manifest_sha256": expected, "components": references,
             "scope": "exact published image tuple and Compose bytes with a disposable fixture signing identity",
             "registry_receipt_sha256": digest(registry)}
    (output / "exact-registry.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")

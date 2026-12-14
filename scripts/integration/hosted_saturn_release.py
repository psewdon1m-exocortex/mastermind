"""Stage signed Saturn deployment inputs for the disposable Mastermind fixture."""
import base64
import hashlib
import json
import re
import sys
import zipfile

from hosted_signed_bootstrap import digest, download, run

REPOSITORY = "psewdon1m-exocortex/saturn"
FIXTURE_TOOLS = {
    "scripts/prepare-dev.mjs": "prepare-dev.mjs",
    "infra/dev/sftp-entrypoint.sh": "sftp-entrypoint.sh",
}
DEPLOYMENT_FILES = {
    "compose.production.yaml": "compose.production.yaml",
    "infra/production/.env.production.example": ".env.production.example",
}


def image_ref(value):
    if not re.fullmatch(r"ghcr\.io/psewdon1m-exocortex/saturn/[a-z0-9./_-]+@sha256:[a-f0-9]{64}", value):
        raise ValueError("Saturn fixture requires an immutable released image")
    return value


def unpack_definitions(bundle, destination):
    definitions = {}
    with zipfile.ZipFile(bundle) as archive:
        entries = archive.namelist()
        for source, name in DEPLOYMENT_FILES.items():
            if entries.count(source) != 1 or archive.getinfo(source).file_size > 64 * 1024:
                raise ValueError("Invalid Saturn release definition " + source)
            target = destination / name
            target.write_bytes(archive.read(source))
            definitions[name] = digest(target)
    return definitions


def fetch_tools(revision, destination):
    proof = {}
    for source, name in FIXTURE_TOOLS.items():
        result = json.loads(run("gh", "api", f"repos/{REPOSITORY}/contents/{source}?ref={revision}"))
        content = base64.b64decode(result["content"].replace("\n", ""), validate=True)
        if (result["path"] != source or result["type"] != "file" or result["encoding"] != "base64"
                or len(content) != result["size"] or len(content) > 64 * 1024):
            raise ValueError("Invalid Saturn fixture input " + source)
        # Git's blob digest covers the length header and unmodified file bytes.
        blob = hashlib.sha1(b"blob " + str(len(content)).encode("ascii") + b"\0" + content).hexdigest()
        if blob != result["sha"]:
            raise ValueError("Saturn fixture Git blob differs for " + source)
        (destination / name).write_bytes(content)
        proof[name] = {"blob": blob, "sha256": hashlib.sha256(content).hexdigest()}
    return proof


def stage_saturn(root, destination):
    sys.path.insert(0, str(root / "packaging"))
    from release_verify import verify

    lock = json.loads((root / ".release/host-services.json").read_bytes())["services"]["saturn"]
    tag, version, revision = (lock[field] for field in ("tag", "version", "revision"))
    if tag != "saturn-v" + version or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Invalid Saturn host-services pin")
    manifest, public_key = "saturn-release.json", "saturn.pem"
    signature, bundle_name = manifest + ".sig.json", f"saturn-{version}.zip"
    download(REPOSITORY, tag, destination, manifest, signature, public_key, bundle_name)
    if digest(destination / manifest) != lock["manifest_sha256"]:
        raise ValueError("Saturn manifest differs from host-services.json")
    release = verify(destination / manifest, destination / signature, destination / public_key, validate=False)
    if release["version"] != version or release["service"] != "saturn":
        raise ValueError("Unexpected Saturn release version or service")
    bundle = release["compose_bundle"]
    if (bundle["url"] != f"https://github.com/{REPOSITORY}/releases/download/{tag}/{bundle_name}"
            or digest(destination / bundle_name) != bundle["sha256"]):
        raise ValueError("Saturn deployment archive differs from the exact signed release")
    definitions = unpack_definitions(destination / bundle_name, destination)
    scripts = fetch_tools(revision, destination)
    return {
        "version": version,
        "revision": revision,
        "api_image": image_ref(release["image"]["reference"] + "@" + release["image"]["digest"]),
        "web_image": image_ref(release["web_image"]),
        "definitions": definitions,
        "fixture_scripts": scripts,
    }

"""Reuse the same tested OCI bytes when only qualification scripts/docs changed."""
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

BUILD_INPUTS = ["Dockerfile", "Dockerfile.runtime", "Dockerfile.worker", ".dockerignore", ".gitattributes", "component-lock.json",
                "requirements.lock", "requirements.worker.lock", "embedding-model.lock.json", "worker-browser.lock.json",
                "curator-model.lock.json", "scripts/install_worker_browser.py", "src", "runtime", "bridge", "bin",
                "packages/weaver", ".release/components.json"]


DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
CONFIG_TYPES = ("application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json")


def metadata(archive, name, descriptor=None):
    try:
        member = archive.getmember(name)
    except KeyError:
        raise ValueError("Missing OCI metadata: " + name) from None
    if not member.isfile() or not 0 < member.size <= 2 * 1024**2:
        raise ValueError("Invalid OCI metadata: " + name)
    with archive.extractfile(member) as stream:
        body = stream.read()
    if descriptor and (type(descriptor.get("size")) is not int or len(body) != descriptor["size"] or
                       "sha256:" + hashlib.sha256(body).hexdigest() != descriptor["digest"]):
        raise ValueError("OCI metadata size or digest mismatch: " + name)
    value = json.loads(body)
    if not isinstance(value, dict):
        raise TypeError("Invalid OCI metadata: " + name)
    return value


def blob(archive, descriptor):
    identity = descriptor.get("digest", "")
    if not isinstance(identity, str) or not DIGEST.fullmatch(identity):
        raise ValueError("Invalid OCI descriptor digest")
    return metadata(archive, "blobs/sha256/" + identity[7:], descriptor)


def index_entries(index):
    entries = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise ValueError("Invalid OCI image index")
    return entries


def archive_image_ids(archive):
    """Resolve Linux amd64 image-config digests reachable from the OCI layout."""
    pending = list(index_entries(metadata(archive, "index.json")))
    seen, identities = set(), set()
    while pending:
        descriptor = pending.pop()
        platform = descriptor.get("platform")
        if platform is not None:
            if not isinstance(platform, dict):
                raise ValueError("Invalid OCI platform descriptor")
            if (platform.get("os"), platform.get("architecture")) != ("linux", "amd64"):
                continue
        kind = descriptor.get("mediaType")
        if kind not in INDEX_TYPES + MANIFEST_TYPES:
            continue
        document = blob(archive, descriptor)
        if descriptor["digest"] in seen:
            continue
        seen.add(descriptor["digest"])
        if kind in INDEX_TYPES:
            pending.extend(index_entries(document))
            continue
        config = document.get("config")
        if not isinstance(config, dict):
            raise TypeError("Invalid OCI image config descriptor")
        if config.get("mediaType") in CONFIG_TYPES:
            payload = blob(archive, config)
            if (payload.get("os"), payload.get("architecture")) == ("linux", "amd64"):
                identities.add(config["digest"])
    return identities


def reuse(root, path, revision, *, component_inputs=None):
    record = json.loads(Path(path).read_text("utf-8"))
    original = record["source_revision"]
    if not re.fullmatch(r"[a-f0-9]{40}", original):
        raise ValueError("Original image build revision is required")
    if subprocess.check_output(["git", "diff", "--name-only", original, revision, "--", *BUILD_INPUTS], cwd=root):
        raise ValueError("Image build inputs changed; these images cannot qualify the new source")
    previous_path = Path(record["build_report"])
    body = previous_path.read_bytes()
    if hashlib.sha256(body).hexdigest() != record["build_report_sha256"]:
        raise ValueError("Original build evidence changed")
    previous = json.loads(body)
    if previous.get("revision") != original or set(previous.get("images", {})) != {"core", "runtime", "worker"}:
        raise ValueError("Original build record does not identify a complete candidate")
    if previous.get("component_inputs") != component_inputs:
        raise ValueError("Original build used different published component inputs")
    for component in previous["images"]:
        step = [step for step in previous["steps"] if step["name"] == "image-" + component]
        if len(step) != 1 or step[0]["exit_code"] != 0:
            raise ValueError("Original component did not build successfully")
    images = previous["images"]
    with tarfile.open(record["oci_archive"]) as archive:
        if not set(images.values()) <= archive_image_ids(archive):
            raise ValueError("OCI archive does not contain every original Linux amd64 image")
    for identity in images.values():
        actual = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", identity],
                                         text=True).strip()
        if actual != identity + " linux/amd64":
            raise ValueError("Loaded image identity differs from the qualified OCI config")
    return images, {"source_revision": original, "build_report_sha256": record["build_report_sha256"],
                    "original_oci_images": images, "checked_build_inputs": BUILD_INPUTS}

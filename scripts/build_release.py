"""Build a deterministic signed release from already-built immutable images.

Signing is a separate operation. CI must run verification without a private key,
then expose signing only to the exact mastermind-vX.Y.Z protected release job.
"""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sign(path, key_file):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 3072:
        raise ValueError("Release signing requires an RSA key of at least 3072 bits")
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    envelope = {"schema": "exocortex.release-signature.v1", "algorithm": "RSA-PSS-SHA256", "key_id": digest(public),
                "signature": base64.b64encode(key.sign(path.read_bytes(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                        salt_length=32), hashes.SHA256())).decode()}
    path.with_name(path.name+".sig.json").write_text(json.dumps(envelope, indent=2)+"\n", newline="\n")


def bootstrap(base, public, version):
    verifier = base64.b64encode((ROOT/"packaging/release_verify.py").read_bytes()).decode()
    return "#!/bin/sh\nset -eu\numask 077\n" \
        "command -v python3 >/dev/null && command -v openssl >/dev/null || { echo 'Python 3 and OpenSSL are required' >&2; exit 1; }\n" \
        "exec python3 - '"+base+"' '"+base64.b64encode(public).decode()+"' '"+version+"' <<'PYBOOTSTRAP'\n" \
        "import base64, sys\nsys.argv = ['release_verify', 'prepare', *sys.argv[1:]]\n" \
        "exec(compile(base64.b64decode('"+verifier+"'), '<embedded-release-verifier>', 'exec'))\nPYBOOTSTRAP\n"


def pin(name):
    return (ROOT / ".release" / name).read_text("ascii").strip()


SERVITOR_INSTALLER_FILES = {
    "install.sh", "updater-linux-amd64", "systemd/updater.service", "release-trust/updater.pem",
    "release-trust/neptune.pem", "release-trust/gryphon.pem", "release-trust/wyvern.pem",
}


def unpack_servitor_installer(source, destination):
    if digest(source.read_bytes()) != pin("servitor.sha256"):
        raise ValueError("Servitor installer differs from its exact release pin")
    seen = set()
    with tarfile.open(source, mode="r:gz") as archive:
        for entry in archive:
            relative = entry.name.removeprefix("updater/")
            if entry.isdir() and entry.name.rstrip("/") in {"updater", "updater/systemd", "updater/release-trust"}:
                continue
            if not entry.isfile() or relative not in SERVITOR_INSTALLER_FILES or not entry.name.startswith("updater/") \
                    or relative in seen:
                raise ValueError("Unexpected Servitor installer content")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.extractfile(entry).read())
            seen.add(relative)
    if seen != SERVITOR_INSTALLER_FILES:
        raise ValueError("Incomplete Servitor installer archive")
    (destination / "updater-linux-amd64").chmod(0o755)


def build(args):
    if args.servitor_installer is None:
        return assemble(args, args.updater_bundle, canonical=False)
    with tempfile.TemporaryDirectory(prefix="mastermind-servitor-") as temporary:
        installer = Path(temporary)
        unpack_servitor_installer(args.servitor_installer, installer)
        return assemble(args, installer, canonical=True)


def assemble(args, updater_bundle, *, canonical):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    public = args.public_key.read_bytes()
    key = serialization.load_pem_public_key(public)
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
        raise ValueError("Bootstrap requires a pinned RSA public key of at least 3072 bits")
    if not re.fullmatch(r"[a-f0-9]{40}", args.source_sha) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
        raise ValueError("An exact source revision and GitHub repository are required")
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT, text=True)
    if actual != args.source_sha or dirty:
        raise ValueError("Release assembly requires the exact clean source commit")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    components = json.loads(args.components.read_text())
    if set(components) != {"core", "runtime", "worker"} or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]+@sha256:[a-f0-9]{64}", v) for v in components.values()):
        raise ValueError("Supply the three already-built immutable image references")
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    base = f"https://github.com/{args.repository}/releases/download/mastermind-v{version}"
    files = {}
    for name in ("compose.production.yaml", "pyproject.toml", "requirements.lock", "requirements.worker.lock", "embedding-model.lock.json", "worker-browser.lock.json"):
        files[name] = (ROOT/name).read_bytes()
    for directory in ("packaging", ".docs", "integrations/patches"):
        for path in (ROOT/directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix not in (".pyc",):
                files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    if (ROOT/"README.md").exists():
        files["README.md"] = (ROOT/"README.md").read_bytes()
    for path in updater_bundle.rglob("*"):
        if path.is_symlink():
            raise ValueError("Updater bundle must contain ordinary files")
        if path.is_file():
            name = "vendor/updater/"+path.relative_to(updater_bundle).as_posix()
            body = path.read_bytes()
            if name.endswith((".sh", ".service")) and b"\r" in body:
                raise ValueError("Qualified Linux installer inputs must already use LF: "+name)
            files[name] = body
    required_vendor = {"vendor/updater/" + name for name in SERVITOR_INSTALLER_FILES}
    if not required_vendor.issubset(files):
        raise ValueError("The qualified signed Updater installer/trust bundle is incomplete")
    capabilities = json.loads(subprocess.check_output([str(updater_bundle/"updater-linux-amd64"), "wyvern", "capabilities"]))
    if capabilities != {"schema": "exocortex.wyvern.updater.v1", "api_version": 1}:
        raise ValueError("Qualified Updater must implement Wyvern v1")
    host_capabilities = json.loads(subprocess.check_output([str(updater_bundle/"updater-linux-amd64"), "host", "capabilities"]))
    if host_capabilities.get("schema") != "exocortex.updater.host-dependencies.v1" or host_capabilities.get("api_version") != 1:
        raise ValueError("Qualified Updater must implement host dependencies v1")
    updater_version = subprocess.check_output([str(updater_bundle/"updater-linux-amd64"), "version"], text=True).strip()
    pinned_updater_version = pin("servitor.version" if canonical else "updater.version")
    if not re.fullmatch(r"\d+\.\d+\.\d+", updater_version) or updater_version != pinned_updater_version:
        raise ValueError("Qualified Updater must match the pinned stable release version")
    if canonical:
        if host_capabilities.get("signed_servitor_backup_payload") is not True:
            raise ValueError("This Servitor installer cannot verify the signed backup payload")
        backup_directory = args.host_helper_bundles / "servitor-backup"
        backup_manifest = "servitor-release-linux-amd64.json"
        worker_asset = "servitor-" + updater_version + "-linux-amd64.tar.gz"
        for name in (backup_manifest, backup_manifest + ".sig.json", worker_asset):
            files["vendor/servitor-backup/" + name] = (backup_directory / name).read_bytes()
        if digest(files["vendor/servitor-backup/" + worker_asset]) != pin("servitor-backup.sha256"):
            raise ValueError("Servitor Backup payload differs from its exact release pin")
        backup = json.loads(subprocess.check_output([
            str(updater_bundle / "updater-linux-amd64"), "verify-release", str(backup_directory), "--platform", "linux-amd64",
        ], env={**os.environ, "EXOCORTEX_RELEASE_TRUST_DIR": str(updater_bundle / "release-trust")}))
        if backup.get("version") != updater_version or backup.get("sha256") != pin("servitor-backup.sha256"):
            raise ValueError("Signed Servitor Backup identity differs from the installer version")
        if digest((args.wyvern_bundle / "wyvern-release.json").read_bytes()) != pin("wyvern.sha256"):
            raise ValueError("Wyvern manifest differs from its exact release pin")
    import sys
    sys.path.insert(0, str(ROOT/"packaging"))
    from release_verify import verify
    wyvern = verify(args.wyvern_bundle/"wyvern-release.json", args.wyvern_bundle/"wyvern-release.json.sig.json", updater_bundle/"release-trust/wyvern.pem", validate=False)
    if wyvern.get("schema") != "exocortex.wyvern.release.v1" or wyvern.get("product") != "wyvern" or wyvern.get("api_version") != 1 \
            or wyvern.get("config_schema") != "exocortex.wyvern.config.v1" \
            or not re.fullmatch(r"ghcr\.io/[a-z0-9_.-]+/[a-z0-9_.-]+@sha256:[a-f0-9]{64}", wyvern.get("image", "")) \
            or not {"text", "structured_output", "token_count", "image", "pdf", "audio", "video", "youtube"} <= set(wyvern.get("capabilities", [])):
        raise ValueError("A signed Wyvern v1 release is required")
    for name in ("wyvern-release.json", "wyvern-release.json.sig.json"):
        files["vendor/wyvern/"+name] = (args.wyvern_bundle/name).read_bytes()
    if canonical and (wyvern.get("version") != pin("wyvern.version") or wyvern.get("source_sha") != pin("wyvern.source-sha")):
        raise ValueError("Wyvern manifest version or source differs from its release pin")
    for helper in (("gryphon",) if canonical else ("neptune", "gryphon")):
        helper_dir = args.host_helper_bundles / helper
        manifest_name = helper + "-linux-release-linux-x64.json"
        signed = verify(helper_dir/manifest_name, helper_dir/(manifest_name + ".sig.json"),
                        updater_bundle/"release-trust"/(helper + ".pem"), validate=False)
        helper_version = (ROOT/".release"/(helper + ".version")).read_text().strip()
        pinned_sha = (ROOT/".release"/(helper + ".sha256")).read_text().strip()
        if signed.get("schema") != "exocortex." + helper + ".release.v1" or signed.get("product") != helper + "-linux" \
                or signed.get("version") != helper_version or signed.get("runtime") != "linux-x64" or signed.get("sha256") != pinned_sha:
            raise ValueError("Pinned " + helper + " release identity mismatch")
        artifact = signed.get("artifact", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.tar\.gz", artifact):
            raise ValueError("Unsafe " + helper + " artifact name")
        body = (helper_dir/artifact).read_bytes()
        if hashlib.sha256(body).hexdigest() != pinned_sha:
            raise ValueError("Pinned " + helper + " artifact digest mismatch")
        if helper == "gryphon":
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as source:
                package = json.load(source.extractfile("./package.json"))
            if package.get("hostDependencyProtocol") != 1:
                raise ValueError("Pinned Gryphon release cannot start without Kernel")
        for name in (manifest_name, manifest_name + ".sig.json", artifact):
            files["vendor/" + helper + "/" + name] = (helper_dir/name).read_bytes()
    if canonical:
        files[".release/host-services.json"] = (ROOT / ".release/host-services.json").read_bytes()
    bundle = output/"mastermind-compose.tar.gz"
    with bundle.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w|") as archive:
        for name, body in sorted(files.items()):
            if any(part in (".local", ".env", "secrets", "private") for part in name.split("/")):
                raise ValueError("Private path entered the release bundle")
            info = tarfile.TarInfo(name)
            info.size, info.uid, info.gid, info.mtime = len(body), 0, 0, 0
            info.mode = 0o755 if name.endswith((".sh", "updater-linux-amd64")) else 0o644
            archive.addfile(info, io.BytesIO(body))
    image, image_digest = components["core"].rsplit("@", 1)
    model = json.loads((ROOT/"embedding-model.lock.json").read_text())
    embedded = {}
    bridge_version = json.loads((ROOT / "bridge/manifest.json").read_text("utf-8"))["version"]
    if canonical:
        from component_inputs import read_lock
        embedded = read_lock()["components"]
        bridge_version = embedded["bridge"]["version"]
    dependencies = {name: pin(name + ".version") for name in ("kernel", "volt", "saturn", "gryphon")}
    dependencies.update(chronos="0.2.7", updater=updater_version, wyvern=wyvern["version"])
    if canonical:
        host_services = json.loads(files[".release/host-services.json"])
        dependencies.update({name: entry["version"] for name, entry in host_services["services"].items()})
        dependencies.update(servitor=updater_version, servitor_backup=updater_version)
    else:
        dependencies["neptune"] = pin("neptune.version")
    obsidian = json.loads((ROOT / "component-lock.json").read_text("utf-8"))["obsidian"]
    obsidian_version = obsidian["version"].removeprefix("v")
    obsidian_appimage = next(asset for asset in obsidian["assets"] if asset["name"] == f"Obsidian-{obsidian_version}.AppImage")
    obsidian_sha256 = obsidian_appimage["digest"].removeprefix("sha256:")
    if not re.fullmatch(r"[a-f0-9]{64}", obsidian_sha256):
        raise ValueError("Invalid pinned Obsidian AppImage digest")
    manifest = {"schema_version": 1, "service": "mastermind", "version": version,
        "image": {"reference": image, "digest": image_digest},
        "compose_bundle": {"url": base+"/"+bundle.name, "sha256": digest(bundle.read_bytes())},
        "database_schema": 2, "minimum_updater_version": updater_version,
        "mastermind": {"profile": "mastermind.components.v1", "source_sha": args.source_sha, "platform": "linux/amd64",
            "components": components, "bridge_version": bridge_version, "obsidian_version": obsidian_version,
            "obsidian_appimage_sha256": obsidian_sha256,
            "model_sha256": model["files"]["model.onnx"]["sha256"], "minimum_source_schema": 1, "maximum_source_schema": 2, "saved_copy_protocol": 2,
            "curator_model_sha256": json.loads((ROOT/"curator-model.lock.json").read_text())["model"]["sha256"],
            "dependencies": dependencies,
            "health_profile": "mastermind.functional.v1"},
        "files": {name: digest(body) for name, body in sorted(files.items())},
        "qualification": {"published": False, "producer_patch_lock": ".docs/compatibility.json"}}
    if canonical:
        manifest["qualification"] = {"published": False, "producer_release_lock": ".release/host-services.json"}
        manifest["mastermind"]["host_services"] = host_services["services"]
        manifest["mastermind"]["embedded"] = embedded
        manifest["mastermind"]["weaver_version"] = embedded["weaver"]["version"]
    path = output/"mastermind-release.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+"\n", newline="\n")
    (output/"bootstrap.sh").write_text(bootstrap(base, public, version), newline="\n")
    (output/"mastermind.pem").write_bytes(public)
    (output/"SHA256SUMS").write_text("".join(digest(p.read_bytes())+"  "+p.name+"\n" for p in sorted(output.iterdir())
        if p.is_file() and p.name != "SHA256SUMS" and not p.name.endswith(".sig.json")), newline="\n")
    print("Built unsigned Mastermind "+version+" at "+str(output)+"; run gates before signing")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build")
    for name in ("output", "components", "public-key", "wyvern-bundle"):
        command.add_argument("--"+name, type=Path, required=True)
    host = command.add_mutually_exclusive_group(required=True)
    host.add_argument("--servitor-installer", type=Path)
    host.add_argument("--updater-bundle", type=Path, help="Legacy enrollment fixture only")
    command.add_argument("--host-helper-bundles", type=Path, required=True)
    command.add_argument("--repository", required=True)
    command.add_argument("--source-sha", required=True)
    command = commands.add_parser("sign")
    command.add_argument("manifest", type=Path)
    command.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "build":
        build(args)
    else:
        sign(args.manifest, args.key_file)


if __name__ == "__main__":
    main()

"""Resolve stable module releases once, then verify and stage their pinned artifacts."""
import argparse
import io
import json
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

import bridge_release
import weaver_release
from component_release import file_bytes, json_bytes, sha
from known_problems_gate import read_json, require

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "psewdon1m-exocortex/mastermind"
LOCK = ROOT / ".release/components.json"
MODULES = {"bridge": bridge_release, "weaver": weaver_release}
SCHEMA = "mastermind.component-inputs.v1"


def gh(*args):
    return subprocess.check_output(["gh", *args], timeout=120, text=True)


def numeric(module, tag):
    found = re.fullmatch(module + "-v(" + weaver_release.VERSION + ")", tag)
    return tuple(map(int, found[1].split("."))) if found else ()


def latest(module):
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{REPOSITORY}/releases?per_page=100"))
    tags = [entry["tag_name"] for page in pages for entry in page if not entry["draft"]
            and not entry["prerelease"] and numeric(module, entry["tag_name"])]
    require(tags, f"No stable {module} release is published")
    return max(tags, key=lambda tag: numeric(module, tag))


def names(module, version):
    if module == "bridge":
        return ("main.js", "manifest.json", "styles.css", bridge_release.archive_name(version),
                bridge_release.METADATA, "SHA256SUMS")
    return (weaver_release.wheel_name(version), weaver_release.METADATA)


def read_lock(path=LOCK):
    lock = read_json(path)
    require(lock.get("schema") == SCHEMA and set(lock.get("components", {})) == set(MODULES),
            "Mastermind requires exact Bridge and Weaver release pins")
    for module, pin in lock["components"].items():
        require(set(pin) == {"tag", "version", "revision", "assets"}, "Invalid component pin")
        MODULES[module].identity(pin["version"], pin["revision"], pin["tag"])
        require(set(pin["assets"]) == set(names(module, pin["version"])) and
                all(re.fullmatch(r"[a-f0-9]{64}", checksum) for checksum in pin["assets"].values()),
                "Invalid pinned component asset inventory")
    return lock


def download(module, tag, directory, expected=None):
    require(numeric(module, tag), "Unexpected component release tag")
    release = json.loads(gh("api", f"repos/{REPOSITORY}/releases/tags/{tag}"))
    require(release.get("tag_name") == tag and release.get("draft") is False and release.get("prerelease") is False,
            "The selected component release is not stable")
    version = tag.removeprefix(module + "-v")
    expected_names = names(module, version)
    available = {asset["name"]: asset for asset in release["assets"]}
    require(set(available) == set(expected_names), "Component release inventory is incomplete")
    directory.mkdir(parents=True)
    gh("release", "download", tag, "--repo", REPOSITORY, "--dir", str(directory),
       *(argument for name in expected_names for argument in ("--pattern", name)))
    metadata = read_json(directory / MODULES[module].METADATA)
    revision = metadata["revision"]
    MODULES[module].identity(version, revision, tag)
    hashes = {}
    for name in expected_names:
        asset = directory / name
        hashes[name] = sha(file_bytes(asset))
        require(available[name].get("digest") == "sha256:" + hashes[name], "GitHub asset digest differs")
        gh("attestation", "verify", str(asset), "--repo", REPOSITORY,
           "--signer-workflow", f"{REPOSITORY}/.github/workflows/{module}.yml",
           "--source-ref", "refs/tags/" + tag, "--source-digest", revision, "--deny-self-hosted-runners")
    pin = {"tag": tag, "version": version, "revision": revision, "assets": hashes}
    require(expected is None or pin == expected, "Published component bytes differ from the lock")
    MODULES[module].verify(directory, revision, tag)
    return pin


def component_files(module, downloaded, pin):
    for name, checksum in pin["assets"].items():
        require(sha(file_bytes(downloaded / name)) == checksum, "Staged component archive changed")
    MODULES[module].verify(downloaded, pin["revision"], pin["tag"])
    if module == "bridge":
        files = {name: file_bytes(downloaded / name) for name in bridge_release.PLUGIN_FILES}
        integrity = json_bytes({name: sha(data) for name, data in files.items()})
        return {**{"bundle/" + name: data for name, data in files.items()}, "bundle/integrity.json": integrity}
    wheel = downloaded / weaver_release.wheel_name(pin["version"])
    with zipfile.ZipFile(io.BytesIO(file_bytes(wheel))) as archive:
        return {name: archive.read(name) for name in archive.namelist() if name.startswith("mastermind_weaver/")}


def prepare(output, lock_path, *, refresh):
    require(not output.exists(), "Use a fresh directory for component inputs")
    output.parent.mkdir(parents=True, exist_ok=True)
    previous = None if refresh else read_lock(lock_path)
    with tempfile.TemporaryDirectory(prefix="components-", dir=output.parent) as temporary:
        stage = Path(temporary) / "staged"
        lock = {"schema": SCHEMA, "components": {}}
        for module in MODULES:
            pin = previous["components"][module] if previous else None
            tag = pin["tag"] if pin else latest(module)
            downloaded = stage / "releases" / module
            verified = download(module, tag, downloaded, pin)
            lock["components"][module] = verified
            for name, data in component_files(module, downloaded, verified).items():
                target = stage / module / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        (stage / "components.json").write_bytes(json_bytes(lock))
        stage.rename(output)
    if refresh:
        temporary_lock = lock_path.with_suffix(".tmp")
        temporary_lock.write_bytes(json_bytes(lock))
        temporary_lock.replace(lock_path)
    return lock


def check(output, lock_path=LOCK):
    lock = read_lock(lock_path)
    require(read_lock(output / "components.json") == lock, "Staged components differ from the lock")
    for module, pin in lock["components"].items():
        root = output / module
        expected = component_files(module, output / "releases" / module, pin)
        require(not root.is_symlink(), "Linked component directory")
        members = list(root.rglob("*"))
        require(not any(path.is_symlink() for path in members), "Linked component file")
        actual = {path.relative_to(root).as_posix() for path in members if path.is_file()}
        require(actual == set(expected) and all(file_bytes(root / name) == data for name, data in expected.items()),
                "Staged Docker build input differs from the attested component bytes")
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("refresh", "prepare", "check"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=LOCK)
    args = parser.parse_args()
    if args.command == "check":
        lock = check(args.output, args.lock)
    else:
        lock = prepare(args.output, args.lock, refresh=args.command == "refresh")
    print(json.dumps(lock, indent=2))


if __name__ == "__main__":
    main()

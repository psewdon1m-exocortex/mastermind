"""Package released Bridge plugins for standalone and managed installations."""
import argparse
import io
import json
import os
import re
import zipfile
from pathlib import Path

from component_release import file_bytes, json_bytes, publish_assets, sha
from known_problems_gate import read_json, require
from release_promote import GitHub

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_FILES = ("main.js", "manifest.json", "styles.css")
METADATA = "bridge-release.json"


def identity(version, revision, tag):
    require(isinstance(version, str) and re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version)
            and version != "0.0.0", "Invalid Bridge version")
    require(re.fullmatch(r"[a-f0-9]{40}", revision), "Exact source revision is required")
    require(tag == "bridge-v" + version, "Tag must match bridge-v plus the exact Bridge version")


def manifest(folder):
    value = read_json(folder / "manifest.json")
    require(value.get("id") == "mastermind-bridge" and value.get("isDesktopOnly") is True,
            "Unexpected Bridge identity or platform")
    return value


def versions(root):
    bridge = root / "bridge"
    version = manifest(bridge).get("version")
    package = read_json(bridge / "package.json")
    lock = read_json(bridge / "package-lock.json")
    require(version == package.get("version") == lock.get("version") == lock["packages"][""].get("version"),
            "Bridge package versions disagree")
    identity(version, "0" * 40, "bridge-v" + str(version))
    return version


def archive_name(version):
    return "mastermind-bridge-" + version + ".zip"


def checksums(payload):
    return "".join(sha(data) + "  " + name + "\n" for name, data in sorted(payload.items())).encode()


def package(root, output, revision, tag=None):
    version = versions(root)
    tag = "bridge-v" + version if tag is None else tag
    identity(version, revision, tag)
    source = root / "bridge/dist"
    require(not source.is_symlink(), "Linked build directory")
    value = manifest(source)
    require(value == manifest(root / "bridge") and value["version"] == version,
            "Built manifest is stale; rebuild Bridge")
    payload = {name: file_bytes(source / name) for name in PLUGIN_FILES}
    require(read_json(source / "integrity.json") == {name: sha(data) for name, data in payload.items()},
            "Build integrity mismatch; rebuild Bridge")
    archive = io.BytesIO()
    # A fixed timestamp, modes and ordering make repeated packages byte-identical.
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as stream:
        for name, data in sorted(payload.items()):
            entry = zipfile.ZipInfo("mastermind-bridge/" + name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            stream.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    payload[archive_name(version)] = archive.getvalue()
    payload[METADATA] = json_bytes({
        "schema": "mastermind.bridge-release.v2", "version": version, "revision": revision, "tag": tag,
        "distribution": "stable", "managed_protocol_version": 1,
        "native_reference_obsidian_version": read_json(root / "component-lock.json")["obsidian"]["version"].removeprefix("v"),
        "files": {name: sha(data) for name, data in payload.items()},
    })
    payload["SHA256SUMS"] = checksums(payload)
    output.mkdir(parents=True, exist_ok=True)
    require(not output.is_symlink() and not any(output.iterdir()), "Output directory must be empty")
    for name, data in payload.items():
        (output / name).write_bytes(data)
    return verify(output, revision, tag)


def verify(folder, revision, tag):
    require(folder.is_dir() and not folder.is_symlink(), "Missing or linked release directory")
    value = manifest(folder)
    version = value.get("version")
    identity(version, revision, tag)
    names = {*PLUGIN_FILES, archive_name(version), METADATA, "SHA256SUMS"}
    require({path.name for path in folder.iterdir()} == names, "Unexpected release file inventory")
    payload = {name: file_bytes(folder / name) for name in names}
    require(payload.pop("SHA256SUMS") == checksums(payload), "Release checksum mismatch")
    metadata = read_json(folder / METADATA)
    require(metadata.get("schema") == "mastermind.bridge-release.v2" and metadata.get("version") == version
            and metadata.get("revision") == revision and metadata.get("tag") == tag
            and metadata.get("distribution") == "stable"
            and type(metadata.get("managed_protocol_version")) is int and metadata["managed_protocol_version"] == 1,
            "Release metadata does not match the source, tag or distribution")
    require(isinstance(metadata.get("native_reference_obsidian_version"), str)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", metadata["native_reference_obsidian_version"]),
            "Missing pinned native reference version")
    require(metadata.get("files") == {name: sha(data) for name, data in payload.items() if name != METADATA},
            "Release metadata hash mismatch")
    with zipfile.ZipFile(io.BytesIO(payload[archive_name(version)])) as stream:
        entries = stream.infolist()
        expected = {"mastermind-bridge/" + name for name in PLUGIN_FILES}
        require(len(entries) == len(expected) and {entry.filename for entry in entries} == expected,
                "Unexpected ZIP file inventory")
        for entry in entries:
            name = entry.filename.split("/")[1]
            require(entry.file_size == len(payload[name]) and entry.external_attr >> 16 == 0o100644
                    and not entry.flag_bits & 1, "Unsafe ZIP entry")
            require(stream.read(entry) == payload[name], "ZIP and loose plugin assets differ")
    return metadata


def release_notes(metadata):
    version = metadata["version"]
    return (
        f"Mastermind Bridge {version} — standalone and managed desktop plugin.\n\n"
        f"Download `{archive_name(version)}` and extract its `mastermind-bridge` folder into "
        "`<vault>/.obsidian/plugins/`, then enable Mastermind Bridge in Obsidian. "
        "The three loose plugin files are also attached. Verify downloads with `SHA256SUMS`.\n\n"
        f"Native @ links in Graph, Local graph and link panes require the pinned Obsidian "
        f"{metadata['native_reference_obsidian_version']}; other versions disable that integration. "
        "Portable mode uses local notes and reference history. Live Chronos/Saturn cards require "
        "the managed service connection; remote enrollment and Vault synchronization are not included. "
        "Managed installations use the exact Bridge artifact selected by their Mastermind release.\n\n"
        f"Source commit: `{metadata['revision']}`. See `bridge/README.md` in that revision for details.\n"
    )


def publish(folder, revision, tag, github):
    metadata = verify(folder, revision, tag)
    return publish_assets(folder, revision, tag, github, title="Mastermind Bridge " + metadata["version"],
                          notes=release_notes(metadata))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("package", "verify", "publish"))
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--tag", help="Required for verify/publish; defaults to bridge-v<version> when packaging")
    args = parser.parse_args()
    if args.command == "package":
        result = package(ROOT, args.folder, args.revision, args.tag)
    elif args.command == "verify":
        result = verify(args.folder, args.revision, args.tag)
    else:
        require(os.environ.get("GITHUB_EVENT_NAME") == "push"
                and os.environ.get("GITHUB_REF") == "refs/tags/" + (args.tag or "")
                and os.environ.get("GITHUB_SHA") == args.revision,
                "Publication requires the matching GitHub tag-push job")
        result = publish(args.folder, args.revision, args.tag,
                         GitHub(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GH_TOKEN", "")))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

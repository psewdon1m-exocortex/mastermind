"""Package and publish the independently versioned Weaver library."""
import argparse
import ast
import io
import os
import re
import zipfile
from email.parser import BytesParser
from pathlib import Path

from component_release import file_bytes, json_bytes, publish_assets, sha
from known_problems_gate import read_json, require
from release_promote import GitHub

ROOT = Path(__file__).resolve().parents[1]
METADATA = "weaver-release.json"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"


def current_version(root=ROOT):
    module = ast.parse((root / "packages/weaver/src/mastermind_weaver/__init__.py").read_text("utf-8"))
    return next(ast.literal_eval(item.value) for item in module.body if isinstance(item, ast.Assign)
                and any(isinstance(name, ast.Name) and name.id == "__version__" for name in item.targets))


def identity(version, revision, tag):
    require(isinstance(version, str) and re.fullmatch(VERSION, version) and version != "0.0.0", "Invalid Weaver version")
    require(re.fullmatch(r"[a-f0-9]{40}", revision), "Exact Weaver source revision is required")
    require(tag == "weaver-v" + version, "Tag must match weaver-v plus the exact Weaver version")


def wheel_name(version):
    return f"mastermind_weaver-{version}-py3-none-any.whl"


def verify_wheel(data, version):
    dist_info = f"mastermind_weaver-{version}.dist-info"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        names = {member.filename for member in entries}
        require(len(names) == len(entries) and len(names) <= 100 and
                sum(member.file_size for member in entries) <= 2 * 1024**2, "Invalid Weaver wheel inventory")
        for member in entries:
            directory, filename = member.filename.split("/", 1)
            require(member.external_attr >> 28 != 0o12 and not member.flag_bits & 1 and
                    ((directory == "mastermind_weaver" and re.fullmatch(r"[a-z_]+\.py|calibration\.json", filename))
                     or (directory == dist_info and filename in {"METADATA", "WHEEL", "RECORD", "top_level.txt"})),
                    "Invalid Weaver wheel member: " + member.filename)
        require({"mastermind_weaver/__init__.py", "mastermind_weaver/calibration.json",
                 f"{dist_info}/METADATA", f"{dist_info}/WHEEL", f"{dist_info}/RECORD"} <= names,
                "Weaver wheel is incomplete")
        metadata = BytesParser().parsebytes(archive.read(f"{dist_info}/METADATA"))
        require(metadata.get("Name") == "mastermind-weaver" and metadata.get("Version") == version,
                "Weaver wheel metadata differs from its release")


def verify(folder, revision, tag):
    require(folder.is_dir() and not folder.is_symlink(), "Missing Weaver release directory")
    metadata = read_json(folder / METADATA)
    version = metadata.get("version")
    identity(version, revision, tag)
    wheel = wheel_name(version)
    require({item.name for item in folder.iterdir()} == {METADATA, wheel}, "Unexpected Weaver release assets")
    data = file_bytes(folder / wheel)
    require(metadata == {"schema": "mastermind.weaver-release.v1", "version": version, "revision": revision,
                         "tag": tag, "host_protocol_version": 1, "wheel": wheel, "sha256": sha(data)},
            "Weaver release metadata differs from its source or wheel")
    verify_wheel(data, version)
    return metadata


def package(wheel, output, revision, tag):
    version = current_version()
    identity(version, revision, tag)
    require(wheel.name == wheel_name(version), "Weaver wheel filename differs from source version")
    data = file_bytes(wheel)
    verify_wheel(data, version)
    output.mkdir(parents=True, exist_ok=True)
    require(not output.is_symlink() and not any(output.iterdir()), "Use an empty Weaver release directory")
    (output / wheel.name).write_bytes(data)
    (output / METADATA).write_bytes(json_bytes({
        "schema": "mastermind.weaver-release.v1", "version": version, "revision": revision, "tag": tag,
        "host_protocol_version": 1, "wheel": wheel.name, "sha256": sha(data),
    }))
    return verify(output, revision, tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("package", "verify", "publish"))
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    if args.command == "package":
        require(args.wheel is not None, "Supply the built Weaver wheel")
        result = package(args.wheel, args.folder, args.revision, args.tag)
    elif args.command == "verify":
        result = verify(args.folder, args.revision, args.tag)
    else:
        require(os.environ.get("GITHUB_EVENT_NAME") == "push"
                and os.environ.get("GITHUB_REF") == "refs/tags/" + args.tag
                and os.environ.get("GITHUB_SHA") == args.revision, "Publication requires the matching Weaver tag-push job")
        metadata = verify(args.folder, args.revision, args.tag)
        github = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
        result = publish_assets(args.folder, args.revision, args.tag, github,
                                title="Mastermind Weaver " + metadata["version"],
                                notes=f"Scoped retrieval, graph traversal and placement for the Weaver host protocol.\n\nSource: `{args.revision}`.")
    print(json_bytes(result).decode(), end="")


if __name__ == "__main__":
    main()

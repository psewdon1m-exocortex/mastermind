"""Assemble unpublished signed artifacts served inside the qualification host."""
import argparse
import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/"scripts"))
from build_release import sign

FIXTURE = ROOT/".local/host-fixture"
MASTERMIND_ASSETS = {
    "mastermind-release.json", "mastermind-release.json.sig.json", "mastermind-compose.tar.gz",
    "bootstrap.sh", "mastermind.pem", "SHA256SUMS",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mastermind-only", action="store_true",
                        help="Serve unpublished Mastermind candidates assembled with published Servitor")
    args = parser.parse_args()
    release_root = FIXTURE/"release-assets/psewdon1m-exocortex"
    for source in sorted(FIXTURE.glob("release-*")):
        if source.name == "release-assets" or not (source/"mastermind-release.json").is_file():
            continue
        version = json.loads((source/"mastermind-release.json").read_text())["version"]
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
            raise ValueError("Invalid Mastermind fixture version")
        target = release_root/"mastermind/releases/download"/("mastermind-v"+version)
        if args.mastermind_only:
            stage_signed_mastermind(source, target)
        else:
            target.mkdir(parents=True, exist_ok=True)
            for path in source.iterdir():
                if path.is_file():
                    shutil.copyfile(path, target/path.name)
    if args.mastermind_only:
        print("Prepared local release transport for signed Mastermind candidates")
        return
    stage_legacy_neptune(release_root)


def stage_signed_mastermind(source, target):
    paths = [source / name for name in sorted(MASTERMIND_ASSETS)]
    if source.is_symlink() or not all(path.is_file() and not path.is_symlink() for path in paths):
        raise ValueError("The signed Mastermind qualification bundle is incomplete")
    if target.exists():
        if target.is_symlink() or {path.name for path in target.iterdir()} != MASTERMIND_ASSETS:
            raise ValueError("The staged Mastermind fixture inventory differs")
        for path in paths:
            staged = target / path.name
            if staged.is_symlink() or not staged.is_file() or digest(staged) != digest(path):
                raise ValueError("The staged Mastermind fixture bytes differ")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stage-", dir=target.parent.parent) as work:
        unpublished = Path(work) / "release"
        unpublished.mkdir()
        for path in paths:
            shutil.copyfile(path, unpublished / path.name)
        unpublished.rename(target)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_legacy_neptune(release_root):
    target = release_root/"neptune/releases/download/neptune-v0.1.7"
    target.mkdir(parents=True, exist_ok=True)
    source = ROOT/".local/services/neptune"
    artifact = target/"neptune-linux-x64.tar.gz"
    inputs = {"neptuned": source/".qualification-release/Neptune.Linux",
              "appsettings.json": source/".qualification-release/appsettings.json",
              **{name: source/"packaging/linux"/name for name in ("install.sh", "neptunectl", "neptune.service")}}
    with tarfile.open(artifact, "w:gz") as archive:
        for name, path in sorted(inputs.items()):
            info = archive.gettarinfo(str(path), arcname=name)
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if name in ("neptuned", "neptunectl", "install.sh") else 0o644
            if name != "neptuned":
                body = path.read_text("utf-8").encode("utf-8")
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
            else:
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
    manifest = target/"neptune-linux-release-linux-x64.json"
    manifest.write_text(json.dumps({"schema": "exocortex.neptune.release.v1", "product": "neptune-linux",
        "version": "0.1.7", "runtime": "linux-x64", "artifact": artifact.name, "sha256": digest(artifact)}, indent=2)+"\n", newline="\n")
    sign(manifest, FIXTURE/"neptune-signing.key")
    print("Prepared signed local Mastermind/Neptune release transport; artifacts remain unpublished")


if __name__ == "__main__":
    main()

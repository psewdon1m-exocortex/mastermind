"""Move a qualified candidate to a protected release runner."""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from gzip import GzipFile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from known_problems_gate import read_json, require

SHA = re.compile(r"[a-f0-9]{64}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MEMBER = re.compile(r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*")
ARCHIVE_NAME = "qualification.tar.gz"
MAX_ARCHIVE = 1024**3
MAX_EXPANDED = 2 * 1024**3
MAX_FILES = 20_000


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_member(name, seen):
    path = PurePosixPath(name)
    require(MEMBER.fullmatch(name) and all(part not in {".", ".."} for part in name.split("/")) and
            name.casefold() not in seen, "Unsafe or duplicate candidate archive path")
    seen.add(name.casefold())
    require(len(seen) <= MAX_FILES, "Candidate archive has too many files")
    return path


def check_revision(candidate, revision):
    require(re.fullmatch(r"[a-f0-9]{40}", revision), "Full qualification revision required")
    record = read_json(candidate / "qualification.json")
    require(record.get("schema") == "mastermind.release-qualification.v1" and record.get("revision") == revision,
            "Qualification does not belong to this revision")


def pack(candidate, archive, revision):
    require(candidate.is_dir() and not candidate.is_symlink() and not candidate.is_junction() and
            not archive.resolve().is_relative_to(candidate.resolve()),
            "Candidate must be a regular directory and archive must be outside it")
    seen, files, total = set(), [], 0
    for path in sorted(candidate.rglob("*")):
        info = path.lstat()
        require(not path.is_symlink() and not path.is_junction(), "Candidate contains a linked path")
        if stat.S_ISDIR(info.st_mode):
            continue
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Candidate contains a non-regular file")
        name = path.relative_to(candidate).as_posix()
        checked_member(name, seen)
        total += info.st_size
        require(total <= MAX_EXPANDED, "Candidate exceeds the expanded size limit")
        files.append((name, path))
    check_revision(candidate, revision)
    with archive.open("xb") as stream:
        try:
            with GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as compressed, \
                    tarfile.open(fileobj=compressed, mode="w") as bundle:
                for name, path in files:
                    member = bundle.gettarinfo(str(path), arcname=name)
                    require(member.isfile(), "Candidate file changed before packing")
                    member.uid = member.gid = member.mtime = 0
                    member.uname = member.gname = ""
                    member.mode = 0o600
                    with path.open("rb") as source:
                        bundle.addfile(member, source)
            require(stream.tell() <= MAX_ARCHIVE, "Candidate exceeds the archive size limit")
        except BaseException:
            stream.close()
            archive.unlink()
            raise
    return {"revision": revision, "sha256": digest(archive), "bytes": archive.stat().st_size}


def unpack(archive, output, revision, checksum):
    info = archive.lstat()
    require(SHA.fullmatch(checksum) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            0 < info.st_size <= MAX_ARCHIVE and digest(archive) == checksum, "Qualification archive size or SHA-256 differs")
    require(not output.exists() and not output.is_symlink(), "Qualification output already exists")
    seen, total = set(), 0
    with tempfile.TemporaryDirectory(prefix="mastermind-candidate-", dir=output.parent) as temporary:
        stage = Path(temporary) / "candidate"
        stage.mkdir(mode=0o700)
        with tarfile.open(archive, mode="r:gz") as bundle:
            for member in bundle:
                name = checked_member(member.name, seen)
                require(member.isfile() and not member.sparse, "Qualification archive contains a non-regular file")
                total += member.size
                require(0 <= member.size and total <= MAX_EXPANDED, "Qualification archive exceeds the expanded size limit")
                target = stage.joinpath(*name.parts)
                target.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
                with bundle.extractfile(member) as source, target.open("xb") as destination:
                    shutil.copyfileobj(source, destination, 1024 * 1024)
        require((stage / "qualification.json").is_file(), "Qualification record missing from handoff")
        check_revision(stage, revision)
        stage.rename(output)


def retrieve(reference, repository, revision, checksum, output):
    prefix, separator, manifest = reference.rpartition("@sha256:")
    require(REPOSITORY.fullmatch(repository) and prefix == f"ghcr.io/{repository.lower()}/qualification" and
            separator and SHA.fullmatch(manifest), "A digest-pinned qualification package in this repository is required")
    require(SHA.fullmatch(checksum) and re.fullmatch(r"[a-f0-9]{40}", revision), "Exact archive and source digests required")
    token = os.environ.pop("GHCR_TOKEN", "")
    actor = os.environ.get("GITHUB_ACTOR", "")
    require(token and actor, "Read-only GitHub registry credentials are required")
    owner, project = repository.lower().split("/")
    name = quote(project + "/qualification", safe="")
    package = json.loads(subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", f"orgs/{owner}/packages/container/{name}"],
        env={**os.environ, "GH_TOKEN": token}, text=True, timeout=90))
    require(package.get("visibility") == "private", "Qualification evidence requires a private GitHub package")
    with tempfile.TemporaryDirectory(prefix="mastermind-handoff-") as temporary:
        root = Path(temporary)
        docker = ["docker", "--config", str(root / "docker")]
        subprocess.run([*docker, "login", "ghcr.io", "--username", actor, "--password-stdin"],
                       input=token.encode(), capture_output=True, timeout=90, check=True)
        del token
        subprocess.run([*docker, "pull", "--platform", "linux/amd64", "--quiet", reference],
                       timeout=900, check=True)
        label = subprocess.check_output([*docker, "image", "inspect", "--format",
            '{{index .Config.Labels "org.opencontainers.image.revision"}}', reference], text=True, timeout=120).strip()
        require(label == revision, "Qualification image belongs to another revision")
        container = subprocess.check_output([*docker, "create", "--entrypoint", "/must-not-execute", reference],
                                            text=True, timeout=120).strip()
        require(SHA.fullmatch(container), "Invalid qualification container identifier")
        archive = root / ARCHIVE_NAME
        try:
            subprocess.run([*docker, "cp", container + ":/" + ARCHIVE_NAME, str(archive)], timeout=900, check=True)
        finally:
            subprocess.run([*docker, "rm", "--volumes", container], timeout=120, check=True)
        unpack(archive, output, revision, checksum)


def seal(archive, output, revision, key):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    require(re.fullmatch(r"[a-f0-9]{40}", revision) and len(key) == 32, "Exact revision and a 256-bit handoff key required")
    info = archive.lstat()
    require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_ARCHIVE, "Invalid qualification archive size")
    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(revision.encode("ascii"))
    with archive.open("rb") as source, output.open("xb") as sealed:
        try:
            checksum = hashlib.sha256()
            sealed.write(nonce)
            remaining = info.st_size
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                require(chunk, "Qualification archive was truncated during sealing")
                checksum.update(chunk)
                sealed.write(encryptor.update(chunk))
                remaining -= len(chunk)
            require(not source.read(1), "Qualification archive grew during sealing")
            sealed.write(encryptor.finalize())
            sealed.write(encryptor.tag)
        except BaseException:
            sealed.close()
            output.unlink()
            raise
    return {"revision": revision, "sha256": checksum.hexdigest(), "sealed_sha256": digest(output), "bytes": output.stat().st_size}


def unseal(sealed, output, revision, checksum, key):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    require(re.fullmatch(r"[a-f0-9]{40}", revision) and SHA.fullmatch(checksum) and len(key) == 32,
            "Exact revision, archive SHA-256 and a 256-bit handoff key required")
    info = sealed.lstat()
    require(stat.S_ISREG(info.st_mode) and 28 < info.st_size <= MAX_ARCHIVE + 28, "Invalid sealed qualification size")
    with tempfile.TemporaryDirectory(prefix="mastermind-sealed-", dir=output.parent) as temporary:
        archive = Path(temporary) / ARCHIVE_NAME
        with sealed.open("rb") as source, archive.open("xb") as target:
            nonce = source.read(12)
            source.seek(-16, os.SEEK_END)
            decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, source.read(16))).decryptor()
            decryptor.authenticate_additional_data(revision.encode("ascii"))
            source.seek(12)
            remaining = info.st_size - 28
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                require(chunk, "Sealed qualification archive was truncated")
                target.write(decryptor.update(chunk))
                remaining -= len(chunk)
            try:
                target.write(decryptor.finalize())
            except InvalidTag:
                raise ValueError("Sealed qualification authentication failed") from None
        unpack(archive, output, revision, checksum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    packing = commands.add_parser("pack")
    packing.add_argument("--candidate", type=Path, required=True)
    packing.add_argument("--archive", type=Path, required=True)
    packing.add_argument("--revision", required=True)
    fetching = commands.add_parser("retrieve")
    for name in ("reference", "repository", "revision", "sha256"):
        fetching.add_argument("--" + name, required=True)
    fetching.add_argument("--output", type=Path, required=True)
    sealing = commands.add_parser("seal")
    sealing.add_argument("--archive", type=Path, required=True)
    sealing.add_argument("--sealed", type=Path, required=True)
    sealing.add_argument("--revision", required=True)
    opening = commands.add_parser("unseal")
    opening.add_argument("--sealed", type=Path, required=True)
    opening.add_argument("--output", type=Path, required=True)
    opening.add_argument("--revision", required=True)
    opening.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            print(json.dumps(pack(args.candidate, args.archive, args.revision)))
        elif args.command == "retrieve":
            retrieve(args.reference, args.repository, args.revision, args.sha256, args.output)
            print("PASS imported qualification for " + args.revision)
        else:
            encoded = os.environ.pop("MASTERMIND_QUALIFICATION_TRANSFER_KEY", "")
            require(SHA.fullmatch(encoded), "A one-time sealed qualification key is required")
            key = bytes.fromhex(encoded)
            del encoded
            if args.command == "seal":
                print(json.dumps(seal(args.archive, args.sealed, args.revision, key)))
            else:
                unseal(args.sealed, args.output, args.revision, args.sha256, key)
                print("PASS authenticated qualification for " + args.revision)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(1, f"Qualification handoff failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

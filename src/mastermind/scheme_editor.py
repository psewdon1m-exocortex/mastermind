"""Signed Scheme browser assets, stored separately from Vault documents."""
import gzip
import hashlib
import io
import json
import logging
import re
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path
from time import sleep, time

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .component_updates import ASSET_HOSTS, published_version, release_bytes, release_json, version
from .errors import DomainError
from .fs import atomic_json, atomic_write

BUNDLED = Path(__file__).resolve().parents[2] / "vendor/forge-scheme"
MANIFEST = "forge-scheme-web.json"
SIGNATURE = "forge-scheme-web.sig"
ARCHIVE = "forge-scheme-web.json.gz"
KEY = "forge-release-public-key.hex"
DOMAIN = b"forge.scheme-web.v1\0"
DIGEST = re.compile(r"[a-f0-9]{64}")
LIMIT = 2 * 1024**2
logger = logging.getLogger(__name__)


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def read_bytes(path, limit):
    if path.is_symlink():
        raise ValueError("Unexpected Scheme asset path")
    with path.open("rb") as source:
        value = source.read(limit + 1)
    if len(value) > limit:
        raise ValueError("Scheme asset limit exceeded")
    return value


def verified_manifest(key, payload, signature):
    key.verify(signature, DOMAIN + payload)
    metadata = json.loads(payload)
    if not isinstance(metadata, dict):
        raise TypeError("Invalid Scheme manifest")
    number = metadata.get("version")
    artifact = metadata.get("artifact")
    revision = metadata.get("sourceRevision")
    if (not version(number) or number == "0.0.0" or metadata.get("releaseTag") != f"scheme-v{number}"
            or metadata.get("format") != "forge-scheme-web-v1" or type(metadata.get("protocol")) is not int
            or metadata["protocol"] != 1 or metadata.get("documentSchemas") != [1] or not isinstance(revision, str)
            or not re.fullmatch(r"[a-f0-9]{40}", revision) or not isinstance(artifact, dict)
            or artifact.get("name") != ARCHIVE or type(artifact.get("size")) is not int
            or not 0 < artifact["size"] <= LIMIT or not isinstance(artifact.get("sha256"), str)
            or not DIGEST.fullmatch(artifact["sha256"])):
        raise ValueError("Incompatible Scheme release")
    return metadata


@dataclass(frozen=True)
class SchemeRelease:
    manifest: bytes
    signature: bytes
    artifact: bytes
    version: str
    browser: dict

    @property
    def digest(self):
        return checksum(self.manifest)

    def identity(self):
        return {"version": self.version, "manifest_sha256": self.digest}


def verified_release(key, manifest, signature, artifact):
    metadata = verified_manifest(key, manifest, signature)
    expected = metadata["artifact"]
    if len(artifact) != expected["size"] or checksum(artifact) != expected["sha256"]:
        raise ValueError("Scheme artifact checksum mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(artifact)) as stream:
        contents = stream.read(4 * 1024**2 + 1)
    if len(contents) > 4 * 1024**2:
        raise ValueError("Scheme browser payload exceeds the size limit")
    browser = json.loads(contents)
    if (not isinstance(browser, dict) or set(browser) != {"script", "style"}
            or not isinstance(browser["script"], str) or not browser["script"]
            or not isinstance(browser["style"], str) or "</script" in browser["script"].lower()
            or "</style" in browser["style"].lower()):
        raise ValueError("Unsafe Scheme browser payload")
    return SchemeRelease(manifest, signature, artifact, metadata["version"], browser)


def stable_version(release):
    return published_version(release, "scheme-v") if isinstance(release, dict) and release.get("immutable") is True else None


def forge_request(fetch, url, **options):
    try:
        return fetch(url, **options)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
        pass
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in (500, 502, 503, 504) or error.response.headers.get("retry-after"):
            raise
    sleep(0.5)
    return fetch(url, **options)


class SchemeEditor:
    def __init__(self, root, bundled=BUNDLED, *, kernel):
        self.root, self.bundled = root, bundled
        self.kernel = kernel
        self.state = root / "active.json"
        self.catalog = root / "last-register-check.json"
        self.lock = threading.Lock()

    def key(self):
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(read_bytes(self.bundled / KEY, 256).decode().strip()))

    def selection(self):
        if not self.state.exists():
            return {"active": "baseline", "previous": None}
        try:
            data = json.loads(read_bytes(self.state, 1024))
            if (not isinstance(data, dict) or set(data) != {"active", "previous"} or data["active"] is None
                    or any(item is not None and (not isinstance(item, str)
                           or item != "baseline" and not DIGEST.fullmatch(item)) for item in data.values())):
                raise ValueError("Invalid Scheme selection")
            return data
        except (OSError, ValueError):
            raise DomainError("SCHEME_SELECTION_INVALID", "Scheme selection requires recovery.", 503) from None

    def load(self, entry):
        path = self.bundled if entry == "baseline" else self.root / "versions" / entry
        try:
            result = verified_release(self.key(), read_bytes(path / MANIFEST, 8192),
                                      read_bytes(path / SIGNATURE, 64), read_bytes(path / ARCHIVE, LIMIT))
            if entry != "baseline" and result.digest != entry:
                raise ValueError("Scheme release digest mismatch")
            return result
        except (OSError, ValueError, TypeError, EOFError, zlib.error, InvalidSignature):
            raise DomainError("SCHEME_ARTIFACT_INVALID", "The local Scheme editor failed verification.", 503) from None

    def status(self):
        state = self.selection()
        active = self.load(state["active"])
        previous = self.load(state["previous"]).identity() if state["previous"] else None
        return {"active": active.identity(), "previous": previous, "last_check": self.last_check()}

    def last_check(self):
        try:
            record = json.loads(read_bytes(self.catalog, 1024))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning("Could not read the last verified Scheme release")
            return None
        if (isinstance(record, dict) and version(record.get("version"))
                and type(record.get("checked_at")) is int and 0 < record["checked_at"] <= 253402300799):
            return {"version": record["version"], "checked_at": record["checked_at"]}
        return None

    def editor(self):
        active = self.load(self.selection()["active"])
        return {"version": active.version, "protocol": 1, **active.browser}

    def published_manifest(self, repository, number):
        tag = f"scheme-v{number}"
        endpoint = f"https://api.github.com/repos/{repository}/releases/tags/{tag}"
        entry, _ = forge_request(release_json, endpoint)
        if stable_version(entry) != number:
            raise ValueError("Expected an immutable stable Scheme release")
        base = f"https://github.com/{repository}/releases/download/{tag}"
        raw = forge_request(release_bytes, f"{base}/{MANIFEST}", hosts=ASSET_HOSTS, limit=8192)
        signature = forge_request(release_bytes, f"{base}/{SIGNATURE}", hosts=ASSET_HOSTS, limit=64)
        metadata = verified_manifest(self.key(), raw, signature)
        if metadata["version"] != number:
            raise ValueError("Scheme manifest differs from the selected version")
        return base, raw, signature, metadata["artifact"]["size"]

    def check(self):
        current = self.status()
        repository = self.kernel.github_repository("forge")
        try:
            latest = None
            for page in range(1, 6):
                releases, _ = forge_request(
                    release_json, f"https://api.github.com/repos/{repository}/releases?per_page=100&page={page}",
                )
                if not isinstance(releases, list):
                    raise TypeError("Invalid Forge release listing")
                latest = max([latest, *(stable_version(entry) for entry in releases)], key=version)
                if len(releases) < 100:
                    break
            else:
                raise ValueError("Forge release listing is incomplete")
            if latest is None:
                raise ValueError("No stable Scheme release in the Forge listing")
            update = None
            if latest != current["active"]["version"]:
                _, raw, _, _ = self.published_manifest(repository, latest)
                if version(latest) > version(current["active"]["version"]):
                    update = {"version": latest, "manifest_sha256": checksum(raw)}
        except httpx.HTTPStatusError as error:
            response = error.response
            logger.warning("Scheme release check received HTTP %s from Forge", response.status_code)
            if response.status_code == 429 or (response.status_code == 403 and (
                    response.headers.get("x-ratelimit-remaining") == "0" or response.headers.get("retry-after"))):
                raise DomainError("SCHEME_SOURCE_RATE_LIMITED", "GitHub is limiting release checks. Try again later.", 503) from None
            raise DomainError("SCHEME_SOURCE_UNAVAILABLE", "Forge is temporarily unavailable. Try again later.", 503) from None
        except (httpx.RequestError, OSError) as error:
            logger.warning("Scheme release check could not reach Forge (%s)", type(error).__name__)
            raise DomainError("SCHEME_SOURCE_UNAVAILABLE", "Forge is temporarily unavailable. Try again later.", 503) from None
        except (ValueError, TypeError, InvalidSignature) as error:
            logger.warning("Scheme release verification failed (%s)", type(error).__name__)
            raise DomainError("SCHEME_SOURCE_UNVERIFIED", "The Forge Scheme release could not be verified.", 503) from None

        record = {"version": latest, "checked_at": int(time())}
        try:
            atomic_json(self.catalog, record)
        except OSError:
            logger.warning("Could not cache the last verified Scheme release")
        return {**current, "latest_version": latest, "update": update, "last_check": record}

    def select(self, entry, previous):
        atomic_json(self.state, {"active": entry, "previous": previous})
        return self.status()

    def install(self, number, manifest_sha256):
        if not version(number) or not DIGEST.fullmatch(manifest_sha256):
            raise DomainError("SCHEME_RELEASE_INVALID", "Select a verified Scheme release.", 422)
        if not self.lock.acquire(blocking=False):
            raise DomainError("SCHEME_UPDATE_BUSY", "A Scheme update is already in progress.", 409)
        try:
            state = self.selection()
            current = self.load(state["active"])
            if version(number) <= version(current.version):
                raise DomainError("SCHEME_RELEASE_STALE", "Check for updates against the active Scheme version.", 409)
            repository = self.kernel.github_repository("forge")
            try:
                base, manifest, signature, size = self.published_manifest(repository, number)
                if checksum(manifest) != manifest_sha256:
                    raise DomainError("SCHEME_RELEASE_CHANGED", "The Scheme release changed. Check again.", 409)
                body = release_bytes(f"{base}/{ARCHIVE}", hosts=ASSET_HOSTS, limit=size)
                release = verified_release(self.key(), manifest, signature, body)
            except (httpx.HTTPError, OSError, ValueError, TypeError, EOFError, zlib.error, InvalidSignature):
                raise DomainError("SCHEME_RELEASE_INVALID", "The Scheme release failed verification.", 502) from None
            directory = self.root / "versions" / release.digest
            for name, content in ((MANIFEST, manifest), (SIGNATURE, signature), (ARCHIVE, body)):
                atomic_write(directory / name, content)
            return self.select(release.digest, state["active"])
        finally:
            self.lock.release()

    def rollback(self, manifest_sha256):
        if not self.lock.acquire(blocking=False):
            raise DomainError("SCHEME_UPDATE_BUSY", "A Scheme update is already in progress.", 409)
        try:
            state = self.selection()
            if not state["previous"] or self.load(state["previous"]).digest != manifest_sha256:
                raise DomainError("SCHEME_ROLLBACK_STALE", "Select the current previous Scheme version.", 409)
            self.load(state["active"])
            return self.select(state["previous"], state["active"])
        finally:
            self.lock.release()

"""Inventory and component selection for the signed Mastermind update transaction."""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from .bridge_artifacts import bridge_version
from .errors import DomainError
from .fs import sha_file


COMPONENTS = ("obsidian", "weaver", "bridge")
VERSION = r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}"
OBSIDIAN = "obsidianmd/obsidian-releases"
ASSET_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
LOCK = Path(__file__).resolve().parents[2] / "component-lock.json"
PUBLISHED_PINS = LOCK.parent / ".release/components.json"
BRIDGE_FILES = ("main.js", "manifest.json", "styles.css")


@dataclass(frozen=True)
class ComponentRelease:
    version: str
    versions: dict
    artifacts: dict
    manifest_sha256: str


def version(value):
    return tuple(map(int, value.split("."))) if isinstance(value, str) and re.fullmatch(VERSION, value) else ()


def release_bytes(url, *, hosts=("api.github.com",), limit=4 * 1024**2):
    deadline = time.monotonic() + 12
    with httpx.Client(timeout=4, trust_env=False, follow_redirects=False) as client:
        for _ in range(4):
            target = httpx.URL(url)
            if (target.scheme != "https" or target.host not in hosts or target.port not in (None, 443)
                    or target.username or target.password):
                break
            with client.stream("GET", target, headers={"Accept": "application/json"}) as response:
                if response.is_redirect and response.next_request is not None:
                    url = response.next_request.url
                    continue
                response.raise_for_status()
                body = bytearray()
                for block in response.iter_bytes():
                    if len(body) + len(block) > limit or time.monotonic() > deadline:
                        raise ValueError("Release metadata exceeded its bounds")
                    body.extend(block)
                return bytes(body)
    raise ValueError("Unexpected release metadata redirect")


def release_json(url, *, hosts=("api.github.com",), limit=4 * 1024**2):
    body = release_bytes(url, hosts=hosts, limit=limit)
    return json.loads(body), hashlib.sha256(body).hexdigest()


def published_version(entry, prefix):
    if (not isinstance(entry, dict) or entry.get("draft") is not False
            or entry.get("prerelease") is not False):
        return None
    tag = entry.get("tag_name")
    if isinstance(tag, str) and tag.startswith(prefix) and version(tag[len(prefix):]):
        return tag[len(prefix):]
    return None


def published_modules(repository, components):
    latest = dict.fromkeys(components)
    for page in range(1, 6):
        entries, _ = release_json(f"https://api.github.com/repos/{repository}/releases?per_page=100&page={page}")
        if not isinstance(entries, list):
            raise ValueError("Invalid component release listing")
        for entry in entries:
            for component, current in latest.items():
                value = published_version(entry, component + "-v")
                if version(value) > version(current):
                    latest[component] = value
        if len(entries) < 100:
            return latest
    raise ValueError("Component release listing is incomplete")


def installed_components(artifacts, weaver):
    try:
        obsidian = json.loads(LOCK.read_text("utf-8"))["obsidian"]["version"].removeprefix("v")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        obsidian = None
    try:
        bridge = bridge_version(artifacts) if artifacts else None
    except (OSError, ValueError, DomainError):
        bridge = None
    return {"obsidian": obsidian if version(obsidian) else None, "weaver": weaver, "bridge": bridge}


def read_metadata(path):
    try:
        value = json.loads(path.read_text("utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def sha256(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) else None


def published_artifact(pins, name, installed_version):
    pin = pins.get(name, {}) if isinstance(pins, dict) else {}
    if not isinstance(pin, dict) or pin.get("version") != installed_version:
        return None
    assets = pin.get("assets", {})
    if not isinstance(assets, dict):
        return None
    if name == "weaver":
        return sha256(assets.get(f"mastermind_weaver-{installed_version}-py3-none-any.whl"))
    files = tuple(sha256(assets.get(file)) for file in BRIDGE_FILES)
    return files if all(files) else None


def installed_artifacts(bridge, installed):
    lock = read_metadata(LOCK).get("obsidian", {})
    obsidian = None
    if isinstance(lock, dict) and isinstance(lock.get("assets"), list):
        name = f"Obsidian-{installed['obsidian']}.AppImage"
        obsidian = next((item.get("digest") for item in lock["assets"]
                         if isinstance(item, dict) and item.get("name") == name), None)
    pins = read_metadata(PUBLISHED_PINS).get("components", {})
    bridge_files = ()
    if bridge:
        try:
            bridge_files = tuple(sha_file(bridge / file) for file in BRIDGE_FILES)
        except OSError:
            pass
    return {
        "obsidian": sha256(obsidian.removeprefix("sha256:")) if isinstance(obsidian, str) else None,
        "bridge": bridge_files if bridge_files and all(bridge_files) else None,
        "weaver": published_artifact(pins, "weaver", installed["weaver"]),
    }


def selected_version(component, installed, artifacts, candidate):
    for name in COMPONENTS:
        expected = candidate.versions.get(name)
        if not version(installed[name]) or not version(expected):
            return None
        if name == component:
            if version(expected) <= version(installed[name]):
                return None
        elif (expected != installed[name] or not artifacts.get(name)
              or artifacts[name] != candidate.artifacts.get(name)):
            return None
    return candidate.versions[component]


class ComponentUpdates:
    def __init__(self, updates, artifacts, weaver, kernel):
        self.updates, self.artifacts, self.weaver = updates, artifacts, weaver
        self.kernel = kernel

    def inventory(self):
        return {name: {"installed_version": value} for name, value in
                installed_components(self.artifacts, self.weaver).items()}

    def candidate(self, repository=None):
        approved = self.updates.discover()
        release = approved["available_version"]
        if not (approved["compatible"] and approved["update_available"] and version(release)):
            return None
        if repository is None:
            repository = self.kernel.github_repository("mastermind")
        manifest, manifest_sha256 = release_json(
            f"https://github.com/{repository}/releases/download/mastermind-v{release}/mastermind-release.json",
            hosts=ASSET_HOSTS, limit=2 * 1024**2,
        )
        group = manifest.get("mastermind", {}) if isinstance(manifest, dict) else {}
        if (not isinstance(group, dict) or group.get("profile") != "mastermind.components.v1"
                or manifest.get("service") != "mastermind" or manifest.get("version") != release):
            raise ValueError("Unexpected Mastermind release identity")
        versions = {name: group.get(name + "_version") for name in COMPONENTS}
        pins = group.get("embedded", {})
        artifacts = {name: published_artifact(pins, name, versions[name]) for name in ("bridge", "weaver")}
        artifacts["obsidian"] = sha256(group.get("obsidian_appimage_sha256"))
        return ComponentRelease(release, versions, artifacts, manifest_sha256)

    def check(self, component=None):
        if component is not None and component not in COMPONENTS:
            raise DomainError("COMPONENT_UNKNOWN", "Unknown component.", 422)
        names = COMPONENTS if component is None else (component,)
        installed = installed_components(self.artifacts, self.weaver)
        latest = dict.fromkeys(names)
        if "obsidian" in names:
            try:
                obsidian, _ = release_json(f"https://api.github.com/repos/{OBSIDIAN}/releases/latest")
                latest["obsidian"] = published_version(obsidian, "v")
            except (httpx.HTTPError, ValueError):
                pass
        modules = [name for name in names if name != "obsidian"]
        repository = None
        register_error = None
        if modules:
            try:
                repository = self.kernel.github_repository("mastermind")
                latest.update(published_modules(repository, modules))
            except DomainError as error:
                if component is not None:
                    raise
                register_error = str(error)
            except (httpx.HTTPError, ValueError):
                pass
        connected = False
        candidate = None
        if register_error is None:
            try:
                candidate = self.candidate(repository)
                connected = True
            except (httpx.HTTPError, ValueError, DomainError):
                pass
        artifacts = installed_artifacts(self.artifacts, installed) if candidate else {}
        rows = {}
        for name in names:
            install = selected_version(name, installed, artifacts, candidate) if candidate else None
            available = latest[name] if version(installed[name]) and version(latest[name]) > version(installed[name]) else None
            rows[name] = {
                "installed_version": installed[name], "latest_version": latest[name],
                "available_update": available, "install_version": install,
                "release_version": candidate.version if install else None,
            }
            if register_error and name in modules:
                rows[name]["release_error"] = register_error
        return {"components": rows, "servitor_available": connected}

    def submit(self, component, target, release):
        if component not in COMPONENTS or not version(target) or not version(release):
            raise DomainError("COMPONENT_VERSION_INVALID", "Select a known component and exact versions.", 422)
        repository = self.kernel.github_repository("mastermind")
        try:
            candidate = self.candidate(repository)
        except (httpx.HTTPError, ValueError, DomainError):
            candidate = None
        installed = installed_components(self.artifacts, self.weaver)
        if (not candidate or candidate.version != release or
                selected_version(component, installed, installed_artifacts(self.artifacts, installed), candidate) != target):
            raise DomainError("COMPONENT_UPDATE_UNAVAILABLE",
                              "Check again for a compatible release updating only this component.", 409)
        return self.updates.submit(release, expected_manifest=candidate.manifest_sha256,
                                   component=component, component_version=target)

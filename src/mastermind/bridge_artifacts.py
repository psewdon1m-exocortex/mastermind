"""Install only release-owned Bridge files; opaque user plugins remain untouched."""
import json
import re

from .errors import DomainError
from .fs import atomic_json, atomic_write_under, open_under, resolve, sha_file


def bridge_version(artifacts):
    try:
        with open_under(artifacts, "manifest.json") as stream:
            manifest = json.loads(stream.read(4097))
        version = manifest["version"]
        if manifest.get("id") != "mastermind-bridge" or not isinstance(version, str) \
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("Invalid Bridge version")
        return version
    except (OSError, ValueError, TypeError, KeyError):
        raise DomainError("BRIDGE_INTEGRITY", "The bundled Bridge manifest is invalid.", 503) from None


def install_bridge_files(vault, artifacts):
    expected = json.loads((artifacts / "integrity.json").read_text("utf-8"))
    if set(expected) != {"main.js", "manifest.json", "styles.css"}:
        raise DomainError("BRIDGE_INTEGRITY", "Bridge artifact inventory is invalid.", 503)
    for name, digest in expected.items():
        source = artifacts / name
        if sha_file(source) != digest:
            raise DomainError("BRIDGE_INTEGRITY", "Bridge artifact failed integrity verification.", 503)
        relative = ".obsidian/plugins/mastermind-bridge/" + name
        destination = resolve(vault, relative, internal=True)
        if sha_file(destination) != digest:
            atomic_write_under(vault, relative, source.read_bytes(), internal=True)
    plugins = resolve(vault, ".obsidian/community-plugins.json", internal=True)
    enabled = json.loads(plugins.read_text("utf-8")) if plugins.exists() else []
    if not isinstance(enabled, list) or not all(isinstance(p, str) for p in enabled):
        raise DomainError("INVALID_CONFIG", "The native plugin list is invalid.", 503)
    if "mastermind-bridge" not in enabled:
        atomic_write_under(vault, ".obsidian/community-plugins.json",
                           json.dumps([*enabled, "mastermind-bridge"]).encode(), internal=True)
    app_config = resolve(vault, ".obsidian/app.json", internal=True)
    if not app_config.exists():
        atomic_json(app_config, {"alwaysUpdateLinks": True})

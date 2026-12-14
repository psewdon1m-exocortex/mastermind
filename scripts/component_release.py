"""Verify and finalize exact, stable GitHub assets for embedded modules."""
import hashlib
import json

from known_problems_gate import require

LIMIT = 32 * 1024 * 1024


def file_bytes(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= LIMIT,
            "Missing, linked or oversized artifact: " + path.name)
    return path.read_bytes()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def publish_assets(folder, revision, tag, github, *, title, notes):
    github.verify_tag(tag, revision)
    payload = {path.name: file_bytes(path) for path in folder.iterdir()}
    release = github.release(tag)
    if release is None:
        release = github.request("POST", "/releases", {
            "tag_name": tag, "target_commitish": revision, "name": title,
            "draft": True, "prerelease": False, "make_latest": "false", "body": notes,
        })
    require(release.get("tag_name") == tag and release.get("prerelease") is False
            and type(release.get("draft")) is bool and type(release.get("id")) is int,
            "Existing release has a different identity or is not stable")
    release_id = release["id"]

    def remote_assets():
        # Six assets fit on one page; an extra page would necessarily violate the inventory.
        assets = github.request("GET", f"/releases/{release_id}/assets?per_page=100")
        by_name = {asset["name"]: asset for asset in assets}
        require(len(by_name) == len(assets) and set(by_name) <= set(payload), "Unexpected remote release assets")
        for name, asset in by_name.items():
            require(asset.get("state") == "uploaded" and asset.get("size") == len(payload[name])
                    and asset.get("digest") == "sha256:" + sha(payload[name]),
                    "Remote artifact differs; replacement is forbidden: " + name)
        return by_name

    existing = remote_assets()
    require(release["draft"] or set(existing) == set(payload), "Published release is incomplete; refusing to modify it")
    for name in sorted(set(payload) - set(existing)):
        github.upload(release_id, folder / name)
    require(set(remote_assets()) == set(payload), "Remote release is incomplete")
    github.verify_tag(tag, revision)
    if release["draft"]:
        release = github.request("PATCH", f"/releases/{release_id}", {
            "draft": False, "prerelease": False, "make_latest": "false", "body": notes,
        })
        require(release.get("draft") is False and release.get("prerelease") is False,
                "GitHub did not finalize the component release")
    return {"status": "PASS", "tag": tag, "revision": revision, "assets": sorted(payload)}

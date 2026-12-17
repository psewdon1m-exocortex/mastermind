import gzip
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_api import api as api_fixture
from test_api import authenticate

from mastermind import scheme_editor

api = api_fixture
from mastermind.errors import DomainError


def release(key, number, content):
    artifact = gzip.compress(json.dumps({"script": content, "style": "body{}"}).encode())
    manifest = json.dumps({
        "format": "forge-scheme-web-v1", "version": number, "protocol": 1, "documentSchemas": [1],
        "releaseTag": f"scheme-v{number}", "sourceRevision": "1" * 40,
        "artifact": {"name": scheme_editor.ARCHIVE, "size": len(artifact), "sha256": hashlib.sha256(artifact).hexdigest()},
    }).encode()
    return {scheme_editor.MANIFEST: manifest, scheme_editor.SIGNATURE: key.sign(scheme_editor.DOMAIN + manifest),
            scheme_editor.ARCHIVE: artifact}


def test_scheme_state_survives_reopen_and_rollback(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    base = tmp_path / "baseline"
    base.mkdir()
    (base / scheme_editor.KEY).write_text(key.public_key().public_bytes_raw().hex())
    for name, data in release(key, "0.0.3", "globalThis.scheme = 3;").items():
        (base / name).write_bytes(data)
    updates = release(key, "0.0.5", "globalThis.scheme = 5;")
    dig = scheme_editor.checksum(updates[scheme_editor.MANIFEST])
    repository = "registered-fixture/forge"

    def registered(name):
        assert name == "forge"
        return repository

    kernel = SimpleNamespace(github_repository=registered)

    def metadata(url, **options):
        assert repository in url
        entry = {"tag_name": "scheme-v0.0.5", "immutable": True, "draft": False, "prerelease": False}
        return ([entry] if "per_page=" in url else entry), ""

    monkeypatch.setattr(scheme_editor, "release_json", metadata)

    def asset(url, **options):
        assert url.startswith(f"https://github.com/{repository}/releases/download/scheme-v0.0.5/")
        return updates[url.rsplit("/", 1)[1]]

    monkeypatch.setattr(scheme_editor, "release_bytes", asset)
    root = tmp_path / "state"
    editor = scheme_editor.SchemeEditor(root, base, kernel=kernel)
    old = editor.status()["active"]
    assert not root.exists()
    assert editor.check()["update"] == {"version": "0.0.5", "manifest_sha256": dig}
    repository = "registered-fixture/moved-forge"
    with pytest.raises(DomainError, match="changed"):
        editor.install("0.0.5", "b" * 64)
    correct = updates[scheme_editor.ARCHIVE]
    updates[scheme_editor.ARCHIVE] = correct[:-1] + bytes([correct[-1] ^ 1])
    with pytest.raises(DomainError, match="failed verification"):
        editor.install("0.0.5", dig)
    assert editor.status()["active"] == old
    updates[scheme_editor.ARCHIVE] = correct
    assert editor.install("0.0.5", dig)["previous"] == old
    offline = SimpleNamespace(github_repository=lambda name: pytest.fail("Rollback contacted Kernel"))
    reopened = scheme_editor.SchemeEditor(root, base, kernel=offline)
    assert reopened.editor()["script"] == "globalThis.scheme = 5;"
    monkeypatch.setattr(scheme_editor, "release_json", lambda *args, **kwargs: pytest.fail("Rollback contacted GitHub"))
    monkeypatch.setattr(scheme_editor, "release_bytes", lambda *args, **kwargs: pytest.fail("Rollback downloaded an asset"))
    assert reopened.rollback(old["manifest_sha256"])["active"] == old
    assert reopened.editor()["script"] == "globalThis.scheme = 3;"


def test_bundled_scheme_and_owner_boundary(api):
    client, service = api
    assert service.scheme_editor.editor()["version"] == "0.0.5"
    assert client.get("/internal/bridge/scheme/editor").status_code == 401
    assert client.get("/api/owner/scheme").status_code == 401
    assert client.post("/api/owner/scheme/update", json={}).status_code == 401
    authenticate(client)
    status = client.get("/api/owner/scheme").json()
    assert status["active"]["version"] == "0.0.5" and status["previous"] is None
    response = client.post("/api/owner/scheme/check", json={})
    assert response.status_code == 503 and response.json()["error"]["code"] == "KERNEL_NOT_CONFIGURED"
    assert client.post("/api/owner/scheme/rollback", json={"manifest_sha256": "1" * 64}).status_code == 409


def test_scheme_check_retries_timeout_and_keeps_last_verified_release(api, monkeypatch):
    client, service = api
    authenticate(client)
    requests = []
    failure = None
    entry = {"tag_name": "scheme-v0.0.5", "immutable": True, "draft": False, "prerelease": False}

    def metadata(url, **options):
        requests.append(url)
        if failure == "rate_limit":
            request = httpx.Request("GET", url)
            response = httpx.Response(403, request=request, headers={"x-ratelimit-remaining": "0"})
            response.raise_for_status()
        if failure == "timeout" or len(requests) == 1:
            raise httpx.ReadTimeout("forge fixture timeout")
        return [entry], ""

    monkeypatch.setattr(scheme_editor, "release_json", metadata)
    monkeypatch.setattr(scheme_editor, "sleep", lambda _: None)
    monkeypatch.setattr(service.kernel, "github_repository", lambda name: "register-fixture/forge")
    response = client.post("/api/owner/scheme/check", json={})
    assert response.status_code == 200
    assert len(requests) == 2
    verified = response.json()["last_check"]
    assert verified["version"] == "0.0.5"
    assert response.json()["update"] is None

    failure = "timeout"
    response = client.post("/api/owner/scheme/check", json={})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SCHEME_SOURCE_UNAVAILABLE"
    assert len(requests) == 4

    failure = "rate_limit"
    response = client.post("/api/owner/scheme/check", json={})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SCHEME_SOURCE_RATE_LIMITED"
    assert len(requests) == 5

    state = client.get("/api/owner/scheme").json()
    assert state["last_check"] == verified
    assert "update" not in state
    reopened = scheme_editor.SchemeEditor(service.scheme_editor.root, kernel=service.kernel)
    assert reopened.status()["last_check"] == verified

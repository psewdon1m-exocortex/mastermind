from types import SimpleNamespace

from test_api import api as api_fixture
from test_api import authenticate

from mastermind import component_updates

api = api_fixture

def test_component_release_checks_and_install_use_owner_boundary(api, monkeypatch):
    client, service = api
    route = "/api/owner/component-updates"
    for method, suffix in (("GET", ""), ("POST", "/check"), ("POST", "/bridge/check"), ("POST", "/install")):
        assert client.request(method, route + suffix).status_code == 401
    authenticate(client)
    installed = {"obsidian": "1.13.7", "bridge": "0.1.1", "weaver": "0.0.1"}
    manifest = "a" * 64
    artifacts = {"obsidian": "b" * 64, "bridge": ("c" * 64, "d" * 64, "e" * 64), "weaver": "f" * 64}
    candidate = component_updates.ComponentRelease(
        "0.1.1", {**installed, "bridge": "0.1.2"}, dict(artifacts), manifest,
    )
    monkeypatch.setattr(service.kernel, "github_repository", lambda component: "register-fixture/mastermind")
    monkeypatch.setattr(component_updates, "installed_artifacts", lambda *args: artifacts)
    monkeypatch.setattr(component_updates, "installed_components", lambda *args: installed)
    monkeypatch.setattr(component_updates, "published_modules", lambda repository, names: {"bridge": "0.1.3", "weaver": "0.0.1"})
    monkeypatch.setattr(component_updates, "release_json",
                        lambda *args: ({"tag_name": "v1.15.1", "draft": False, "prerelease": False}, None))
    monkeypatch.setattr(service.component_updates, "candidate", lambda repository=None: candidate)
    rows = client.post(route + "/check").json()["components"]
    assert rows["obsidian"]["latest_version"] == "1.15.1"
    assert rows["obsidian"]["install_version"] is None
    assert rows["bridge"] == {
        "installed_version": "0.1.1", "latest_version": "0.1.3",
        "available_update": "0.1.3", "install_version": "0.1.2", "release_version": "0.1.1",
    }

    submissions = []
    monkeypatch.setattr(service.updates, "submit",
                        lambda version, **extra: submissions.append((version, extra)) or {"phase": "PREPARING"})
    request = {"component": "bridge", "component_version": "0.1.2", "version": "0.1.1"}
    assert client.post(route + "/install", json={**request, "component_version": "0.1.3"}).status_code == 409
    assert client.post(route + "/install", json=request).status_code == 200
    assert submissions == [("0.1.1", {
        "expected_manifest": manifest, "component": "bridge", "component_version": "0.1.2",
    })]

    candidate.artifacts["weaver"] = "9" * 64
    assert client.post(route + "/install", json=request).status_code == 409
    after = client.post(route + "/bridge/check").json()["components"]["bridge"]
    assert after["available_update"] == "0.1.3" and after["install_version"] is None

    candidate.artifacts["weaver"] = artifacts["weaver"]
    candidate.versions["weaver"] = "0.0.2"
    assert client.post(route + "/install", json=request).status_code == 409
    assert len(submissions) == 1


def test_component_check_only_fetches_the_requested_source(api, monkeypatch):
    client, service = api
    authenticate(client)
    monkeypatch.setattr(service.component_updates, "candidate", lambda repository=None: None)
    calls = []
    keys = []
    registered = "register-fixture/mastermind"
    monkeypatch.setattr(service.kernel, "github_repository", lambda name: keys.append(name) or registered)

    def release(tag):
        return {"tag_name": tag, "draft": False, "prerelease": False}

    def lookup(url):
        calls.append(url)
        if "/obsidianmd/" in url:
            return release("v1.15.1"), None
        return [release("weaver-v0.0.2"), release("bridge-v0.1.3")], None

    monkeypatch.setattr(component_updates, "release_json", lookup)
    route = "/api/owner/component-updates"
    for name, version, repository in (
        ("obsidian", "1.15.1", component_updates.OBSIDIAN),
        ("weaver", "0.0.2", registered),
        ("bridge", "0.1.3", registered),
    ):
        calls.clear()
        keys.clear()
        response = client.post(f"{route}/{name}/check")
        assert response.status_code == 200
        rows = response.json()["components"]
        assert list(rows) == [name]
        assert rows[name]["latest_version"] == version
        assert len(calls) == 1 and f"/repos/{repository}/releases" in calls[0]
        assert keys == ([] if name == "obsidian" else ["mastermind"])

    calls.clear()
    assert client.post(f"{route}/unknown/check").status_code == 422
    assert calls == []


def test_mastermind_manifest_uses_register_and_missing_register_stops_discovery(api, monkeypatch):
    client, service = api
    authenticate(client)
    manifest_requests = []

    def release(url, **options):
        manifest_requests.append(url)
        return {"service": "mastermind", "version": "0.1.2", "mastermind": {
            "profile": "mastermind.components.v1",
        }}, "a" * 64

    monkeypatch.setattr(service.updates, "discover",
                        lambda: {"available_version": "0.1.2", "compatible": True, "update_available": True})
    monkeypatch.setattr(component_updates, "release_json", release)
    missing = client.post("/api/owner/component-updates/weaver/check", json={})
    assert missing.status_code == 503 and missing.json()["error"]["code"] == "KERNEL_NOT_CONFIGURED"
    assert manifest_requests == []
    monkeypatch.setattr(service.kernel, "github_repository", lambda component: "register-example/alternate")
    assert service.component_updates.candidate().version == "0.1.2"
    assert manifest_requests == [
        "https://github.com/register-example/alternate/releases/download/mastermind-v0.1.2/mastermind-release.json"
    ]


def test_installed_artifacts_include_the_actual_bridge_files(tmp_path, monkeypatch):
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    for name in component_updates.BRIDGE_FILES:
        (bridge / name).write_text(name, encoding="utf-8")
    monkeypatch.setattr(component_updates, "LOCK", tmp_path / "obsidian.json")
    monkeypatch.setattr(component_updates, "PUBLISHED_PINS", tmp_path / "pins.json")
    installed = {"obsidian": "1.13.7", "bridge": "0.1.1", "weaver": "0.0.1"}
    first = component_updates.installed_artifacts(bridge, installed)
    (bridge / "main.js").write_text("updated", encoding="utf-8")
    assert component_updates.installed_artifacts(bridge, installed)["bridge"] != first["bridge"]


def test_component_install_rejects_changed_preparation_before_backup(api, monkeypatch):
    _, service = api
    updates = service.updates
    prepare_calls = []

    def call(method, route, **kwargs):
        if route == "/v1/health":
            return {"service": "updater", "capabilities": ["mastermind.saved-copy.v2"]}
        assert route.endswith("/preparations")
        prepare_calls.append(kwargs["data"]["version"])
        return {"state": "COMPLETED", "version": "0.1.1", "id": "different",
                "manifest_sha256": "b" * 64}

    def unexpected_backup():
        raise AssertionError("A changed release must not start the backup")

    monkeypatch.setattr(updates.updater, "call", call)
    monkeypatch.setattr(service, "backup", SimpleNamespace(trust_key=unexpected_backup))
    submitted = updates.submit("0.1.1", expected_manifest="a" * 64, component="bridge", component_version="0.1.2")
    assert submitted["component"] == "bridge" and submitted["component_version"] == "0.1.2"
    updates.thread.join(5)
    assert prepare_calls == ["0.1.1"]
    assert updates.public()["phase"] == "FAILED"
    assert updates.public()["error"] == "COMPONENT_RELEASE_CHANGED"

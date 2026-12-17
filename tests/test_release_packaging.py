import hashlib
import importlib.util
import io
import json
import shutil
import socket
import sys
import tarfile
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]


def module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT/relative)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


@pytest.fixture
def release_tools():
    module("vault_unlock", "packaging/vault_unlock.py")
    return module("release_verify", "packaging/release_verify.py"), module("mastermind_installer", "packaging/install.py"), \
        module("mastermind_release_builder", "scripts/build_release.py")


def test_signed_release_download_retries_transient_cdn(release_tools, tmp_path, monkeypatch):
    verifier, _, _ = release_tools
    url = "https://github.com/example/mastermind/releases/download/mastermind-v0.1.0/mastermind-compose.tar.gz"
    payload = b"release archive"
    replies = iter([503, 502, payload])
    calls, sleeps = [], []

    def request(value, timeout):
        calls.append((value.full_url, timeout))
        reply = next(replies)
        if isinstance(reply, int):
            raise urllib.error.HTTPError(value.full_url, reply, "temporary CDN failure",
                                         {"Retry-After": "3"} if reply == 503 else {}, io.BytesIO())
        response = io.BytesIO(reply)
        response.headers = {"Content-Length": str(len(reply))}
        return response

    class Opener:
        open = staticmethod(request)

    monkeypatch.setattr(verifier.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr("time.sleep", sleeps.append)
    destination = tmp_path / "bundle.tar.gz"
    verifier.download(url, destination, len(payload))
    assert destination.read_bytes() == payload
    assert [address for address, _ in calls] == [url, url, url]
    assert all(0 < timeout <= 15 for _, timeout in calls)
    assert sleeps[0] == 3 and 1 <= sleeps[1] <= 1.5


def test_signed_release_download_retries_a_truncated_response(release_tools, tmp_path, monkeypatch):
    verifier, _, _ = release_tools
    url = "https://github.com/example/mastermind/releases/download/mastermind-v0.1.0/mastermind-compose.tar.gz"
    payload = b"complete bytes"
    destination = tmp_path / "bundle.tar.gz"
    responses = iter((payload[:5], payload))

    class Opener:
        def open(self, request, timeout):
            assert not destination.exists()
            response = io.BytesIO(next(responses))
            response.headers = {"Content-Length": str(len(payload))}
            return response

    sleeps = []
    monkeypatch.setattr(verifier.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr("time.sleep", sleeps.append)
    verifier.download(url, destination, len(payload))
    assert destination.read_bytes() == payload
    assert len(sleeps) == 1


@pytest.mark.parametrize(("status", "retry_after", "attempts"), [(404, None, 1), (503, "3600", 1), (503, "1", 4)])
def test_signed_release_download_stops_at_error_or_budget(release_tools, tmp_path, monkeypatch,
                                                        status, retry_after, attempts):
    verifier, _, _ = release_tools
    url = "https://github.com/example/mastermind/releases/download/mastermind-v0.1.0/mastermind-compose.tar.gz"
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, status, "provider response",
                                         {"Retry-After": retry_after} if retry_after else {}, io.BytesIO())

    monkeypatch.setattr(verifier.urllib.request, "build_opener", lambda *_: Opener())
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    destination = tmp_path / "bundle.tar.gz"
    with pytest.raises(ValueError, match=fr"github[.]com/.+HTTP {status}"):
        verifier.download(url, destination, 100)
    assert calls == [url] * attempts
    assert len(sleeps) == attempts - 1
    assert not destination.exists()


@pytest.fixture
def signed_release(tmp_path, release_tools):
    _, _, builder = release_tools
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    private, public, manifest = tmp_path/"private.pem", tmp_path/"public.pem", tmp_path/"manifest.json"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    image = "ghcr.io/qualification/mastermind/core@sha256:"+"a"*64
    value = {"schema_version": 1, "service": "mastermind", "version": "0.0.1",
        "image": {"reference": image.split("@")[0], "digest": "sha256:"+"a"*64},
        "compose_bundle": {"sha256": "b"*64}, "database_schema": 1, "minimum_updater_version": "0.4.7", "files": {"compose.production.yaml": "e"*64},
        "mastermind": {"profile": "mastermind.components.v1", "platform": "linux/amd64", "source_sha": "d"*40,
            "bridge_version": "0.0.1", "model_sha256": "c"*64, "health_profile": "mastermind.functional.v1",
            "obsidian_version": "1.13.7", "minimum_source_schema": 1, "maximum_source_schema": 1, "saved_copy_protocol": 2,
            "components": {name: image for name in ("core", "runtime", "worker")},
            "dependencies": {name: "0.0.1" for name in ("kernel", "volt", "saturn", "chronos", "neptune", "updater")}}}
    manifest.write_text(json.dumps(value))
    builder.sign(manifest, private)
    return manifest, manifest.with_name(manifest.name+".sig.json"), public, private


@pytest.mark.parametrize("status,exit_code", [("READY", 0), ("NOT_READY", 1)])
def test_installer_doctor_preserves_diagnostic_and_failure_status(release_tools, monkeypatch, capsys, status, exit_code):
    _, installer, _ = release_tools
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(installer.sys, "argv", ["mastermind-install", "doctor"])
    diagnostic = {"status": status, "dependencies": {"neptune": {"status": "FAIL", "code": "NEPTUNE_INCOMPATIBLE"}}}

    def command(args, **kwargs):
        assert args == ["docker", "exec", "mastermind-core-1", "mastermind", "doctor"]
        assert kwargs["accepted_codes"] == (0, 1)
        return json.dumps(diagnostic) + "\n"

    monkeypatch.setattr(installer, "run", command)
    assert installer.main() == exit_code
    assert json.loads(capsys.readouterr().out) == diagnostic


def test_installer_sends_the_servitor_local_host_header(release_tools, monkeypatch):
    _, installer, _ = release_tools
    token = "a" * 43
    path = "/v1/jobs/spool-fixture"
    observed = []

    class LocalHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            actual = (self.path, self.headers.get("Host"), self.headers.get("X-Servitor-Token"))
            observed.append(actual)
            status = 200 if actual == (path, "updater.local", token) else 400
            payload = b'{"id": "spool-fixture"}'
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with HTTPServer(("127.0.0.1", 0), LocalHandler) as server:
        server.timeout = 3
        worker = Thread(target=server.handle_request)

        def connect(connection):
            connection.sock = socket.create_connection(server.server_address, timeout=3)

        # Change only the socket connection so the real HTTP client writes the headers.
        monkeypatch.setattr(installer.ServitorConnection, "connect", connect)
        worker.start()
        try:
            assert installer.servitor_request(token, "GET", path, 200) == {"id": "spool-fixture"}
        finally:
            worker.join(timeout=5)
    assert observed == [(path, "updater.local", token)]


@pytest.mark.parametrize("mode", ["valid", "wrong", "short", "extra", "foreign", "uncertain"])
def test_installer_recovers_only_the_interrupted_head_and_original_zip(release_tools, monkeypatch, tmp_path, mode):
    _, installer, _ = release_tools
    token = "a" * 43
    credential = tmp_path / "secrets/core/updater_token"
    credential.parent.mkdir(parents=True)
    credential.write_text(token, encoding="ascii")
    archive = b"PK-original-saved-copy"
    digest = hashlib.sha256(archive).hexdigest()
    job_id, request_id, spool_id = "spool-fixture", "b" * 32, "c" * 32
    parent = "/v1/heads/mastermind/backup-spools"
    spool = parent + "/" + spool_id
    uploaded = b""
    requests = []
    original = tmp_path / "original.zip"
    original.write_bytes({
        "wrong": b"XX" + archive[2:], "short": archive[:-1], "extra": archive + b"X",
    }.get(mode, archive))

    def request(provided, method, route, expected, *, document=None, stream=None, size=None):
        nonlocal uploaded
        assert provided == token
        requests.append((method, route, expected))
        if route == "/v1/jobs/" + job_id:
            return {"id": job_id, "request_id": request_id, "head_id": "other" if mode == "foreign" else "mastermind",
                    "service": "mastermind", "state": "ROLLBACK_FAILED", "backup_sha256": digest,
                    "mutation_started": True, "rollback_available": True, "backup_filename": "mastermind-backup.zip"}
        if route == parent:
            assert document == {"request_id": request_id, "filename": "mastermind-backup.zip",
                                "size": len(archive), "sha256": digest}
            return {"spool_id": spool_id}
        if route == spool + "/content":
            assert size == len(archive)
            uploaded = b"".join(stream)
            return None
        if route == spool + "/seal":
            return {"state": "SEALED", "size": len(uploaded), "sha256": hashlib.sha256(uploaded).hexdigest()}
        if route == "/v2/jobs/" + job_id + "/rollback-saved-spool":
            assert document == {"spool_id": spool_id, "operator_saved": True}
            if mode == "uncertain":
                raise ValueError("Synthetic lost acknowledgement")
            return {"id": job_id, "request_id": request_id, "state": "ROLLING_BACK"}
        assert (method, route, expected) == ("DELETE", spool, 204)
        return None

    monkeypatch.setattr(installer, "servitor_request", request)
    monkeypatch.setattr(installer.select, "select", lambda readers, *_: (readers, [], []))
    with original.open("rb") as source:
        if mode == "valid":
            assert installer.recover(tmp_path, job_id, len(archive), source) == {
                "job_id": job_id, "request_id": request_id, "state": "ROLLING_BACK", "sha256": digest,
            }
            assert uploaded == archive
        else:
            errors = {"wrong": "original saved ZIP", "short": "before the declared size", "extra": "exceeds the declared size",
                      "foreign": "does not accept", "uncertain": "Inspect the same job"}
            with pytest.raises(ValueError, match=errors[mode]):
                installer.recover(tmp_path, job_id, len(archive), source)

    path = "/v2/jobs/" + job_id + "/rollback-saved-spool"
    assert sum(route == path for _, route, _ in requests) == int(mode in ("valid", "uncertain"))
    if mode == "foreign":
        assert len(requests) == 1
    assert (("DELETE", spool, 204) in requests) == (mode not in ("valid", "foreign"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux installer subprocess boundary")
def test_installer_names_failed_operation_without_printing_arguments_or_output(release_tools, capsys):
    _, installer, _ = release_tools
    command = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(7)", "fixture-private"]
    with pytest.raises(ValueError, match=r"Host command failed: install signed Servitor Backup \(exit 7\)") as error:
        installer.run(command, operation="install signed Servitor Backup")
    assert "fixture-private" not in str(error.value)
    assert not capsys.readouterr().out


@pytest.mark.parametrize(("fatal", "code"), [
    (b"GitHub release returned HTTP 503", "WYVERN_RELEASE_HTTP_503"),
    (b'Get "https://api.github.com/repos/psewdon1m-exocortex/wyvern/releases/tags/wyvern-v0.0.13": fixture-private',
     "WYVERN_RELEASE_TRANSPORT"),
    (b"Wyvern docker operation failed", "WYVERN_DOCKER_FAILED"),
    (b"Verified image does not report the selected Wyvern identity", "WYVERN_IMAGE_IDENTITY"),
    (b"release signature verification failed", "WYVERN_RELEASE_TRUST"),
    (b"GitHub release returned HTTP 503 fixture-private", "WYVERN_ERROR_UNCLASSIFIED"),
    (b"", "WYVERN_ERROR_UNCLASSIFIED"),
])
def test_installer_wyvern_failure_only_releases_fixed_diagnostics(release_tools, fatal, code):
    _, installer, _ = release_tools
    output = b"fixture-private\n" + fatal + b"\n"
    assert installer.wyvern_failure(bytearray(output)) == code


@pytest.mark.skipif(sys.platform != "linux", reason="Linux installer subprocess boundary")
def test_installer_wyvern_failure_preserves_exit_status_and_redacts_process_output(release_tools, capsys):
    _, installer, _ = release_tools
    command = [sys.executable, "-c",
               "import sys; print(sys.argv[1], flush=True); print('GitHub release returned HTTP 403', file=sys.stderr); sys.exit(1)",
               "fixture-private"]
    with pytest.raises(ValueError, match=r"\(exit 1; WYVERN_RELEASE_HTTP_403\)$") as error:
        installer.run(command, operation="configure the signed Wyvern link", failure_detail=installer.wyvern_failure)
    assert "fixture-private" not in str(error.value)
    assert capsys.readouterr() == ("", "")


@pytest.mark.skipif(not shutil.which("openssl"), reason="OpenSSL is required on the Linux deployment host")
def test_release_authentication_exact_bytes_key_role_and_version(signed_release, release_tools):
    verifier, _, builder = release_tools
    manifest, envelope, public, private = signed_release
    original = manifest.read_bytes()
    assert verifier.verify(manifest, envelope, public, "0.0.1")["service"] == "mastermind"
    with pytest.raises(ValueError, match="identity"):
        verifier.verify(manifest, envelope, public, "0.0.2")
    manifest.write_bytes(original+b" ")
    with pytest.raises(ValueError, match="signature verification"):
        verifier.verify(manifest, envelope, public)
    value = json.loads(original)
    value["service"] = "saturn"
    manifest.write_text(json.dumps(value))
    builder.sign(manifest, private)
    with pytest.raises(ValueError, match="identity"):
        verifier.verify(manifest, envelope, public)
    public.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=3072).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    with pytest.raises(ValueError, match="signer"):
        verifier.verify(manifest, envelope, public)


@pytest.mark.parametrize("names", [["../escape"], ["/absolute"], ["a\\b"], ["a", "A"], ["file", "file/child"], ["Dir/a", "dir/b"]])
def test_release_bundle_rejects_unsafe_paths_before_writing(tmp_path, release_tools, names):
    verifier, _, _ = release_tools
    archive, destination = tmp_path/"bundle.tar.gz", tmp_path/"out"
    destination.mkdir()
    with tarfile.open(archive, "w:gz") as output:
        for name in names:
            entry = tarfile.TarInfo(name)
            entry.size = 1
            output.addfile(entry, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        verifier.extract(archive, destination)
    assert list(destination.iterdir()) == []


def test_release_bundle_rejects_links_and_removes_special_modes(tmp_path, release_tools):
    verifier, _, _ = release_tools
    archive, destination = tmp_path/"bundle.tar.gz", tmp_path/"out"
    destination.mkdir()
    with tarfile.open(archive, "w:gz") as output:
        entry = tarfile.TarInfo("alias")
        entry.type, entry.linkname = tarfile.SYMTYPE, "/etc/shadow"
        output.addfile(entry)
    with pytest.raises(ValueError, match="Unsafe"):
        verifier.extract(archive, destination)
    with tarfile.open(archive, "w:gz") as output:
        entry = tarfile.TarInfo("bin/start.sh")
        entry.mode, entry.size = 0o6777, 1
        output.addfile(entry, io.BytesIO(b"x"))
    verifier.extract(archive, destination)
    if sys.platform == "linux":
        assert (destination/"bin/start.sh").stat().st_mode & 0o7777 == 0o755


def test_production_compose_enforces_principals_and_loopback(tmp_path, release_tools):
    import copy

    import yaml
    _, installer, _ = release_tools
    source = yaml.safe_load((ROOT/"compose.production.yaml").read_text())
    images = {name: "test/"+name+"@sha256:"+"a"*64 for name in source["services"]}
    rendered = {"name": "mastermind", "services": {}}
    for name, service in source["services"].items():
        value = copy.deepcopy(service)
        value["image"] = images[name]
        value["volumes"] = []
        for raw in service["volumes"]:
            path, target, *readonly = raw.split(":")
            value["volumes"].append({"type": "bind" if path.startswith((".", "/")) else "volume",
                "source": str(tmp_path/path) if path.startswith(".") else path, "target": target, "read_only": readonly == ["ro"]})
        if name == "core":
            value["ports"] = [{"host_ip": "127.0.0.1", "target": 18390, "published": "18390"}]
        rendered["services"][name] = value
    installer.validate_profile(rendered, images, tmp_path)
    for change in (
        lambda v: v["services"]["worker"].update(privileged=True),
        lambda v: v["services"]["runtime"]["volumes"][0].update(source="core-data"),
        lambda v: v["services"]["worker"]["volumes"][1].update(source=str(tmp_path/"secrets/core")),
        lambda v: v["services"]["core"]["ports"][0].update(host_ip="0.0.0.0"),
        lambda v: v["services"]["core"]["volumes"][0].update(target="/etc"),
        lambda v: v["services"]["core"].update(security_opt=[]),
        lambda v: v["services"]["worker"]["volumes"].pop(),
        lambda v: v["services"]["worker"]["volumes"].append(v["services"]["worker"]["volumes"][1]),
    ):
        candidate = copy.deepcopy(rendered)
        change(candidate)
        with pytest.raises(ValueError):
            installer.validate_profile(candidate, images, tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux listener ownership preflight")
@pytest.mark.parametrize("owner", ("native", "foreign-compose", "current-compose", "current-compose-with-native-conflict"))
def test_host_port_preflight_checks_the_live_listener(tmp_path, release_tools, monkeypatch, owner):
    import socket

    _, installer, _ = release_tools
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        rendered = {"name": "mastermind", "services": {"core": {"ports": [
            {"host_ip": "127.0.0.1", "published": str(port), "target": 18390},
        ]}}}

        def run(args, **kwargs):
            if args[:2] == ["docker", "ps"]:
                assert args == ["docker", "ps", "--quiet"]
                return "" if owner == "native" else "compose-container\n"
            if args[:2] == ["docker", "inspect"]:
                target = "18390/tcp" if owner.startswith("current-compose") else "4000/tcp"
                ports = {target: [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
                service = "core" if owner.startswith("current-compose") else "another"
                return "\t".join(map(json.dumps, (ports, "mastermind", service, str(tmp_path))))
            assert args[0] == "ss"
            process = "docker-proxy" if owner == "current-compose" else "python3"
            return f'LISTEN 0 4096 127.0.0.1:{port} 0.0.0.0:* users:(("{process}",pid=123,fd=4))'

        monkeypatch.setattr(installer, "run", run)
        if owner == "current-compose":
            installer.validate_host_binding(rendered, tmp_path)
        else:
            with pytest.raises(ValueError, match=rf"[Hh]ost port 127\.0\.0\.1:{port}"):
                installer.validate_host_binding(rendered, tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX umask qualification")
def test_preparation_enforces_directory_and_file_modes_under_restrictive_umask(tmp_path, release_tools, monkeypatch):
    import os
    _, installer, _ = release_tools
    # The non-root test container exercises real umask/stat; only host UID/GID
    # ownership assignment is left to the separate real Linux installation.
    monkeypatch.setattr(installer.os, "chown", lambda *_: None)
    (tmp_path/"mastermind-release.json").write_text(json.dumps({"version": "0.0.1", "mastermind": {
        "components": {name: name+"@sha256:"+"a"*64 for name in ("core", "runtime", "worker")}}}))
    previous = os.umask(0o077)
    try:
        installer.prepare(tmp_path)
    finally:
        os.umask(previous)
    assert (tmp_path/".env").stat().st_mode & 0o777 == 0o600
    lines = dict(line.split("=", 1) for line in (tmp_path/".env").read_text().splitlines() if "=" in line)
    assert {lines[field] for field in ("UPDATER_SOCKET_GID", "NEPTUNE_SOCKET_GID", "GRYPHON_SOCKET_GID")} == {
        "10001", "10002", "10003",
    }
    assert lines["MASTERMIND_ACCESS_KEY"] == lines["MASTERMIND_ACCESS_KEY_FILE"] == ""
    assert not (tmp_path/"secrets/core/bootstrap_access_key").exists()
    for name in ("core", "runtime", "worker"):
        folder = tmp_path/"secrets"/name
        assert folder.stat().st_mode & 0o777 == 0o750
        assert all(path.stat().st_mode & 0o777 == 0o640 for path in folder.iterdir())
    assert (tmp_path/"secrets/core/worker_token").read_bytes() == (tmp_path/"secrets/worker/worker_token").read_bytes()
    assert not (tmp_path/"secrets/worker/bootstrap_access_key").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX installer credential file handling")
def test_owner_key_is_required_and_compares_exactly_on_reinstall(tmp_path, release_tools):
    _, installer, _ = release_tools
    destination = tmp_path / "bootstrap_access_key"
    with pytest.raises(ValueError, match="Set the owner Access Key"):
        installer.owner_bootstrap_key({}, destination)

    key = "  İ $literal " + chr(0x27) + chr(0x2028) + chr(0x22) + "  "
    config = {"MASTERMIND_ACCESS_KEY": key}
    assert installer.owner_bootstrap_key(config, destination) == key.encode("utf-8")
    destination.write_bytes(key.encode("utf-8"))
    assert installer.owner_bootstrap_key({}, destination) is None
    assert installer.owner_bootstrap_key(config, destination) is None
    with pytest.raises(ValueError, match="Rotate the existing"):
        installer.owner_bootstrap_key({"MASTERMIND_ACCESS_KEY": key.strip()}, destination)

    path = tmp_path / ".env"
    path.write_text("KERNEL_URL=https://kernel.example.test\nMASTERMIND_ACCESS_KEY=" + key + "\n",
                    encoding="utf-8")
    installer.update_env(path, {"MASTERMIND_ACCESS_KEY": ""})
    assert path.read_bytes() == b"KERNEL_URL=https://kernel.example.test\nMASTERMIND_ACCESS_KEY=\n"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux installer process supervision")
def test_host_command_output_and_inherited_pipe_have_hard_bounds(release_tools):
    import time
    _, installer, _ = release_tools
    with pytest.raises(ValueError, match="output limit"):
        installer.run([sys.executable, "-c", "import os; os.write(1,b'x'*2000000)"], timeout=5)
    started = time.monotonic()
    with pytest.raises(ValueError, match="deadline"):
        installer.run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.2)
    assert time.monotonic()-started < 3
    assert installer.run([sys.executable, "-c", "print('ready')"], capture=True) == "ready\n"

"""Run the released Saturn stack with the official disposable SFTP fixture."""
import hashlib
import ipaddress
import json
import re
import secrets
import shutil
import ssl
import subprocess
from contextlib import contextmanager
from pathlib import Path

import httpx
from hosted_install_producers import PROXY_IMAGE, checked, client, domain, fresh
from hosted_signed_bootstrap import HOST, NETWORK, run

PROJECT = "mastermind-qualification-saturn"
DOMAIN = domain("saturn")
SFTP = "atmoz/sftp:alpine@sha256:81fa92512bf8ead4849f33c1c153907b86d32d77704d1c62a9c70b4316ae9e50"


def prepare_fixture(folder):
    isolated = folder / "fixture"
    isolated.mkdir(mode=0o700)
    (isolated / ".exocortex-isolation.json").write_text(json.dumps({
        "namespace": PROJECT, "schema": "exocortex.local-isolation.v1",
    }), encoding="ascii")
    script = (
        "const {prepareDevelopmentEnvironment: prepare}=await import(process.argv[1]);"
        "const result=await prepare({isolatedRoot:process.argv[2],runtimeNamespace:process.argv[3]});"
        "process.stdout.write(result.hostFingerprint);"
    )
    output = run("node", "--input-type=module", "-e", script, (folder / "prepare-dev.mjs").as_uri(),
                 str(isolated), PROJECT, timeout=45).strip()
    if not output.startswith("SHA256:"):
        raise ValueError("Saturn SFTP fixture did not report an SSH host fingerprint")
    secret_root = folder / "private"
    secret_root.mkdir(mode=0o700)
    source = isolated / "preparation-secrets"
    sftp = isolated / "preparation/sftp"
    mapping = {"database_password": "dev-postgres-password", "owner_access_key": "dev-owner-bootstrap-token",
               **{f"{name}_pepper": f"dev-{name}-pepper"
                  for name in ("auth", "drop", "share", "device", "backup", "laboratory")},
               "gryphon_service_token": "dev-gryphon-service-token"}
    for name, filename in mapping.items():
        shutil.copyfile(source / filename, secret_root / name)
    shutil.copyfile(sftp / "dev_client_ed25519", secret_root / "storage_private_key")
    for name in ("backup-control", "backup-export"):
        (secret_root / name).write_text(fresh(), encoding="ascii")
    for role in ("updater", "backup", "gryphon"):
        (isolated / role).mkdir()
    return isolated, secret_root, sftp, output


def launch_sftp(folder, sftp):
    name = PROJECT + "-sftp"
    volume = name + "-store"
    run("docker", "volume", "create", volume)
    # Docker creates the mount point before the SFTP entrypoint provisions the user.
    # The official development fixture authenticates as vault (1001:1001).
    mount = f"type=volume,source={volume},target=/gateway"
    run("docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--cap-add", "CHOWN",
        "--security-opt", "no-new-privileges:true", "--mount", mount, "--entrypoint", "chown",
        PROXY_IMAGE, "1001:1001", "/gateway", timeout=45)
    run("docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--user", "1001:1001",
        "--security-opt", "no-new-privileges:true", "--mount", mount, "--entrypoint", "sh",
        PROXY_IMAGE, "-ec", "mkdir /gateway/qualification-write && rmdir /gateway/qualification-write", timeout=45)
    files = {
        sftp / "users.conf": "/etc/sftp/users.conf",
        sftp / "ssh_host_ed25519_key": "/hostkeys/ssh_host_ed25519_key",
        sftp / "dev_client_ed25519.pub": "/home/vault/.ssh/keys/dev_client_ed25519.pub",
        folder / "sftp-entrypoint.sh": "/bootstrap/sftp-entrypoint.sh",
    }
    run("docker", "run", "-d", "--name", name, "--network", NETWORK,
        "--security-opt", "no-new-privileges:true",
        *(arg for src, dst in files.items() for arg in
          ("--mount", f"type=bind,source={src},target={dst},readonly")),
        "--mount", f"type=volume,source={volume},target=/home/vault/gateway",
        "--entrypoint", "/bin/sh", SFTP, "/bootstrap/sftp-entrypoint.sh", timeout=240)
    return name


def launch_saturn_gateway(folder):
    cert, key = folder / "saturn.crt", folder / "saturn.key"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=" + DOMAIN, "-addext", "subjectAltName=DNS:" + DOMAIN + ",IP:127.0.0.1",
        "-addext", "basicConstraints=critical,CA:TRUE", "-keyout", str(key), "-out", str(cert))
    key.chmod(0o600)
    proxy = folder / "nginx.conf"
    proxy.write_text(
        "events {}\n"
        "http { access_log off; resolver 127.0.0.11 ipv6=off valid=10s;\n"
        f"server {{ listen 443 ssl; server_name {DOMAIN};"
        "ssl_certificate /fixture/saturn.crt; ssl_certificate_key /fixture/saturn.key;\n"
        "client_max_body_size 2g; proxy_buffering off; proxy_request_buffering off;\n"
        f"location / {{ set $backend http://{PROJECT}-api-1:3000; proxy_pass $backend;"
        "proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto https;"
        "proxy_set_header X-Forwarded-For $remote_addr; } } }\n",
        encoding="ascii",
    )
    name = PROJECT + "-tls"
    run("docker", "run", "-d", "--name", name, "--network", NETWORK,
        "--network-alias", DOMAIN, "-p", "127.0.0.1:18782:443",
        *(arg for path in (cert, key, proxy) for arg in
          ("--mount", f"type=bind,source={path},target=/fixture/{path.name},readonly")),
        "--entrypoint", "nginx", PROXY_IMAGE, "-g", "daemon off;", "-c", "/fixture/nginx.conf", timeout=240)
    template = '{{(index .NetworkSettings.Networks "' + NETWORK + '").IPAddress}}'
    address = run("docker", "inspect", "--format", template, name).strip()
    if ipaddress.ip_address(address) not in ipaddress.ip_network("172.31.0.0/24"):
        raise ValueError("Saturn TLS gateway is outside the isolated qualification network")
    return cert, address


def configure_saturn_register(producer_ca, credentials, token):
    public = {"services.saturn.sni": DOMAIN, "services.saturn.port": "443",
              "services.saturn.paths.sync": "/api/v1/sync", "services.saturn.paths.sync_preferences": "/api/v1/sync/preferences",
              "services.saturn.paths.backup_ingest": "/api/v1/backups"}
    with client("kernel", producer_ca) as kernel, client("volt", producer_ca) as volt:
        checked(kernel.post("/api/auth/login", json={"access_key": credentials["kernel-owner"]}), 200)
        checked(volt.post("/api/v1/session", json={"access_key": credentials["volt-owner"]}), 200, 201)
        entry = checked(volt.post("/api/v1/entries", json={"title": "Disposable Saturn deployment settings",
                        "fields": [{"key": f"value_{index}", "value": value, "visibility": "plain"}
                                   for index, value in enumerate(public.values(), 1)]}), 201)
        checked(kernel.put("/api/register/entries", json={"entries": [
            {"key": key, "value": f"volt://{entry['id']}/{index}", "description": "Disposable Saturn fixture"}
            for index, key in enumerate(public, 1)]}), 200)
        current = checked(kernel.get("/api/machine-principals"), 200)["principals"]
        for name, scopes in (("saturn-machine", list(public)),
                             *[(row["id"], sorted(set(row["allowed_keys"]) | set(public)))
                               for row in current if row["id"] in {"mastermind-machine", "servitor-machine"}]):
            identity = token if name == "saturn-machine" else credentials[name]
            checked(kernel.put("/api/machine-principals/" + name, json={
                "token_sha256": hashlib.sha256(identity.encode()).hexdigest(), "enabled": True, "allowed_keys": scopes,
            }), 200)


def launch_saturn(folder, release, producer_ca, credentials):
    isolated, private, sftp, fingerprint = prepare_fixture(folder)
    archive_endpoint = launch_sftp(folder, sftp)
    cert, address = launch_saturn_gateway(folder)
    token = secrets.token_urlsafe(32)
    configure_saturn_register(producer_ca, credentials, token)
    values = dict(line.split("=", 1) for line in (folder / ".env.production.example").read_text().splitlines()
                  if line and not line.startswith("#"))
    values.update({
        "VAULT_DOMAIN": DOMAIN, "PUBLIC_ORIGIN": "https://" + DOMAIN, "OWNER_ACCESS_KEY": "",
        "KERNEL_URL": "https://" + domain("kernel"), "KERNEL_SERVICE_TOKEN": token,
        "STORAGE_HOST": archive_endpoint, "STORAGE_USER": "vault", "STORAGE_ROOT": "gateway",
        "STORAGE_HOST_FINGERPRINT": fingerprint, "VAULT_RELEASE_VERSION": release["version"],
        "VAULT_APP_IMAGE": release["api_image"], "VAULT_WEB_IMAGE": release["web_image"],
        "VAULT_SECRET_ROOT": str(private), "VAULT_RUNTIME_ENV_FILE": str(folder / "runtime.env"),
        "SATURN_API_BIND_PORT": "18783", "SATURN_WEB_BIND_PORT": "18784", "API_TRUSTED_PROXIES": address,
        "UPDATER_SOCKET_DIR": str(isolated / "updater"), "UPDATER_SOCKET_GID": "10002",
        "UPDATER_CONTROL_TOKEN": fresh(), "NEPTUNE_SOCKET_DIR": str(isolated / "backup"),
        "NEPTUNE_SOCKET_GID": "10003", "GRYPHON_SOCKET_DIR": str(isolated / "gryphon"), "GRYPHON_CLIENTS_GID": "10004",
        "GRYPHON_SERVICE_TOKEN_HOST_FILE": str(private / "gryphon_service_token"),
        "NEPTUNE_CONTROL_TOKEN_HOST_FILE": str(private / "backup-control"),
        "NEPTUNE_EXPORT_TOKEN_HOST_FILE": str(private / "backup-export"), "NODE_EXTRA_CA_CERTS": "/fixture/kernel-ca.crt",
    })
    for name, override in ((".env", {}), ("runtime.env", {"KERNEL_SERVICE_TOKEN": ""})):
        env = folder / name
        env.write_text("".join(f"{key}={value}\n" for key, value in {**values, **override}.items()), encoding="ascii")
        env.chmod(0o600)
    mount = {"type": "bind", "source": str(producer_ca), "target": "/fixture/kernel-ca.crt", "read_only": True}
    fixture_scope = {"volumes": [mount], "networks": {"exocortex-services": {}}}
    override = {"services": {role: fixture_scope for role in ("api", "worker", "migrate")},
                "networks": {"exocortex-services": {"external": True, "name": NETWORK}}}
    configuration = folder / "fixture.compose.json"
    configuration.write_text(json.dumps(override, indent=2) + "\n", encoding="utf-8")
    command = ("docker", "compose", "--project-name", PROJECT, "--project-directory", str(folder),
               "--env-file", str(folder / ".env"), "-f", str(folder / "compose.production.yaml"), "-f", str(configuration))
    run(*command, "config", "--quiet")
    try:
        run(*command, "up", "-d", "--wait", "--wait-timeout", "200", "api", timeout=360)
    except subprocess.CalledProcessError:
        subprocess.run([*command, "ps", "-a"], check=False, timeout=20)
        report = subprocess.run([*command, "logs", "--tail", "30", "migrate", "worker", "api"],
                                capture_output=True, text=True, check=False, timeout=20).stdout
        secret_values = [token, values["UPDATER_CONTROL_TOKEN"],
                         *(path.read_text("utf-8").strip() for path in private.iterdir() if path.is_file())]
        for secret in secret_values:
            if secret:
                report = report.replace(secret, "[redacted]")
        print(report, flush=True)
        raise
    return cert, Path(private) / "owner_access_key", address


@contextmanager
def saturn_owner(saturn):
    cert, access, _ = saturn
    with httpx.Client(base_url="https://127.0.0.1:18782", verify=ssl.create_default_context(cafile=str(cert)),
                      headers={"Host": DOMAIN, "Origin": "https://" + DOMAIN}, trust_env=False, timeout=15) as owner:
        checked(owner.post("/api/v1/auth/login", json={"accessKey": access.read_text().strip()}), 200, 201)
        csrf = owner.cookies.get("__Host-vault_csrf")
        if not csrf:
            raise ValueError("Saturn did not grant a scoped operator session")
        owner.headers["X-Vault-CSRF"] = csrf
        yield owner


ENROLLMENTS = "/api/v1/backup-services"


def profile_enrollment(owner, payload, profile, output):
    response = owner.post(ENROLLMENTS + "/enrollments", json=payload)
    if response.status_code != 201:
        raw = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        known = {"conflict", "identity_conflict", "invalid_request", "recovery_required", "forbidden",
                 "unauthorized", "rate_limited", "internal_error"}
        code = raw.get("code") if isinstance(raw, dict) else ""
        code = code if isinstance(code, str) and code in known else "UNKNOWN"
        print(json.dumps({"profile": profile, "event": "SATURN_ENROLLMENT_DENIED",
                          "http": response.status_code, "code": code}), flush=True)
        listing = owner.get(ENROLLMENTS)
        rows = checked(listing, 200)
        summary = [{"state": row.get("state"), "archive": row.get("archivePipeline") is True,
                    "mastermind_mirror": row.get("mirrorRoot") == "mastermind",
                    "same_deployment": row.get("deploymentId") == payload["deploymentId"]}
                   for row in rows if row.get("namespaceSlug") == "mastermind" and row.get("state") in {"active", "revoked"}]
        (output / (profile + "-saturn-denial.json")).write_text(
            json.dumps({"status": response.status_code, "code": code, "registrations": summary}) + "\n", encoding="utf-8",
        )
        raise ValueError(f"Saturn did not create the {profile} fixture: HTTP {response.status_code} {code}")
    created = checked(response, 201)
    service = created["service"]
    if (service["namespaceSlug"] != "mastermind" or service["deploymentId"] != payload["deploymentId"]
            or service["state"] != "active" or not re.fullmatch(r"[a-f0-9-]{36}", service["id"])):
        raise ValueError("Saturn returned an unexpected fixture registration identity")
    return created


def exercise_profiles(saturn, output, installed):
    receipts = []
    with saturn_owner(saturn) as owner:
        for profile, scopes in (("archive-only", ["archive"]), ("mirror-reader", ["mirror", "reader"]),
                                ("paired", ["archive", "mirror", "reader"])):
            payload = {"namespaceSlug": "mastermind", "deploymentId": profile + "-" + secrets.token_hex(5),
                       "pipelineKind": "mastermind", "archivePipeline": "archive" in scopes,
                       "requireEncryption": True, "name": "Qualification fixture " + profile}
            if "mirror" in scopes:
                payload["mirrorRoot"] = "mastermind"
            enrollment = profile_enrollment(owner, payload, profile, output)
            code = Path(".local/host-fixture/enrollment.json")
            code.write_text(json.dumps({"code": enrollment["code"]}), encoding="utf-8")
            code.chmod(0o600)
            report = Path("artifacts/host-enrollment." + profile + ".json")
            screenshot = report.with_suffix(".png")
            command = ["node", ".local/hosted-probe-enrollment.cjs", "--profile=" + profile]
            try:
                log = run(*command, timeout=590)
            finally:
                code.unlink(missing_ok=True)
                if report.is_file():
                    shutil.copyfile(report, output / report.name)
                if screenshot.is_file():
                    shutil.copyfile(screenshot, output / screenshot.name)
            evidence = json.loads(report.read_bytes())
            if evidence["profile"] != profile or evidence["capabilities"] != scopes or evidence["state"] != "COMPLETED":
                raise ValueError("Signed Backup browser evidence differs for " + profile)
            doctor = json.loads(run("docker", "exec", HOST, "docker", "exec", "mastermind-core-1", "mastermind", "doctor",
                                    timeout=90))["dependencies"]["neptune"]
            if doctor["status"] != "PASS" or doctor["capabilities"] != scopes:
                raise ValueError("Doctor did not confirm the enrolled Backup profile " + profile)
            (output / (profile + ".log")).write_text(log, encoding="utf-8")
            receipts.append({"profile": profile, "capabilities": scopes, "reader": doctor["reader"],
                             "request_id": evidence["request_id"]})
            if profile != "paired":
                # Exercise the same service-scoped disconnect an owner would
                # use before enrolling a different profile on the same host.
                disconnected = run(*command, "--review", "--disconnect-after", timeout=200)
                reviewed = report.with_name(report.stem + ".review.json")
                after = json.loads(reviewed.read_bytes())
                if after["request_id"] != evidence["request_id"] or not after.get("disconnect_job"):
                    raise ValueError("The scoped disconnect did not follow the same reviewed initialization")
                (output / (profile + "-disconnect.log")).write_text(disconnected, encoding="utf-8")
                shutil.copyfile(reviewed, output / reviewed.name)
                # Local unlink and Saturn's operator-side release of the fixture
                # slot are distinct. Revoke only the just-created registration.
                service_id = enrollment["service"]["id"]
                revoked = checked(owner.delete(f"{ENROLLMENTS}/{service_id}"), 200)
                if revoked["id"] != service_id or revoked["state"] != "revoked":
                    raise ValueError("Saturn did not revoke the scoped fixture registration")
    proof = {"schema": "mastermind.hosted-backup-profiles.v1", "status": "PASS", "revision": installed["revision"],
             "manifest_sha256": installed["manifest_sha256"], "components": installed["components"], "profiles": receipts}
    (output / "profiles.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    return proof

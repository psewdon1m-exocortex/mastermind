"""Launch published Kernel, Volt and Chronos for a clean Mastermind fixture."""
import base64
import hashlib
import json
import re
import secrets
import ssl
import subprocess
import sys
import time

import httpx
from hosted_signed_bootstrap import NETWORK, digest, download, run

GATEWAY_IP = "172.31.0.2"
PORT = 18780
ROLES = ("kernel", "volt", "chronos")
PORTS = {"kernel": 18180, "volt": 18184, "chronos": 18280}
PROXY_IMAGE = "nginx:1.29.4-alpine@sha256:4870c12cd2ca986de501a804b4f506ad3875a0b1874940ba0a2c7f763f1855b2"
POSTGRES = "postgres:16-alpine@sha256:57c72fd2a128e416c7fcc499958864df5301e940bca0a56f58fddf30ffc07777"


def domain(name):
    return name + ".mastermind.test"


def container(name):
    return "mastermind-qualification-" + name


def fresh():
    return secrets.token_urlsafe(32)


def checked(response, *codes):
    if response.status_code not in codes:
        raise ValueError(f"Producer {response.request.method} {response.request.url.path}: HTTP {response.status_code}")
    return response.json() if response.content else {}


def client(role, cert):
    name = domain(role)
    return httpx.Client(base_url=f"https://127.0.0.1:{PORT}", verify=ssl.create_default_context(cafile=str(cert)),
                        headers={"Host": name, "Origin": "https://" + name}, trust_env=False, timeout=10)


def wait_http(role, path, cert, credentials):
    observation = "no request"
    with client(role, cert) as connection:
        for _ in range(45):
            try:
                response = connection.get(path)
                if response.status_code == 200:
                    return
                observation = f"HTTP {response.status_code}"
            except (httpx.ConnectError, httpx.TimeoutException) as failure:
                observation = str(failure)
            time.sleep(2)
    for name in (role, "producer-gateway"):
        address = container(name)
        state = run("docker", "inspect", "--format", "{{.State.Status}} (exit {{.State.ExitCode}})", address)
        logs = run("docker", "logs", "--tail", "20", address, timeout=15)
        for secret in credentials.values():
            logs = logs.replace(secret, "[redacted]")
        print(f"{address}: {state}{logs}", flush=True)
    raise ValueError(f"The published {role} did not become ready: {observation}")


def published_manifests(root, folder):
    sys.path.insert(0, str(root / "packaging"))
    from release_verify import verify

    lock = json.loads((root / ".release/host-services.json").read_bytes())["services"]
    manifests = {}
    for role in ROLES:
        pin = lock[role]
        target = folder / role
        name = role + "-release.json"
        signature = name + ".sig.json"
        key = role + ".pem"
        download("psewdon1m-exocortex/" + role, pin["tag"], target, name, signature, key)
        if digest(target / name) != pin["manifest_sha256"]:
            raise ValueError("Published producer manifest differs from the release lock for " + role)
        document = verify(target / name, target / signature, target / key, validate=False)
        if document["version"] != pin["version"] or document["service"] != role:
            raise ValueError("Unexpected producer identity for " + role)
        reference = document["image"]["reference"] + "@" + document["image"]["digest"]
        if not re.fullmatch(r"ghcr\.io/psewdon1m-exocortex/[a-z0-9./_-]+@sha256:[a-f0-9]{64}", reference):
            raise ValueError("Expected a producer image pinned by digest")
        manifests[role] = (document["version"], reference)
    return manifests


def launch_gateway(mounts):
    ca, ca_key = mounts / "origin.crt", mounts / "ca.key"
    cert, key = mounts / "gateway.crt", mounts / "gateway.key"
    request, extensions = mounts / "gateway.csr", mounts / "gateway.ext"
    names = ",".join(["IP:127.0.0.1", *(f"DNS:{domain(role)}" for role in ROLES)])
    extensions.write_text("basicConstraints=critical,CA:FALSE\n"
                          "keyUsage=critical,digitalSignature,keyEncipherment\n"
                          "extendedKeyUsage=serverAuth\nsubjectAltName=" + names + "\n", encoding="ascii")
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=Mastermind qualification producers CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(ca_key), "-out", str(ca))
    ca_key.chmod(0o600)
    run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
        "-subj", "/CN=" + domain("kernel"), "-keyout", str(key), "-out", str(request))
    key.chmod(0o600)
    run("openssl", "x509", "-req", "-days", "2", "-in", str(request), "-CA", str(ca),
        "-CAkey", str(ca_key), "-set_serial", "1", "-extfile", str(extensions), "-out", str(cert))
    run("openssl", "verify", "-purpose", "sslserver", "-verify_ip", "127.0.0.1", "-CAfile", str(ca), str(cert))
    config = ["events {}", "http {", "access_log off; resolver 127.0.0.11 ipv6=off valid=10s;"]
    for role in ROLES:
        config.append(
            f"server {{ listen 443 ssl; server_name {domain(role)};"
            " ssl_certificate /fixture/gateway.crt; ssl_certificate_key /fixture/gateway.key;"
            f" location / {{ set $backend http://{container(role)}:{PORTS[role]};"
            " proxy_pass $backend; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto https; } }")
    config.append("}")
    (mounts / "nginx.conf").write_text("\n".join(config) + "\n", encoding="ascii")
    aliases = [argument for role in ROLES for argument in ("--network-alias", domain(role))]
    run("docker", "run", "-d", "--name", container("producer-gateway"), "--network", NETWORK, *aliases,
        "--ip", GATEWAY_IP, "-p", f"127.0.0.1:{PORT}:443",
        *(argument for filename in ("gateway.crt", "gateway.key", "nginx.conf")
          for argument in ("--mount", f"type=bind,source={mounts / filename},target=/fixture/{filename},readonly")),
        "--entrypoint", "nginx", PROXY_IMAGE, "-g", "daemon off;", "-c", "/fixture/nginx.conf", timeout=240)
    return ca


def launch_service(role, mounts, private, environment, image, data_path):
    name = container(role)
    env_file = private / (role + ".env")
    env_file.write_text("".join(f"{key}={value}\n" for key, value in environment.items()), encoding="ascii")
    env_file.chmod(0o600)
    run("docker", "volume", "create", name)
    flags = ["--env-file", str(env_file), "--security-opt", "no-new-privileges:true"]
    if role != "chronos-db":
        if role in ("kernel", "volt"):
            run("docker", "run", "--rm", "--network", "none", "--read-only", "--user", "0:0", "--cap-drop", "ALL",
                "--cap-add", "CHOWN", "--mount", f"type=volume,source={name},target=/data", "--entrypoint", "chown",
                PROXY_IMAGE, "1000:1000", "/data", timeout=240)
        scoped = {"kernel": ("volt-machine",), "volt": ("volt-machine", "volt-access", "volt-device.key"),
                  "chronos": ("chronos-reader",)}
        flags += ["--read-only", "--cap-drop", "ALL", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m"]
        for filename in ("origin.crt", *scoped[role]):
            flags += ["--mount", f"type=bind,source={mounts / filename},target=/fixture/{filename},readonly"]
    run("docker", "run", "-d", "--name", name, "--network", NETWORK,
        "--mount", f"type=volume,source={name},target={data_path}", *flags, image, timeout=240)


def launch_producers(manifests, stage, *, recovery_material=False):
    credentials = {role: fresh() for role in
                   ("kernel-owner", "kernel-machine", "volt-owner", "volt-machine", "chronos-machine",
                    "chronos-owner", "chronos-reader", "chronos-db", "mastermind-machine", "servitor-machine")}
    private, mounts = stage / "private", stage / "producer-mounts"
    private.mkdir(mode=0o700)
    mounts.mkdir(mode=0o755)
    # Volt decodes this device identity as an unpadded base64url value.
    files = {"volt-access": credentials["volt-owner"], "volt-machine": credentials["volt-machine"],
             "volt-device.key": fresh(), "chronos-reader": credentials["chronos-reader"]}
    for filename, value in files.items():
        path = mounts / filename
        path.write_text(value, encoding="ascii")
        path.chmod(0o644)
    values = {
        "kernel": {
            "KERNEL_LISTEN_PORT": "18180", "KERNEL_DATA_DIR": "/app/data", "KERNEL_DEFAULTS_DIR": "/app/defaults",
            "KERNEL_ACCESS_KEY": credentials["kernel-owner"], "KERNEL_SESSION_SECRET": fresh(),
            "KERNEL_SERVICE_TOKEN": credentials["kernel-machine"], "KERNEL_VERSION": manifests["kernel"][0],
            "KERNEL_COOKIE_SECURE": "true", "UPDATER_CONTROL_TOKEN": fresh(), "VOLT_URL": "https://" + domain("volt"),
            "VOLT_KERNEL_TOKEN_FILE": "/fixture/volt-machine", "NODE_EXTRA_CA_CERTS": "/fixture/origin.crt",
        },
        "volt": {
            "NODE_ENV": "production", "VOLT_LISTEN_HOST": "0.0.0.0", "VOLT_PORT": "18184",
            "VOLT_DATA_DIR": "/app/data", "VOLT_VAULT_FILE": "/app/data/personal.volt",
            "VOLT_DEVICE_KEY_FILE": "/fixture/volt-device.key", "VOLT_ACCESS_KEY_FILE": "/fixture/volt-access",
            "VOLT_SECURE_COOKIES": "true", "VOLT_TRUSTED_PROXIES": GATEWAY_IP, "KERNEL_URL": "https://" + domain("kernel"),
            "KERNEL_SERVICE_TOKEN": credentials["kernel-machine"], "VOLT_KERNEL_TOKEN_FILE": "/fixture/volt-machine",
            "NODE_EXTRA_CA_CERTS": "/fixture/origin.crt",
        },
        "chronos": {
            "DATABASE_URL": f"postgresql://chronos:{credentials['chronos-db']}@{container('chronos-db')}:5432/chronos",
            "CHRONOS_ACCESS_KEY": credentials["chronos-owner"], "CHRONOS_SESSION_SECRET": fresh(),
            "CHRONOS_COOKIE_SECURE": "true", "CHRONOS_TRUST_PROXY": "true", "CHRONOS_DATA_DIR": "/app/data",
            "CHRONOS_LISTEN_PORT": "18280", "CHRONOS_PUBLIC_URL": "https://" + domain("chronos"),
            "CHRONOS_VERSION": manifests["chronos"][0], "MASTERMIND_READER_TOKEN_FILE": "/fixture/chronos-reader",
            "KERNEL_URL": "https://" + domain("kernel"), "KERNEL_SERVICE_TOKEN": credentials["chronos-machine"],
            "SSL_CERT_FILE": "/fixture/origin.crt", "UPDATER_CONTROL_TOKEN": fresh(),
        },
    }
    cert = launch_gateway(mounts)
    for role in ("kernel", "volt"):
        launch_service(role, mounts, private, values[role], manifests[role][1], "/app/data")
    wait_http("volt", "/api/v1/health", cert, {**credentials, **files})
    provision_register(cert, credentials, recovery_material=recovery_material)
    launch_service("chronos-db", mounts, private, {
        "POSTGRES_DB": "chronos", "POSTGRES_USER": "chronos", "POSTGRES_PASSWORD": credentials["chronos-db"],
    }, POSTGRES, "/var/lib/postgresql/data")
    for _ in range(45):
        result = subprocess.run(["docker", "exec", container("chronos-db"), "pg_isready", "-U", "chronos",
                                 "-d", "chronos", "-h", "127.0.0.1"], check=False, capture_output=True, timeout=10)
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        raise ValueError("Chronos PostgreSQL did not become ready")
    launch_service("chronos", mounts, private, values["chronos"], manifests["chronos"][1], "/app/data")
    wait_http("chronos", "/api/public/reachability", cert, {**credentials, **files})
    with client("chronos", cert) as chronos:
        checked(chronos.get("/api/v1/internal/mastermind/events/t-00000000", headers={
            "Authorization": "Bearer " + credentials["chronos-reader"], "X-Mastermind-Purpose": "owner-reference"}), 404)
    return cert, private, credentials


def provision_register(cert, credentials, *, recovery_material=False):
    chronos = {
        "services.chronos.sni": domain("chronos"), "services.chronos.port": "443",
        "services.chronos.health.path": "/api/health", "services.chronos.health.contract": "private-readiness",
        "services.chronos.backup.saturn_slug": "chronos", "intervals.kernel.refresh_sec": "5",
    }
    public = {
        "services.volt.sni": domain("volt"), "services.volt.port": "443", **chronos,
        "repositories.forge.url": "https://github.com/psewdon1m/forge.git",
        **{f"repositories.{role}.url": "https://github.com/psewdon1m-exocortex/" + upstream
           for role, upstream in {"mastermind": "mastermind", "chronos": "chronos", "gryphon": "gryphon",
                                  "wyvern": "wyvern", "updater": "servitor", "servitor": "servitor"}.items()},
    }
    application = {
        "services.mastermind.secrets.share_pepper_v1": secrets.token_urlsafe(48),
        "services.mastermind.secrets.chronos_service_token": credentials["chronos-reader"],
    }
    if recovery_material:
        import pyrage
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        identity = pyrage.x25519.Identity.generate()
        signer = Ed25519PrivateKey.generate()
        application.update({
            "services.mastermind.secrets.recovery_identity_v1": str(identity),
            "services.mastermind.secrets.recovery_recipient_v1": str(identity.to_public()),
            "services.mastermind.secrets.backup_signing_private_v1": base64.b64encode(signer.private_bytes_raw()).decode("ascii"),
            "services.mastermind.secrets.backup_signing_public_v1": base64.b64encode(signer.public_key().public_bytes_raw()).decode("ascii"),
        })
    with client("kernel", cert) as kernel, client("volt", cert) as volt:
        checked(kernel.post("/api/auth/login", json={"access_key": credentials["kernel-owner"]}), 200)
        checked(volt.post("/api/v1/session", json={"access_key": credentials["volt-owner"]}), 200, 201)
        details = checked(kernel.get("/api/register"), 200)["value_migration"]
        items = {entry["key"]: ("isolated qualification fixture", "plain") for entry in details["entries"]}
        items.update({key: (value, "plain") for key, value in public.items()})
        items.update({key: (value, "secret") for key, value in application.items()})
        fields = list(items.items())
        entries = []
        for start in range(0, len(fields), 5):
            chunk = fields[start:start + 5]
            row = checked(volt.post("/api/v1/entries", json={"title": "Mastermind qualification fixture",
                          "fields": [{"key": "value_" + str(index), "value": value, "visibility": visibility}
                                     for index, (_, (value, visibility)) in enumerate(chunk, 1)]}), 201)
            entries.extend({"key": key, "value": f"volt://{row['id']}/{index}", "description": "Disposable host fixture"}
                           for index, (key, _) in enumerate(chunk, 1))
        registered = checked(kernel.put("/api/register/entries", json={"entries": entries}), 200)
        if registered["value_migration"]["required"]:
            raise ValueError("The disposable Kernel Register did not adopt Volt references")
        # Servitor checks and prepares the signed group with this head's
        # machine credential. Its 0.6.33 Register client resolves the present
        # release metadata keys in one batch.
        servitor_repositories = {"kernel", "volt", "saturn", "chronos", "laboratory", "neptune",
                                 "gryphon", "wyvern", "updater", "mastermind"}
        release_keys = sorted(items.keys() & {f"repositories.{role}.url" for role in servitor_repositories})
        scopes = {
            "chronos-machine": [*chronos, "repositories.chronos.url", "services.chronos.url"],
            "mastermind-machine": [*application, "services.chronos.sni", "services.chronos.port",
                                   "repositories.forge.url", *release_keys],
            "servitor-machine": ["repositories.mastermind.url", "repositories.gryphon.url", "repositories.wyvern.url",
                                 "repositories.updater.url", "repositories.servitor.url"],
        }
        for name, allowed in scopes.items():
            checked(kernel.put("/api/machine-principals/" + name, json={
                "token_sha256": hashlib.sha256(credentials[name].encode()).hexdigest(),
                "allowed_keys": allowed, "enabled": True}), 200)
    # Kernel prefers its operator session cookie. Use a fresh client so this
    # check actually authenticates the registered head's machine identity.
    with client("kernel", cert) as machine:
        resolved = checked(machine.post("/api/v1/register/resolve", json={"keys": release_keys},
                           headers={"Authorization": "Bearer " + credentials["mastermind-machine"]}), 200)
        if (resolved["schema"] != "exocortex.register.resolution.v1" or set(resolved["values"]) != set(release_keys)
                or resolved["values"]["repositories.mastermind.url"]["value"] != public["repositories.mastermind.url"]):
            raise ValueError("The Mastermind head cannot resolve its scoped signed release metadata")

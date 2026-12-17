"""Own-service installer; preparation never starts containers or edits ingress."""
import argparse
import errno
import http.client
import json
import os
import platform
import re
import secrets
import select
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import ExitStack
from pathlib import Path

from release_verify import regular, sha256, verify
from vault_unlock import EncryptedStorage, StorageError

if sys.platform == "linux":
    import grp

ROOT = Path("/opt/exocortex/mastermind")
POLICY = "mastermind.installation.v1"
UPDATER_SOCKET = "/run/exocortex/updater.sock"
MAX_RECOVERY_BYTES = 8 * 1024**3
ACCESS_KEY_FIELDS = ("MASTERMIND_ACCESS_KEY", "MASTERMIND_ACCESS_KEY_FILE")


WYVERN_FAILURES = {
    b"Wyvern release trust is not provisioned": "WYVERN_RELEASE_TRUST",
    b"release signer is not trusted": "WYVERN_RELEASE_TRUST",
    b"release signature verification failed": "WYVERN_RELEASE_TRUST",
    b"Wyvern installation requires published installer provenance": "WYVERN_RELEASE_PROVENANCE",
    b"Wyvern installer provenance is invalid": "WYVERN_RELEASE_PROVENANCE",
    b"Wyvern release is not qualified for installation": "WYVERN_RELEASE_PROVENANCE",
    b"release identity mismatch": "WYVERN_RELEASE_PROVENANCE",
    b"Wyvern docker operation failed": "WYVERN_DOCKER_FAILED",
    b"Verified image does not report the selected Wyvern identity": "WYVERN_IMAGE_IDENTITY",
    b"An interrupted Wyvern transaction requires repair before another update": "WYVERN_REPAIR_REQUIRED",
}


def wyvern_failure(output):
    # The pinned Servitor CLI emits one fatal error as its last line.
    # Only fixed diagnostic codes and a three-digit HTTP status may cross this boundary.
    lines = output.rstrip().splitlines()
    if not lines:
        return "WYVERN_ERROR_UNCLASSIFIED"
    last = bytes(lines[-1])
    if match := re.fullmatch(rb"GitHub release returned HTTP ([1-5][0-9]{2})", last):
        return "WYVERN_RELEASE_HTTP_" + match[1].decode("ascii")
    if last.startswith(b'Get "https://api.github.com/repos/psewdon1m-exocortex/wyvern/releases/tags/'):
        return "WYVERN_RELEASE_TRANSPORT"
    return WYVERN_FAILURES.get(last, "WYVERN_ERROR_UNCLASSIFIED")


def run(args, *, cwd=None, timeout=300, capture=False, accepted_codes=(0,), operation=None, failure_detail=None):
    # Never print command arguments: some installer operations carry credentials
    # in their input file, and diagnostic failures must remain bounded.
    label = operation or Path(args[0]).name
    process = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    deadline, body = time.monotonic()+timeout, bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise ValueError("Host command deadline exceeded: "+label)
                for key, _ in selector.select(min(remaining, 0.25)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    elif len(body)+len(chunk) > 1024*1024:
                        raise ValueError("Host command output limit exceeded: "+label)
                    else:
                        body.extend(chunk)
            process.wait(timeout=max(0.01, deadline-time.monotonic()))
        if process.returncode not in accepted_codes:
            detail = "; " + failure_detail(body) if failure_detail is not None else ""
            raise ValueError(f"Host command failed: {label} (exit {process.returncode}{detail})")
        return body.decode("utf-8") if capture else None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait(timeout=5)
        process.stdout.close()


def write(path, value, *, mode=0o600, gid=None, exclusive=False):
    path = Path(path)
    if path.is_symlink() or exclusive and path.exists():
        raise ValueError("Refusing to replace prepared file: "+path.name)
    descriptor, name = tempfile.mkstemp(prefix=".mastermind-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(value.encode("utf-8") if isinstance(value, str) else value)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, mode)
        if gid is not None:
            os.chown(name, 0, gid)
        os.replace(name, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        Path(name).unlink(missing_ok=True)


def parse_env(path):
    value = regular(path, 128*1024).decode("utf-8")
    info = path.lstat()
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("The service .env must be root-owned mode 0600")
    result = {}
    for line in value.split("\n"):
        line = line.removesuffix("\r")
        if not line or line.startswith("#"):
            continue
        key, separator, text = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key in result:
            raise ValueError("Invalid or duplicate environment assignment")
        if key != "MASTERMIND_ACCESS_KEY" and any(c in text for c in "\x00\r\n$`\"'"):
            raise ValueError("Invalid environment value")
        if key == "MASTERMIND_ACCESS_KEY" and "\r" in text:
            raise ValueError("Use MASTERMIND_ACCESS_KEY_FILE for a multiline owner Access Key")
        result[key] = text
    return result


def update_env(path, changes):
    lines, seen = [], set()
    for line in path.read_bytes().decode("utf-8").removesuffix("\n").split("\n"):
        key = line.partition("=")[0]
        if key in changes:
            line = key+"="+changes[key]
            seen.add(key)
        lines.append(line)
    lines += [key+"="+value for key, value in changes.items() if key not in seen]
    write(path, "\n".join(lines)+"\n")


def prepare(directory):
    if (directory/".env").exists():
        raise ValueError("An existing installation cannot be prepared again")
    manifest = json.loads(regular(directory/"mastermind-release.json", 2*1024**2))
    internal = {key: secrets.token_urlsafe(32) for key in ("runtime_token", "bridge_token", "vnc_password", "worker_token",
                "updater_token", "neptune_control_token", "neptune_export_token")}
    scopes = {"core": internal, "runtime": {k: internal[k] for k in ("runtime_token", "bridge_token", "vnc_password")},
              "worker": {"worker_token": internal["worker_token"]}}
    secret_root = directory/"secrets"
    secret_root.mkdir(mode=0o750)
    secret_root.chmod(0o750)
    for scope, values in scopes.items():
        folder = secret_root/scope
        folder.mkdir(mode=0o750)
        os.chown(folder, 0, 10001)
        folder.chmod(0o750)  # bootstrap runs under umask 077; enforce group traversal
        for name, value in values.items():
            write(folder/name, value, mode=0o640, gid=10001, exclusive=True)
    # Compose needs distinct provisional groups before the signed host services create their groups.
    constants = {"MASTERMIND_VERSION": manifest["version"],
        **{"MASTERMIND_"+k.upper()+"_IMAGE": v for k, v in manifest["mastermind"]["components"].items()},
        "MASTERMIND_RELEASE_SHA256": sha256(directory/"mastermind-release.json"),
        "UPDATER_SERVICE_ID": "mastermind", "UPDATER_COMPOSE_PROJECT_DIR": str(ROOT),
        "UPDATER_COMPOSE_FILE": "compose.production.yaml", "UPDATER_COMPOSE_SERVICE": "core",
        "UPDATER_CONTAINER_NAME": "mastermind-core-1", "UPDATER_IMAGE_VARIABLE": "MASTERMIND_CORE_IMAGE",
        "UPDATER_VERSION_VARIABLE": "MASTERMIND_VERSION", "UPDATER_LOCAL_HEALTH_URL": "http://127.0.0.1:18390/healthz",
        "UPDATER_CONTROL_TOKEN": internal["updater_token"], "UPDATER_SOCKET_GID": "10001",
        "NEPTUNE_SOCKET_GID": "10002", "GRYPHON_SOCKET_GID": "10003"}
    text = "# OPERATOR INPUT — edit only this section; values are literal, never shell code.\n" \
        "MASTERMIND_PUBLIC_URL=\nKERNEL_URL=\nKERNEL_TOKEN_FILE=\nTRUST_CA_FILE=\nMASTERMIND_TIMEZONE=UTC\n" \
        "MASTERMIND_ACCESS_KEY=\nMASTERMIND_ACCESS_KEY_FILE=\n" \
        "\n# GENERATED — installer and signed release own these values.\n"
    write(directory/".env", text+"".join(k+"="+v+"\n" for k, v in constants.items()), exclusive=True)
    write(directory/"installation.json", json.dumps({"schema": POLICY, "state": "PREPARED", "version": manifest["version"]})+"\n")


def origin(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query \
            or parsed.fragment or parsed.path not in ("", "/") or parsed.port not in (None, 443):
        raise ValueError("Operator URLs must be canonical HTTPS origins on port 443")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", parsed.hostname):
        raise ValueError("Use an ASCII canonical hostname")
    return parsed.hostname


def compose(directory, *args, config=None, **kwargs):
    env_file = directory/".env"
    if config is None:
        config = parse_env(env_file)
    with ExitStack() as inputs:
        if any(config.get(field) for field in ACCESS_KEY_FIELDS):
            # Keep a pending owner key out of Compose parsing, including a pre-install status call.
            profile_env = inputs.enter_context(tempfile.NamedTemporaryFile(mode="w", encoding="utf-8"))
            profile_env.writelines(f"{name}={value}\n" for name, value in config.items() if name not in ACCESS_KEY_FIELDS)
            profile_env.flush()
            env_file = Path(profile_env.name)
        return run(["docker", "compose", "--env-file", str(env_file), "-f", str(directory/"compose.production.yaml"),
                    "--project-directory", str(directory), *args], cwd=directory, **kwargs)


def validate_profile(rendered, images, directory):
    if rendered.get("name") != "mastermind" or set(rendered.get("services", {})) != {"core", "runtime", "worker"}:
        raise ValueError("Compose must contain exactly the three Mastermind components")
    data = {"core": {"core-data": "/data", "vault-data": "/data/vault"},
            "runtime": {"runtime-data": "/home/mastermind", "vault-data": "/vault"}, "worker": {"work-data": "/work"}}
    for name, service in rendered["services"].items():
        if service.get("image") != images[name] or service.get("user") != "10001:10001" \
                or service.get("read_only") is not True or service.get("privileged") or service.get("network_mode") \
                or service.get("cap_add") or service.get("devices") or service.get("cap_drop") != ["ALL"] \
                or service.get("security_opt") != ["no-new-privileges:true"] \
                or service.get("entrypoint") or service.get("command") or service.get("build"):
            raise ValueError("Component violates the fixed privilege profile: "+name)
        ports = service.get("ports", [])
        if name != "core" and ports or name == "core" and (len(ports) != 1 or ports[0].get("host_ip") != "127.0.0.1"
                or ports[0].get("target") != 18390 or str(ports[0].get("published")) != "18390"):
            raise ValueError("Component exposes an unsupported port")
        mounted, targets, binds = {}, set(), set()
        allowed = {str(directory/"secrets"/name): "/run/mastermind"}
        if name == "core":
            allowed.update({"/run/exocortex": "/run/exocortex", "/run/neptune": "/run/neptune",
                            "/run/wyvern": "/run/wyvern", "/etc/exocortex/wyvern/clients/mastermind": "/run/wyvern-link",
                            "/run/gryphon": "/run/gryphon", "/etc/exocortex/gryphon/clients/mastermind": "/run/gryphon-link"})
        for volume in service.get("volumes", []):
            if volume.get("target") in targets:
                raise ValueError("Duplicate component mount target")
            targets.add(volume.get("target"))
            if volume.get("type") == "volume":
                if data[name].get(volume["source"]) != volume["target"] or volume["source"] in mounted or volume.get("read_only"):
                    raise ValueError("Component crosses a data boundary")
                mounted[volume["source"]] = volume["target"]
            elif volume.get("type") == "bind":
                source = volume["source"]
                if not volume.get("read_only") or allowed.get(source) != volume["target"]:
                    raise ValueError("Component requests an unowned host path")
                binds.add(source)
            else:
                raise ValueError("Unsupported component mount")
        if mounted != data[name]:
            raise ValueError("A required component data volume is missing")
        if binds != set(allowed):
            raise ValueError("A required credential or agent directory is missing")


def validate_host_binding(rendered, directory):
    binding = rendered["services"]["core"]["ports"][0]
    address, port = binding["host_ip"], int(binding["published"])
    endpoint = f"{address}:{port}"
    occupied = f"Host port {endpoint} is already in use by another deployment"
    container_ids = run(["docker", "ps", "--quiet"], capture=True, timeout=15).split()
    owned = False
    label_names = ("project", "service", "project.working_dir")
    template = "\t".join(["{{json .NetworkSettings.Ports}}", *(
        '{{json (index .Config.Labels "com.docker.compose.' + label + '")}}' for label in label_names
    )])
    published = run(["docker", "inspect", "--type=container", "--format", template, *container_ids],
                    capture=True, timeout=15) if container_ids else ""
    for row in published.splitlines():
        ports, project, service, working_dir = map(json.loads, row.split("\t"))
        conflicts = [(target, public["HostIp"]) for target, publications in (ports or {}).items()
                     for public in publications or [] if public["HostPort"] == str(port)
                     and public["HostIp"] in {address, "0.0.0.0", "::", ""}]
        if not conflicts:
            continue
        if (owned or conflicts != [(f"{binding['target']}/tcp", address)]
                or (project, service, working_dir) != (rendered["name"], "core", str(directory))):
            raise ValueError(occupied)
        owned = True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((address, port))
            return
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise ValueError(f"Cannot check host port {endpoint}: {error.strerror}") from error
            if not owned:
                raise ValueError(occupied) from error
    # With userland proxy enabled, our own running Core occupies the port.
    # A separately bound listener still conflicts if Docker publishes via NAT.
    sockets = run(["ss", "-H", "-ltnp", f"( sport = :{port} )"], capture=True, timeout=15)
    overlaps = [fields for row in sockets.splitlines() if len(fields := row.split(maxsplit=5)) >= 5
                and fields[3] in {endpoint, f"0.0.0.0:{port}", f"*:{port}", f"[::]:{port}"}]
    if (len(overlaps) != 1 or len(overlaps[0]) != 6 or overlaps[0][3] != endpoint
            or '("docker-proxy",' not in overlaps[0][5]):
        raise ValueError(occupied)


def owner_bootstrap_key(config, destination):
    inline, key_file = (config.get(field, "") for field in ACCESS_KEY_FIELDS)
    if inline and key_file:
        raise ValueError("Set one owner Access Key input in .env")
    key = inline.encode("utf-8")
    if key_file:
        path = Path(key_file)
        if not path.is_absolute():
            raise ValueError("MASTERMIND_ACCESS_KEY_FILE must name an absolute root-owned file")
        info = path.lstat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("MASTERMIND_ACCESS_KEY_FILE must be root-owned mode 0600")
        key = regular(path, 128*1024)
        key.decode("utf-8")
    if destination.exists() or destination.is_symlink():
        saved = regular(destination, 128*1024)
        if key and key != saved:
            raise ValueError("Rotate the existing owner Access Key in Settings")
        return None
    if not key:
        raise ValueError("Set the owner Access Key in the OPERATOR INPUT section of .env")
    return key


def install(directory):
    if directory != ROOT or platform.machine() != "x86_64":
        raise ValueError("The qualified production profile requires /opt/exocortex/mastermind on Linux amd64")
    config = parse_env(directory/".env")
    manifest = verify(directory/"mastermind-release.json", directory/"mastermind-release.json.sig.json",
                      Path("/etc/exocortex/release-trust/mastermind.pem"))
    for relative, digest in manifest["files"].items():
        if relative.startswith("/") or any(part in ("", ".", "..") for part in relative.split("/")) or "\\" in relative:
            raise ValueError("Signed inventory contains an invalid path")
        candidate = directory/relative
        if candidate.resolve().is_relative_to(directory.resolve()) is False or candidate.is_symlink() \
                or not candidate.is_file() or sha256(candidate) != digest:
            raise ValueError("Installed release file differs from signed inventory: "+relative)
    if config.get("MASTERMIND_RELEASE_SHA256") != sha256(directory/"mastermind-release.json") \
            or config.get("MASTERMIND_VERSION") != manifest["version"]:
        raise ValueError("Environment release lock differs from the authenticated release")
    for name, image in manifest["mastermind"]["components"].items():
        if config.get("MASTERMIND_"+name.upper()+"_IMAGE") != image:
            raise ValueError("An immutable image lock was edited")
    origin(config.get("MASTERMIND_PUBLIC_URL", ""))
    origin(config.get("KERNEL_URL", ""))
    from zoneinfo import ZoneInfo
    ZoneInfo(config["MASTERMIND_TIMEZONE"])
    token_path = Path(config.get("KERNEL_TOKEN_FILE", ""))
    if not token_path.is_absolute():
        raise ValueError("KERNEL_TOKEN_FILE must name an absolute root-owned file")
    token_info = token_path.lstat()
    if token_info.st_uid != 0 or stat.S_IMODE(token_info.st_mode) & 0o077:
        raise ValueError("Kernel bootstrap credential must be root-owned and private")
    token = regular(token_path, 128*1024).decode("utf-8")
    if not token or any(ord(c) < 33 or ord(c) > 126 or c in "'\"$`" for c in token):
        raise ValueError("Kernel machine credential must be an exact HTTP header token without a trailing newline")
    owner_path = directory/"secrets/core/bootstrap_access_key"
    storage = EncryptedStorage(install=directory)
    if storage.image.exists() or storage.image.is_symlink():
        if not storage.storage_ready():
            raise ValueError("Open the encrypted Mastermind volume before installation")
        try:
            storage.check_volumes()
        except StorageError as error:
            raise ValueError(str(error)) from None
        if not owner_path.with_name("vault-key.sock").is_socket():
            raise ValueError("Start the host Mastermind unlock service before installation")
        if owner_path.exists() or owner_path.is_symlink() or any(config.get(field) for field in ACCESS_KEY_FIELDS):
            raise ValueError("Encrypted Mastermind uses the volume Access Key. Remove bootstrap Access Key inputs")
        owner_key = None
    else:
        owner_key = owner_bootstrap_key(config, owner_path)
    run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15, operation="check Docker availability")
    rendered = json.loads(compose(directory, "config", "--format", "json", capture=True,
                                  config=config, operation="validate prepared Compose"))
    validate_profile(rendered, manifest["mastermind"]["components"], directory)
    validate_host_binding(rendered, directory)
    if owner_key is not None:
        write(owner_path, owner_key, mode=0o640, gid=10001, exclusive=True)
    if any(config.get(field) for field in ACCESS_KEY_FIELDS):
        update_env(directory/".env", dict.fromkeys(ACCESS_KEY_FIELDS, ""))
    write(directory/"secrets/core/kernel_token", token, mode=0o640, gid=10001)
    ca_path = Path(config.get("TRUST_CA_FILE") or "/etc/ssl/certs/ca-certificates.crt")
    write(directory/"secrets/core/trust_ca.crt", regular(ca_path, 2*1024**2), mode=0o644)
    update_env(directory/".env", {"KERNEL_SERVICE_TOKEN": token})
    # Exact images are pulled before any container or database is changed.
    for image in manifest["mastermind"]["components"].values():
        run(["docker", "pull", image], timeout=1800)
        if run(["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image], capture=True).strip() != "linux/amd64":
            raise ValueError("Image architecture differs from the signed profile")
    updater = directory/"vendor/updater"
    if not (updater/"install.sh").is_file() or not (updater/"updater-linux-amd64").is_file():
        raise ValueError("The signed bundle does not contain its qualified host Servitor installer")
    # Application updates may retain these verified bootstrap copies as private
    # data. Only this explicit host-install action makes the bundled tool executable.
    os.chmod(updater/"updater-linux-amd64", 0o755)
    run(["sh", str(updater/"install.sh"), "mastermind", str(directory/".env"), str(updater/"updater-linux-amd64")], timeout=180)
    canonical = "servitor" in manifest["mastermind"]["dependencies"]
    command = "servitor" if canonical else "updater"
    machine_token = Path("/etc/exocortex/updater-kernel.token")
    if machine_token.is_file() and config.get("KERNEL_URL"):
        run([command, "host", "configure-kernel", "--url", config["KERNEL_URL"], "--token-file", str(machine_token)], timeout=30, operation="configure Servitor Kernel access")
    if canonical:
        run([command, "backup", "install", "--payload", str(directory / "vendor/servitor-backup")], timeout=600, operation="install signed Servitor Backup")
    else:
        run([command, "neptune", "install", "--bundle", str(directory / "vendor/neptune")], timeout=600, operation="install signed Neptune worker")
    run([command, "gryphon", "install", "--bundle", str(directory / "vendor/gryphon")], timeout=600, operation="install signed Gryphon")
    run([command, "gryphon", "link", "--head", "mastermind"], timeout=60, operation="link Mastermind to Gryphon")
    capabilities = json.loads(run([command, "wyvern", "capabilities"], capture=True))
    if capabilities.get("schema") != "exocortex.wyvern.updater.v1" or capabilities.get("api_version") != 1:
        raise ValueError("The host Servitor does not support Wyvern v1")
    run([command, "wyvern", "bootstrap", "--head", "mastermind", "--manifest",
         str(directory / "vendor/wyvern/wyvern-release.json")], timeout=600,
        operation="configure the signed Wyvern link", failure_detail=wyvern_failure)
    for folder in (Path("/run/gryphon"), Path("/etc/exocortex/gryphon/clients/mastermind")):
        folder.mkdir(parents=True, exist_ok=True, mode=0o750)
        os.chown(folder, 0, grp.getgrnam("gryphon-clients").gr_gid if folder.name == "gryphon" else 10001)
        folder.chmod(0o750)
    update_env(directory/".env", {"UPDATER_SOCKET_GID": str(grp.getgrnam("updater").gr_gid),
                                 "NEPTUNE_SOCKET_GID": str(grp.getgrnam("neptune-clients").gr_gid),
                                 "GRYPHON_SOCKET_GID": str(grp.getgrnam("gryphon-clients").gr_gid)})
    rendered = json.loads(compose(directory, "config", "--format", "json", capture=True))
    validate_profile(rendered, manifest["mastermind"]["components"], directory)
    for name in ("core-data", "vault-data", "runtime-data", "work-data"):
        actual = "mastermind_"+name
        listing = json.loads(run(["docker", "volume", "ls", "--filter", "name=^"+actual+"$", "--format", "json"], capture=True) or "null")
        if listing is None:
            run(["docker", "volume", "create", "--label", "com.docker.compose.project=mastermind",
                 "--label", "com.docker.compose.volume="+name, actual])
        info = json.loads(run(["docker", "volume", "inspect", actual], capture=True))[0]
        if info.get("Labels", {}).get("com.docker.compose.project") != "mastermind":
            raise ValueError("A volume with this name belongs to another deployment")
    initialize = "import os; [(os.chown(p,10001,10001),os.chmod(p,0o700)) for p in ['/data','/vault','/runtime','/work']]"
    run(["docker", "run", "--rm", "--network", "none", "--read-only", "--user", "0:0", "--cap-drop", "ALL",
         "--cap-add", "CHOWN", "--cap-add", "FOWNER", "--security-opt", "no-new-privileges:true",
         "--mount", "type=volume,source=mastermind_core-data,target=/data", "--mount", "type=volume,source=mastermind_vault-data,target=/vault",
         "--mount", "type=volume,source=mastermind_runtime-data,target=/runtime", "--mount", "type=volume,source=mastermind_work-data,target=/work",
         "--entrypoint", "python", manifest["mastermind"]["components"]["core"], "-c", initialize], timeout=30)
    compose(directory, "up", "-d", "--no-build", "--wait", "--wait-timeout", "120", timeout=150)
    result = run(["docker", "exec", "mastermind-core-1", "mastermind", "doctor"], capture=True, timeout=120, accepted_codes=(0, 1))
    diagnostic = json.loads(result)
    # Neptune is enrolled separately by the owner with Saturn's one-time code.
    # Initial installation must prove Core/Runtime/Worker/Kernel/Updater, while
    # reporting an unconfigured replication dependency without fabricating PASS.
    setup = diagnostic["dependencies"].get("runtime") == {"status": "PENDING", "code": "NATIVE_OWNER_SETUP_REQUIRED"}
    required = [*diagnostic["checks"].values(),
                *(v for k, v in diagnostic["dependencies"].items() if k != "neptune" and not (k == "runtime" and setup))]
    if not diagnostic.get("canonical_ready") or any(v["status"] != "PASS" for v in required):
        write(directory/"installation.json", json.dumps({"schema": POLICY, "state": "NOT_READY", "doctor": diagnostic})+"\n")
        raise ValueError("Local readiness failed; inspect installation.json and run mastermind-install doctor")
    write(directory/"installation.json", json.dumps({"schema": POLICY, "state": "OWNER_SETUP_REQUIRED" if setup else "LOCAL_READY", "version": manifest["version"],
          "installed_at": time.time(), "edge": "NOT_VERIFIED", "doctor": diagnostic})+"\n")
    print("Mastermind "+manifest["version"]+(" is installed; native owner setup is pending." if setup else " is ready on 127.0.0.1:18390."))
    if owner_key is not None:
        print("Owner Access Key configured from OPERATOR INPUT.")
    print("Next: configure host Nginx using packaging/nginx, nginx -t, then verify canonical HTTPS from outside this host.")
    if setup:
        print("Sign in, open Vault and complete Obsidian's native trust prompt. Then run mastermind-install doctor; readiness requires a verified Bridge.")
    if diagnostic["dependencies"]["neptune"]["status"] != "PASS":
        print("Neptune remains unconfigured: enter the Mastermind setup code from Saturn in Settings > Backup.")


class ServitorConnection(http.client.HTTPConnection):
    def connect(self):
        info = os.lstat(UPDATER_SOCKET)
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
            raise ValueError("The local Servitor socket is invalid")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(UPDATER_SOCKET)


def servitor_request(token, method, route, expected, *, document=None, stream=None, size=None):
    headers = {"X-Servitor-Token": token}
    body = None
    if document is not None:
        body = json.dumps(document).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if stream is not None:
        body = stream
        headers.update({"Content-Type": "application/zip", "Content-Length": str(size)})
    connection = ServitorConnection("updater.local", timeout=60)
    try:
        connection.request(method, route, body, headers)
        with connection.getresponse() as response:
            if response.status != expected:
                raise ValueError(f"Servitor rejected {method} {route} (HTTP {response.status})")
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("Servitor recovery metadata exceeded its limit")
            if expected == 204:
                return None
            result = json.loads(raw)
            if isinstance(result, dict):
                return result
    except (OSError, http.client.HTTPException) as error:
        raise ValueError("Servitor recovery connection was interrupted") from error
    finally:
        connection.close()
    raise ValueError("Servitor returned invalid recovery metadata")


def read_saved_copy(fd, size):
    deadline = time.monotonic() + 3600
    remaining = size
    while True:
        timeout = min(60, deadline - time.monotonic())
        if timeout <= 0 or not select.select([fd], [], [], timeout)[0]:
            raise ValueError("Timed out reading the saved ZIP")
        chunk = os.read(fd, min(remaining or 1, 1024**2))
        if not chunk:
            if remaining:
                raise ValueError("Saved ZIP ended before the declared size")
            return
        if not remaining:
            raise ValueError("Saved ZIP exceeds the declared size")
        remaining -= len(chunk)
        yield chunk


def recover(directory, job_id, size, source):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", job_id or ""):
        raise ValueError("Select the exact Servitor job ID")
    # Recovery uses the original job's digest and the daemon's active spool budget.
    # It can run while the interrupted deployment's own settings are unavailable.
    if size is None or not 0 < size <= MAX_RECOVERY_BYTES:
        raise ValueError("The saved ZIP size exceeds the Servitor recovery limit")
    if source.isatty():
        raise ValueError("Stream the saved ZIP as binary input")
    secret = regular(directory/"secrets/core/updater_token", 512)
    if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", secret):
        raise ValueError("The own-head Servitor credential is invalid")
    token = secret.decode("ascii")

    job_path = "/v1/jobs/" + job_id
    job = servitor_request(token, "GET", job_path, 200)
    if (job.get("id") != job_id or job.get("head_id") != "mastermind" or job.get("service") != "mastermind"
            or job.get("state") not in ("FAILED", "ROLLBACK_FAILED") or job.get("mutation_started") is not True
            or job.get("rollback_available") is not True or job.get("backup_filename") != "mastermind-backup.zip"):
        raise ValueError("This Mastermind job does not accept a saved ZIP for recovery")
    request_id, digest = job.get("request_id"), job.get("backup_sha256")
    if (not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("The recovery job has no verified saved ZIP identity")

    root = "/v1/heads/mastermind/backup-spools"
    created = servitor_request(token, "POST", root, 201, document={
        "request_id": request_id, "filename": "mastermind-backup.zip", "size": size, "sha256": digest,
    })
    spool = created.get("spool_id")
    if not isinstance(spool, str) or not re.fullmatch(r"[a-f0-9]{32}", spool):
        raise ValueError("Servitor returned an invalid recovery spool ID")
    route = root + "/" + spool
    handed_off = False
    try:
        servitor_request(token, "PUT", route + "/content", 204, stream=read_saved_copy(source.fileno(), size), size=size)
        sealed = servitor_request(token, "POST", route + "/seal", 200)
        if sealed.get("state") != "SEALED" or sealed.get("sha256") != digest or sealed.get("size") != size:
            raise ValueError("Servitor did not seal the original saved ZIP")
        try:
            accepted = servitor_request(token, "POST", "/v2/jobs/" + job_id + "/rollback-saved-spool", 202,
                                       document={"spool_id": spool, "operator_saved": True})
            if (accepted.get("id"), accepted.get("request_id"), accepted.get("state")) != (job_id, request_id, "ROLLING_BACK"):
                raise ValueError("Unexpected recovery acknowledgement")
            handed_off = True
        except ValueError as error:
            raise ValueError("Recovery outcome unknown. Inspect the same job in sudo servitor jobs before retrying.") from error
    finally:
        if not handed_off:
            try:
                servitor_request(token, "DELETE", route, 204)
            except ValueError:
                pass  # A claimed spool is owned by the recovery job. Unclaimed spools expire.
    return {"job_id": job_id, "request_id": request_id, "state": "ROLLING_BACK", "sha256": digest}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "install", "status", "doctor", "recover"), nargs="?", default="install")
    parser.add_argument("--directory", type=Path, default=ROOT)
    parser.add_argument("--job")
    parser.add_argument("--archive-size", type=int)
    parser.add_argument("--confirm-saved", action="store_true")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ValueError("This installer requires root on Linux")
    if args.action == "prepare":
        prepare(args.directory)
    elif args.action in ("install", "recover"):
        import fcntl
        if args.action == "recover" and not args.confirm_saved:
            parser.error("recover requires --confirm-saved to replace current data with the original ZIP")
        with Path("/run/lock/mastermind-install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "install":
                install(args.directory)
            else:
                print(json.dumps(recover(args.directory, args.job, args.archive_size, sys.stdin.buffer)))
    elif args.action == "status":
        print(compose(args.directory, "ps", "--format", "json", capture=True))
    else:
        diagnostic = run(["docker", "exec", "mastermind-core-1", "mastermind", "doctor"],
                         timeout=120, capture=True, accepted_codes=(0, 1))
        print(diagnostic.rstrip())
        return 0 if json.loads(diagnostic)["status"] == "READY" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit("Mastermind installer: "+str(error)) from None

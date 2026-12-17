"""Prepare a signed Mastermind candidate on a disposable GitHub Linux host."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

HOST = "mastermind-qualification-host"
PROJECT = "mastermind-host-qualification"
NETWORK = "mastermind-integration_edge"
SPOOL_TMPFS_BYTES = 768 * 1024**2
VOLUMES = (
    "mastermind-qualification-host-data", "mastermind-qualification-host-docker",
    "mastermind-qualification-registry-data",
)
FIXTURE_ORIGIN = "/opt/mastermind-qualification-transport"
HOST_ROOT = "/opt/exocortex/mastermind"
RELEASE_TRANSPORT = "/opt/qualification/release-assets"
WYVERN_REPOSITORY = "psewdon1m-exocortex/wyvern"
WYVERN_PUBLICATION = "published-wyvern.json"


def run(*args, timeout=180):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
    if result.returncode != 0:
        print(result.stdout, end="", flush=True)
        raise subprocess.CalledProcessError(result.returncode, args)
    return result.stdout


def local_doctor(version):
    command = ("docker", "exec", HOST, "docker", "exec", "mastermind-core-1", "mastermind", "doctor")
    required = {"updater", "register", "kasmvnc", "worker", "runtime", "chronos", "neptune"}
    deadline = time.monotonic() + 90
    while True:
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=20)
        try:
            report = json.loads(result.stdout)
        except ValueError:
            raise ValueError(f"Mastermind doctor returned no typed report (exit {result.returncode})") from None
        status = report["status"]
        dependencies = report["dependencies"]
        backup = dependencies["neptune"]
        if (report["version"] != version or report["live"] is not True or report["canonical_ready"] is not True
                or not required <= set(dependencies) or (status, result.returncode) not in {("READY", 0), ("NOT_READY", 1)}):
            raise ValueError("Doctor did not report the installed live canonical profile")
        failures = {name for name, item in dependencies.items() if item["status"] != "PASS"}
        if not failures and status == "READY":
            return report
        needs_backup = backup.get("code") == "NEPTUNE_INCOMPATIBLE" and backup["status"] == "FAIL"
        if failures == {"neptune"} and needs_backup and status == "NOT_READY":
            return report
        if (failures - {"runtime"} == ({"neptune"} if needs_backup else set())
                and dependencies["runtime"]["status"] == "PENDING" and time.monotonic() < deadline):
            time.sleep(2)
            continue
        raise ValueError("Doctor reported unexpected non-ready dependencies: " + ", ".join(sorted(failures)))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pin(root, name):
    return (root / ".release" / name).read_text(encoding="ascii").strip()


def download(repo, tag, directory, *names):
    proof = json.loads(run("gh", "release", "view", tag, "--repo", repo,
                           "--json", "tagName,isDraft,isPrerelease"))
    if proof != {"tagName": tag, "isDraft": False, "isPrerelease": False}:
        raise ValueError("Expected the exact published stable tag " + tag)
    directory.mkdir(parents=True)
    run("gh", "release", "download", tag, "--repo", repo, "--dir", str(directory),
        *(argument for name in names for argument in ("--pattern", name)), timeout=240)
    if {path.name for path in directory.iterdir()} != set(names):
        raise ValueError("Published release asset inventory differs for " + tag)


def stage_wyvern_publication(wyvern, tag, output):
    if re.fullmatch(r"wyvern-v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", tag) is None:
        raise ValueError("Wyvern publication requires an exact numeric tag")
    route = f"repos/{WYVERN_REPOSITORY}/releases/tags/{tag}"
    names = {"wyvern-release.json", "wyvern-release.json.sig.json", "wyvern-install.tar.gz"}
    projection = ('{id,tag_name,draft,prerelease,assets:[.assets[]|'
                  'select(.name=="wyvern-release.json" or .name=="wyvern-release.json.sig.json" or '
                  '.name=="wyvern-install.tar.gz")|{name,browser_download_url}]}')
    released = json.loads(run("gh", "api", route, "--jq", projection))
    base = f"https://github.com/{WYVERN_REPOSITORY}/releases/download/{tag}"
    expected = {name: f"{base}/{name}" for name in names}
    assets = released["assets"]
    manifest = json.loads((wyvern / "wyvern-release.json").read_bytes())
    if (released["tag_name"] != tag or released["draft"] is not False or released["prerelease"] is not False
            or type(released["id"]) is not int or released["id"] <= 0 or len(assets) != len(expected)
            or {asset["name"]: asset["browser_download_url"] for asset in assets} != expected
            or manifest.get("installer", {}).get("url") != expected["wyvern-install.tar.gz"]):
        raise ValueError("The signed Wyvern manifest and published stable tag differ")
    (output / WYVERN_PUBLICATION).write_text(json.dumps(released, indent=2) + "\n", encoding="utf-8")


def stage_inputs(root, stage):
    sys.path.insert(0, str(root / "scripts"))
    from build_release import unpack_servitor_installer

    repo = "psewdon1m-exocortex/servitor"
    tag = pin(root, "servitor.tag")
    version = pin(root, "servitor.version")
    installer = stage / "installer" / f"updater-{version}-install.tar.gz"
    download(repo, tag, installer.parent, installer.name)
    run("gh", "attestation", "verify", str(installer), "--repo", repo, "--signer-workflow",
        repo + "/.github/workflows/release.yml", "--source-ref", "refs/tags/" + tag,
        "--source-digest", pin(root, "servitor.source-sha"), "--deny-self-hosted-runners")
    expanded = stage / "verified-installer"
    unpack_servitor_installer(installer, expanded)

    helpers = stage / "helpers"
    backup = f"servitor-{version}-linux-amd64.tar.gz"
    manifest = "servitor-release-linux-amd64.json"
    download(repo, tag, helpers / "servitor-backup", backup, manifest, manifest + ".sig.json")
    if digest(helpers / "servitor-backup" / backup) != pin(root, "servitor-backup.sha256"):
        raise ValueError("Published Servitor Backup archive differs from its pin")
    wyvern = stage / "wyvern"
    wyvern_tag = "wyvern-v" + pin(root, "wyvern.version")
    download(WYVERN_REPOSITORY, wyvern_tag, wyvern, "wyvern-release.json", "wyvern-release.json.sig.json")
    if digest(wyvern / "wyvern-release.json") != pin(root, "wyvern.sha256"):
        raise ValueError("Published Wyvern manifest differs from its pin")
    stage_wyvern_publication(wyvern, wyvern_tag, stage)
    subprocess.run(["bash", "scripts/fetch-host-helpers.sh", "gryphon"], cwd=root,
                   env={**os.environ, "UPDATER_BUNDLE_DIR": str(expanded), "HOST_HELPER_BUNDLE_DIR": str(helpers)},
                   timeout=300, check=True)
    return installer, helpers, wyvern


def create_sandbox(compose):
    for arguments in (("network", "inspect", NETWORK),
                      *(("volume", "inspect", name) for name in VOLUMES),
                      ("container", "inspect", HOST)):
        existing = subprocess.run(["docker", *arguments], capture_output=True, timeout=15, check=False)
        if existing.returncode == 0:
            raise ValueError("An existing sandbox resource belongs to another execution")
    run("docker", "network", "create", "--subnet", "172.31.0.0/24", NETWORK)
    for name in VOLUMES:
        run("docker", "volume", "create", name)
    run(*compose, "up", "-d", "--build", timeout=600)
    label = run("docker", "inspect", "--format", '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST)
    if label.strip() != f"{HOST} {PROJECT}":
        raise ValueError("The Compose container does not match the qualification host")
    for _ in range(40):
        ready = subprocess.run(["docker", "exec", HOST, "docker", "info", "--format", "{{.ServerVersion}}"],
                               capture_output=True, timeout=15, check=False)
        if ready.returncode == 0:
            return
        time.sleep(2)
    raise ValueError("The nested Docker engine did not become ready")


def bootstrap(root, revision, version, installer, helpers, wyvern, stage, output, *, exact=None, oldest=None):
    from hosted_update_discovery import API_LOCATION, PEER, await_catalog

    fixture = root / ".local" / "host-fixture"
    fixture.mkdir(mode=0o700, parents=True)
    key = fixture / "mastermind-signing.key"
    run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(key))
    key.chmod(0o600)
    run("openssl", "pkey", "-in", str(key), "-pubout", "-out", str(fixture / "mastermind.pem"))
    run("docker", "exec", HOST, "install", "-d", "-m", "0755", RELEASE_TRANSPORT)
    if exact is None:
        print(run(sys.executable, "scripts/integration/build_host_candidate.py", version,
                  "--servitor-installer", str(installer), "--host-helper-bundles", str(helpers),
                  "--wyvern-bundle", str(wyvern), "--component-inputs", ".local/verify-components",
                  "--verified-ci", f"artifacts/ci/{revision}/result.json", timeout=1200), end="", flush=True)
    else:
        registry, expected = exact
        from hosted_exact_bundle import stage_exact

        stage_exact(root, registry, expected, revision, version, installer, helpers, wyvern, fixture, stage, output)
    servitor_version = pin(root, "servitor.version")
    if oldest:
        from hosted_oldest_supported import stage_previous

        previous_dir = stage_previous(oldest, fixture)
        previous = json.loads((previous_dir / "mastermind-release.json").read_bytes())
        version = previous["version"]
        revision = previous["mastermind"]["source_sha"]
        servitor_version = previous["mastermind"]["dependencies"]["servitor"]
    local = fixture / ("release-" + version) / "mastermind-release.json"
    manifest = json.loads(local.read_bytes())
    staged = {"schema": "mastermind.hosted-signed-fixture.v1", "revision": revision, "state": "STAGED",
              "manifest_sha256": digest(local), "components": manifest["mastermind"]["components"],
              "servitor": manifest["mastermind"]["dependencies"]["servitor"]}
    (output / "bundle.json").write_text(json.dumps(staged, indent=2) + "\n", encoding="utf-8")
    release_path = f"{RELEASE_TRANSPORT}/psewdon1m-exocortex/mastermind/releases/download/mastermind-v{version}"
    cert, tls_key = stage / "transport.crt", stage / "transport.key"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", str(tls_key),
        "-out", str(cert), "-subj", "/CN=github.com", "-addext", f"subjectAltName=DNS:github.com,DNS:{PEER}",
        "-addext", "basicConstraints=critical,CA:TRUE")
    tls_key.chmod(0o600)
    run("docker", "exec", HOST, "mkdir", "-m", "0700", FIXTURE_ORIGIN)
    run("docker", "cp", str(cert), f"{HOST}:{FIXTURE_ORIGIN}/transport.crt")
    run("docker", "cp", str(tls_key), f"{HOST}:{FIXTURE_ORIGIN}/transport.key")
    publication = stage / WYVERN_PUBLICATION
    wyvern_release = json.loads(publication.read_bytes())
    wyvern_route = f"/repos/{WYVERN_REPOSITORY}/releases/tags/{wyvern_release['tag_name']}"
    discovery_root = RELEASE_TRANSPORT + "/mastermind-api"
    run("docker", "exec", HOST, "install", "-d", "-m", "0755", discovery_root)
    run("docker", "cp", str(publication), f"{HOST}:{discovery_root}/{WYVERN_PUBLICATION}")
    gateway = stage / "qualification-release.conf"
    tls = f"ssl_certificate {FIXTURE_ORIGIN}/transport.crt; ssl_certificate_key {FIXTURE_ORIGIN}/transport.key;\n"
    gateway.write_text(
        "server { listen 443 ssl; server_name github.com; access_log off;\n"
        + tls + f"root {RELEASE_TRANSPORT}; location / {{ try_files $uri =404; }} }}\n"
        + f"server {{ listen 443 ssl; server_name {PEER}; access_log off; default_type application/json;\n"
        + tls
        + f"location = {wyvern_route} {{ alias {discovery_root}/{WYVERN_PUBLICATION}; }}\n"
        + f"location = {API_LOCATION} {{ alias {discovery_root}/index.json; }}\n"
        + f"location ~ ^{API_LOCATION}/tags/(mastermind-v[0-9]+\\.[0-9]+\\.[0-9]+)$"
        + f" {{ alias {discovery_root}/$1.json; }}\n"
        + "location / { return 404; } }\n", encoding="utf-8",
    )
    run("docker", "cp", str(gateway), f"{HOST}:/etc/nginx/conf.d/qualification-release.conf")
    run("docker", "cp", str(cert), f"{HOST}:/usr/local/share/ca-certificates/mastermind-qualification-release.crt")
    run("docker", "exec", HOST, "sh", "-ec", 'printf "\\n127.0.0.1 github.com api.github.com\\n" >> /etc/hosts; '
        "update-ca-certificates; nginx -t; systemctl reload-or-restart nginx")
    if await_catalog(wyvern_route) != wyvern_release:
        raise ValueError("The disposable host sees a different published Wyvern release")
    (output / WYVERN_PUBLICATION).write_bytes(publication.read_bytes())
    hosted_bootstrap = run("docker", "exec", HOST, "sh", release_path + "/bootstrap.sh", timeout=180)
    (output / "bootstrap.log").write_text(hosted_bootstrap, encoding="utf-8")
    installation = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/installation.json"))
    remote = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/mastermind-release.json"))
    if (installation["state"] != "PREPARED" or remote != manifest
            or remote["mastermind"]["source_sha"] != revision
            or remote["mastermind"]["dependencies"]["servitor"] != servitor_version):
        raise ValueError("The signed bootstrap did not prepare the exact verified candidate")
    if run("docker", "exec", HOST, "docker", "ps", "-aq").strip():
        raise ValueError("The prepare phase started application containers")
    result = {"schema": "mastermind.hosted-bootstrap.v1", "status": "PASS", "state": installation["state"],
              "revision": revision, "version": version, "manifest_sha256": digest(local),
              "components": remote["mastermind"]["components"], "servitor": servitor_version}
    return result


def wyvern_diagnosis(output, prepared):
    def observe(*args):
        try:
            result = subprocess.run(["docker", "exec", HOST, *args], check=False, capture_output=True,
                                    timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout[:65536].decode("utf-8", errors="replace") if result.returncode == 0 else ""

    states = {
        "LoadState": {"loaded", "not-found", "masked", "error", "bad-setting", "stub"},
        "ActiveState": {"active", "inactive", "failed", "activating", "deactivating", "reloading"},
        "SubState": {"dead", "running", "exited", "failed", "auto-restart", "start", "start-pre", "start-post",
                     "stop", "stop-sigterm", "stop-sigkill", "stop-post", "final-sigterm", "final-sigkill"},
        "Result": {"success", "resources", "protocol", "timeout", "exit-code", "signal", "core-dump", "watchdog",
                   "start-limit-hit", "oom-kill", "exec-condition"},
    }
    counters = {"ExecMainStatus", "NRestarts"}
    requested = ",".join(sorted(states.keys() | counters))
    unit = {}
    for line in observe("systemctl", "show", "wyvern.service", "--property=" + requested).splitlines():
        key, _, value = line.partition("=")
        if value in states.get(key, ()):
            unit[key] = value
        elif key in counters and re.fullmatch(r"[0-9]{1,8}", value):
            unit[key] = int(value)
    container = observe("docker", "inspect", "--format",
                        "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}", "exocortex-wyvern").strip()
    if not re.fullmatch(r"(created|running|paused|restarting|removing|exited|dead) [0-9]{1,3} (true|false)", container):
        container = "unavailable"
    transaction = observe("head", "-c", "65536", "/var/lib/updater/components/wyvern/transaction.json")
    try:
        phase = json.loads(transaction).get("phase")
    except (AttributeError, ValueError):
        phase = None
    if not isinstance(phase, str) or phase not in {"prepared", "stopping", "activating", "completed", "failed",
                                                     "rollback_failed", "rolled_back"}:
        phase = "unavailable"
    journal = observe("journalctl", "--namespace=wyvern", "--unit=wyvern.service", "--no-pager", "-n", "35", "-o", "cat")
    checks = {
        "image_pull": ("error pulling", "failed to resolve reference", "manifest unknown", "layer does not exist"),
        "dns": ("temporary failure in name resolution", "no such host", "server misbehaving"),
        "permission": ("permission denied", "operation not permitted"),
        "active_socket": ("endpoint is still active", "address already in use"),
        "process": ("main process exited", "failed with result"),
    }
    signals = [kind for kind, phrases in checks.items() if any(phrase in journal.lower() for phrase in phrases)]
    receipt = {"schema": "mastermind.hosted-install-diagnosis.v1", "status": "FAIL", "revision": prepared["revision"],
               "manifest_sha256": prepared["manifest_sha256"], "unit": unit, "container": container,
               "transaction_phase": phase, "known_failure_signals": signals}
    (output / "wyvern-install-diagnosis.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def install(stage, manifests, prepared, saturn_release=None, *, output=None):
    from hosted_install_producers import domain, launch_producers

    cert, private, credentials = launch_producers(manifests, stage, recovery_material=saturn_release is not None)
    saturn, saturn_address, authority = None, "", cert
    if saturn_release:
        from hosted_saturn_fixture import launch_saturn
        saturn = launch_saturn(stage / "saturn", saturn_release, cert, credentials)
        saturn_address = saturn[2]
        authority = stage / "producers-and-saturn.crt"
        authority.write_bytes(cert.read_bytes() + saturn[0].read_bytes())
    fixture = "/opt/mastermind-qualification-producers"
    run("docker", "exec", HOST, "install", "-d", "-m", "0700", fixture)
    run("docker", "exec", HOST, "install", "-d", "-m", "0750", "/etc/exocortex")
    for name, target in (("mastermind-machine", fixture + "/kernel.token"),
                         ("servitor-machine", "/etc/exocortex/updater-kernel.token")):
        file = private / name
        file.write_text(credentials[name], encoding="ascii")
        file.chmod(0o600)
        run("docker", "cp", str(file), f"{HOST}:{target}")
        run("docker", "exec", HOST, "chown", "0:0", target)
        run("docker", "exec", HOST, "chmod", "0600", target)
        if run("docker", "exec", HOST, "stat", "-c", "%u:%g:%a", target).strip() != "0:0:600":
            raise ValueError("The fixture credential is not a root-owned private file")
    run("docker", "cp", str(authority), f"{HOST}:{fixture}/producers.crt")
    run("docker", "cp", str(cert), f"{HOST}:/usr/local/share/ca-certificates/mastermind-test-producers.crt")
    if saturn:
        run("docker", "cp", str(saturn[0]), f"{HOST}:/usr/local/share/ca-certificates/mastermind-test-saturn.crt")
    run("docker", "exec", HOST, "python3", "-c", r"""
import json
import os
import secrets
import socket
import sys
from pathlib import Path

assert socket.gethostname() == 'mastermind-qualification-host' and os.geteuid() == 0
root = Path('/opt/exocortex/mastermind')
sys.path.insert(0, str(root / 'packaging'))
from install import update_env

assert json.loads((root / 'installation.json').read_bytes())['state'] == 'PREPARED'
fixture = Path('/opt/mastermind-qualification-producers')
env_file = root / '.env'
inputs = {
    'KERNEL_URL': 'https://' + sys.argv[1], 'MASTERMIND_PUBLIC_URL': 'https://mastermind.qualification.test',
    'KERNEL_TOKEN_FILE': str(fixture / 'kernel.token'), 'TRUST_CA_FILE': str(fixture / 'producers.crt'),
}
if '\nMASTERMIND_ACCESS_KEY=\n' in env_file.read_text():
    inputs['MASTERMIND_ACCESS_KEY'] = '  qualification-' + secrets.token_urlsafe(24) + '-é  '
update_env(env_file, inputs)
with Path('/etc/hosts').open('a') as hosts:
    hosts.write('\n172.31.0.2 kernel.mastermind.test volt.mastermind.test chronos.mastermind.test\n'
                '172.31.0.3 registry.mastermind.test\n')
    if sys.argv[2]:
        hosts.write(sys.argv[2] + ' saturn.mastermind.test\n')
dns = (
    'bind-dynamic\nlisten-address=172.31.0.4,127.0.0.1\nno-resolv\nserver=127.0.0.11\n'
    'address=/kernel.mastermind.test/172.31.0.2\naddress=/volt.mastermind.test/172.31.0.2\n'
    'address=/chronos.mastermind.test/172.31.0.2\naddress=/registry.mastermind.test/172.31.0.3\n')
if sys.argv[2]:
    dns += 'address=/saturn.mastermind.test/' + sys.argv[2] + '\n'
Path('/etc/dnsmasq.d/mastermind-fixture.conf').write_text(dns)
daemon = Path('/etc/docker/daemon.json')
config = json.loads(daemon.read_text())
config.update({'dns': ['172.31.0.4'], 'insecure-registries': ['registry.mastermind.test:5000']})
daemon.write_text(json.dumps(config) + '\n')
""", domain("kernel"), saturn_address)
    run("docker", "exec", HOST, "update-ca-certificates")
    run("docker", "exec", HOST, "systemctl", "restart", "dnsmasq", "docker")
    run("docker", "exec", HOST, "sh", "-ec", "if ! command -v visudo >/dev/null; then "
        "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sudo; fi", timeout=180)

    marker = "def validate_host_binding("
    if output is not None and marker in Path("packaging/install.py").read_text(encoding="utf-8"):
        port = json.loads(run("docker", "exec", HOST, "python3", "-c", r"""
import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path

assert socket.gethostname() == 'mastermind-qualification-host'
root = Path('/opt/exocortex/mastermind')
manifest = root / 'mastermind-release.json'
assert hashlib.sha256(manifest.read_bytes()).hexdigest() == sys.argv[1]
installation = root / 'installation.json'
env_file = root / '.env'
secret = root / 'secrets/core/kernel_token'
owner = root / 'secrets/core/bootstrap_access_key'
owner_before = owner.exists()
before = installation.read_bytes(), env_file.read_bytes()
assert json.loads(before[0])['state'] == 'PREPARED' and not secret.exists()
def owned_containers():
    return subprocess.check_output(
        ['docker', 'ps', '--all', '--quiet', '--filter', 'label=com.docker.compose.project=mastermind'],
        timeout=10,
    )
assert not owned_containers()
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
    listener.bind(('127.0.0.1', 18390))
    listener.listen()
    attempt = subprocess.run(['mastermind-install', 'install'], capture_output=True, text=True, timeout=45)
    failed_output = attempt.stderr + attempt.stdout
expected = 'Host port 127.0.0.1:18390 is already in use'
known_causes = {
    'PORT_COLLISION': (expected,),
    'CONFIGURATION': ('invalid origin', 'Invalid canonical', 'ZoneInfo', 'absolute root-owned file',
                      'root-owned and private', 'exact HTTP header token', 'immutable image lock'),
    'TRUST': ('differs from signed inventory', 'signature verification', 'Environment release lock'),
    'DOCKER': ('Host command failed: docker', 'check Docker availability', 'validate prepared Compose'),
    'PROFILE': ('privilege profile', 'unsupported port', 'required credential or agent directory',
                'crosses a data boundary'),
    'INSTALL_LOCK': ('mastermind-install.lock', 'Resource temporarily unavailable'),
    'UPSTREAM': ('install signed', 'configure Servitor', 'signed Wyvern'),
}
diagnosis = [code for code, markers in known_causes.items()
             if any(marker in failed_output for marker in markers)]
containers = owned_containers().splitlines()
changed = before != (installation.read_bytes(), env_file.read_bytes())
credential = secret.exists() or owner.exists() != owner_before
passed = attempt.returncode == 1 and expected in failed_output and not any((changed, credential, containers))
print(json.dumps({'status': 'PASS' if passed else 'FAIL', 'owner': 'separate disposable host listener',
                  'address': '127.0.0.1:18390', 'credential_write': credential,
                  'containers_created': len(containers), 'state_changed': changed,
                  'installer_exit': attempt.returncode, 'installer_diagnosis': diagnosis}))
""", prepared["manifest_sha256"], timeout=65))
        port.update(revision=prepared["revision"], manifest_sha256=prepared["manifest_sha256"],
                    components=prepared["components"])
        (output / "install-port-preflight.json").write_text(json.dumps(port, indent=2) + "\n", encoding="utf-8")
        if any(port[key] for key in ("state_changed", "credential_write", "containers_created")):
            raise ValueError("The rejected installation changed its disposable host state")
        print(json.dumps(port), flush=True)
    try:
        run("docker", "exec", HOST, "mastermind-install", "install", timeout=800)
    except subprocess.CalledProcessError:
        if output is not None:
            wyvern_diagnosis(output, prepared)
        raise
    state = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/installation.json"))
    body = run("docker", "exec", HOST, "cat", HOST_ROOT + "/mastermind-release.json")
    manifest = json.loads(body)
    manifest_sha = run("docker", "exec", HOST, "sha256sum", HOST_ROOT + "/mastermind-release.json").split()[0]
    updater = state["doctor"]["dependencies"]["updater"]
    if (state["state"] not in {"OWNER_SETUP_REQUIRED", "LOCAL_READY"} or manifest_sha != prepared["manifest_sha256"]
            or manifest["mastermind"]["source_sha"] != prepared["revision"] or updater.get("status") != "PASS"
            or updater.get("version") != prepared["servitor"] or updater.get("own_head") is not True):
        raise ValueError("The signed installer did not start the exact qualified Mastermind candidate")
    receipt = {"schema": "mastermind.hosted-install.v1", "status": "PASS", "revision": prepared["revision"],
            "manifest_sha256": manifest_sha, "state": state["state"],
            "version": state["version"], "doctor": state["doctor"], "components": manifest["mastermind"]["components"],
            "producers": {role: {"version": version, "image": image} for role, (version, image) in manifests.items()}}
    if saturn_release:
        receipt["producers"]["saturn"] = saturn_release

    if output is not None:
        mounts = json.loads(run("docker", "exec", HOST, "python3", "-c", r"""
import json
import os
import socket
import stat
import subprocess
from pathlib import Path

assert socket.gethostname() == 'mastermind-qualification-host'
pid = subprocess.check_output(
    ['systemctl', 'show', '--property=MainPID', '--value', 'updater.service'], text=True, timeout=10,
).strip()
assert pid.isdigit() and int(pid) > 1
namespace_root = Path('/proc') / pid / 'root'
observed = []
for name in ('/run/exocortex', '/run/neptune', '/run/gryphon', '/run/wyvern', '/etc/exocortex',
             '/opt/exocortex'):
    visible = namespace_root / name.removeprefix('/')
    try:
        host_state, updater_state = Path(name).stat(), visible.stat()
        is_read_only = bool(os.statvfs(visible).f_flag & os.ST_RDONLY)
    except OSError as error:
        observed.append({'path': name, 'status': 'FAIL', 'errno': error.errno})
        continue
    same_inode = (updater_state.st_dev, updater_state.st_ino) == (host_state.st_dev, host_state.st_ino)
    status = 'PASS' if stat.S_ISDIR(updater_state.st_mode) and same_inode and not is_read_only else 'FAIL'
    observed.append({'path': name, 'status': status, 'same_inode': same_inode, 'read_only': is_read_only,
                     'uid': updater_state.st_uid, 'gid': updater_state.st_gid,
                     'mode': oct(stat.S_IMODE(updater_state.st_mode))})
overall = 'PASS' if all(item['status'] == 'PASS' for item in observed) else 'FAIL'
print(json.dumps({'status': overall, 'context': 'effective updater MainPID mount namespace',
                  'scope': 'host directories used by the installed Mastermind dependency profile',
                  'paths': observed}))
""", timeout=40))
        mounts.update(revision=receipt["revision"], manifest_sha256=receipt["manifest_sha256"],
                      components=receipt["components"])
        (output / "updater-mount-context.json").write_text(json.dumps(mounts, indent=2) + "\n",
                                                          encoding="utf-8")
    return receipt, saturn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="Start Mastermind with published Kernel, Volt and Chronos")
    mode.add_argument("--producers-only", action="store_true", help="Check only the published fixture producers")
    parser.add_argument("--profiles", action="store_true", help="Exercise canonical ingress, native trust and the three Backup profiles")
    parser.add_argument("--lifecycle", action="store_true", help="Exercise signed reinstall, group update and manual return")
    parser.add_argument("--fault-recovery", action="store_true", help="Restore the original operator copy after interrupting an owned update")
    parser.add_argument("--spool-transport", action="store_true", help="Exercise scoped signed Servitor backup spool transport")
    parser.add_argument("--large-handoff", action="store_true", help="Qualify a 350 MiB saved-copy round trip using the explicit large profile")
    parser.add_argument("--scheduled-pipelines", action="store_true", help="Verify scheduled archive and mirror receipts and scoped Saturn reading")
    parser.add_argument("--registry-receipt", type=Path)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--oldest-supported", action="store_true")
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        parser.error("The hosted bootstrap probe requires a disposable GitHub-hosted runner")
    if args.profiles and not (args.install or args.producers_only):
        parser.error("Select either signed installation or isolated producer diagnostics")
    if args.spool_transport and not args.install:
        parser.error("Spool transport needs a registered signed host")
    if (args.lifecycle or args.fault_recovery or args.large_handoff or args.scheduled_pipelines) and not (args.install and args.profiles):
        parser.error("Signed lifecycle exercises need installed host ingress and profiles")
    if bool(args.registry_receipt) != bool(args.manifest_sha256) or (
            args.registry_receipt and (args.producers_only or not re.fullmatch(r"[a-f0-9]{64}", args.manifest_sha256))):
        parser.error("Exact image qualification requires a registry receipt and canonical manifest SHA-256")
    if args.oldest_supported and not (args.install and args.profiles and args.registry_receipt):
        parser.error("The oldest supported release test requires both exact release bundles and installed host ingress")
    root = Path.cwd()
    if run("git", "rev-parse", "HEAD").strip() != args.revision:
        parser.error("The test source differs from the requested revision")
    version = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    args.output.mkdir(parents=True)
    args.stage.mkdir(mode=0o700)
    if not args.producers_only:
        installer, helpers, wyvern = stage_inputs(root, args.stage)
    manifests = None
    if args.install or args.producers_only:
        from hosted_install_producers import published_manifests
        manifests = published_manifests(root, args.stage / "producers")
    saturn_release = None
    if args.profiles:
        from hosted_saturn_release import stage_saturn
        saturn_release = stage_saturn(root, args.stage / "saturn")
    oldest = None
    if args.oldest_supported:
        from hosted_oldest_supported import fetch_previous

        oldest = fetch_previous(args.stage)
    os.environ.pop("GH_TOKEN", None)
    if args.producers_only:
        from hosted_install_producers import checked, launch_producers
        # The clean GitHub runner owns this unused, private Compose subnet.
        run("docker", "network", "create", "--subnet", "172.31.0.0/24", NETWORK)
        cert, _, credentials = launch_producers(manifests, args.stage)
        receipt = {"schema": "mastermind.hosted-producers.v1", "status": "PASS", "revision": args.revision,
                   "producers": {role: {"version": release, "image": image}
                                 for role, (release, image) in manifests.items()}}
        if saturn_release:
            from hosted_saturn_fixture import launch_saturn, saturn_owner
            saturn = launch_saturn(args.stage / "saturn", saturn_release, cert, credentials)
            with saturn_owner(saturn) as owner:
                checked(owner.get("/health/ready"), 200)
                checked(owner.get("/api/v1/backup-services"), 200)
            receipt["saturn"] = saturn_release
        (args.output / "producers.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(receipt), flush=True)
        return
    override = args.stage / "host-spool-tmpfs.compose.yml"
    override.write_text(f"services:\n  host:\n    shm_size: {SPOOL_TMPFS_BYTES}\n", encoding="utf-8")
    compose = ("docker", "compose", "-f", "scripts/integration/host.compose.yml", "-f", str(override))
    create_sandbox(compose)
    filesystem, blocks, block_size = run("docker", "exec", HOST, "stat", "-f", "-c", "%T %a %S", "/dev/shm").split()
    free_bytes = int(blocks) * int(block_size)
    if filesystem != "tmpfs" or free_bytes < SPOOL_TMPFS_BYTES - 8 * 1024**2:
        raise ValueError("The disposable host's verified spool tmpfs is too small")
    (args.output / "host-spool-tmpfs.json").write_text(json.dumps({
        "filesystem": filesystem, "free_bytes": free_bytes,
    }) + "\n", encoding="utf-8")
    exact = (args.registry_receipt, args.manifest_sha256) if args.registry_receipt else None
    result = bootstrap(root, args.revision, version, installer, helpers, wyvern, args.stage, args.output,
                       exact=exact, oldest=oldest)
    (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result), flush=True)
    if manifests:
        installed, saturn = install(args.stage, manifests, result, saturn_release, output=args.output)
        (args.output / "install.json").write_text(json.dumps(installed, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(installed), flush=True)
        if args.spool_transport:
            script = Path(__file__).with_name("probe_host_spool.py")
            probe = FIXTURE_ORIGIN + "/probe_host_spool.py"
            run("docker", "cp", str(script), f"{HOST}:{probe}")
            (args.output / "spool-transport.log").write_text(
                run("docker", "exec", HOST, "python3", probe, timeout=240), encoding="utf-8")
            raw = run("docker", "exec", HOST, "cat", "/opt/qualification/host-spool-bounded.json")
            spool = json.loads(raw)
            if spool["status"] != "BOUNDED_TRANSPORT_PASS" or spool["filesystem"] != "tmpfs":
                raise ValueError("Actual Servitor spool transport did not complete")
            spool.update(revision=installed["revision"], manifest_sha256=installed["manifest_sha256"],
                         components=installed["components"])
            (args.output / "spool-transport.json").write_text(json.dumps(spool, indent=2) + "\n", encoding="utf-8")
        if saturn:
            from hosted_installed_edge import exercise_edge
            from hosted_saturn_fixture import exercise_profiles
            exercise_edge(args.stage, args.output, installed)
            if oldest:
                from hosted_oldest_supported import exercise_oldest_upgrade

                exercise_profiles(saturn, args.output, installed)
                exercise_oldest_upgrade(args, installed, version, helpers)
                return
            if args.lifecycle:
                from hosted_install_repair import verify_repair
                verify_repair(args.output, installed)
            exercise_profiles(saturn, args.output, installed)
            large_sample = None
            if args.large_handoff:
                from hosted_large_handoff import seed_large_handoff
                large_sample = seed_large_handoff(args.output, installed)
                local_doctor(installed["version"])
            if args.scheduled_pipelines:
                script = Path(__file__).with_name("probe_scheduled_backup.py")
                target = FIXTURE_ORIGIN + "/probe_scheduled_backup.py"
                run("docker", "cp", str(script), f"{HOST}:{target}")
                command = ("docker", "exec", HOST, "python3", target, installed["manifest_sha256"])
                if large_sample is not None:
                    command += (large_sample["sha256"],)
                scheduled = run(*command, timeout=630)
                receipt = json.loads(scheduled.strip().splitlines()[-1])
                if receipt["status"] != "PASS":
                    raise ValueError("Signed scheduled archive and mirror did not complete")
                (args.output / "scheduled-pipelines.log").write_text(scheduled, encoding="utf-8")
                receipt.update(revision=installed["revision"], manifest_sha256=installed["manifest_sha256"],
                               components=installed["components"])
                (args.output / "scheduled-pipelines.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
            if args.lifecycle or args.large_handoff:
                from hosted_update_fixture import exercise_signed_update
                exercise_signed_update(args.stage, args.output, installed, installer, helpers, wyvern, large_sample=large_sample)
            if args.fault_recovery:
                from hosted_fault_recovery import exercise_fault_recovery
                fault = exercise_fault_recovery(args.stage, args.output, installed, installer, helpers, wyvern)
                if large_sample is not None:
                    from hosted_large_handoff import check_large_copy
                    recovered_copy = check_large_copy(fault["recovery"], large_sample)
                    proof = {key: fault[key] for key in ("status", "revision", "manifest_sha256", "components")}
                    proof.update(schema="mastermind.hosted-large-recovery.v1", attachment=large_sample,
                                 original_copy=recovered_copy)
                    (args.output / "large-recovery.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")

            if exact:
                for name in ("probe_scheduled_backup.py", "probe_host_access_key.py"):
                    source = Path(__file__).with_name(name)
                    run("docker", "cp", str(source), f"{HOST}:{FIXTURE_ORIGIN}/{name}")
                access = json.loads(run("docker", "exec", HOST, "python3",
                                        FIXTURE_ORIGIN + "/probe_host_access_key.py", installed["manifest_sha256"],
                                        timeout=110))
                access.update(revision=installed["revision"], manifest_sha256=installed["manifest_sha256"],
                              components=installed["components"])
                (args.output / "exact-access-key.json").write_text(json.dumps(access, indent=2) + "\n",
                                                                 encoding="utf-8")


if __name__ == "__main__":
    main()

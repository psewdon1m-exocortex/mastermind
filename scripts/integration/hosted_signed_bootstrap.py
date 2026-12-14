"""Prepare a signed Mastermind candidate on a disposable GitHub Linux host."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

HOST = "mastermind-qualification-host"
PROJECT = "mastermind-host-qualification"
NETWORK = "mastermind-integration_edge"
VOLUMES = (
    "mastermind-qualification-host-data", "mastermind-qualification-host-docker",
    "mastermind-qualification-registry-data",
)
FIXTURE_ORIGIN = "/opt/mastermind-qualification-transport"
HOST_ROOT = "/opt/exocortex/mastermind"


def run(*args, timeout=180):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
    if result.returncode != 0:
        print(result.stdout, end="", flush=True)
        raise subprocess.CalledProcessError(result.returncode, args)
    return result.stdout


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
    download("psewdon1m-exocortex/wyvern", "wyvern-v" + pin(root, "wyvern.version"), wyvern,
             "wyvern-release.json", "wyvern-release.json.sig.json")
    if digest(wyvern / "wyvern-release.json") != pin(root, "wyvern.sha256"):
        raise ValueError("Published Wyvern manifest differs from its pin")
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


def bootstrap(root, revision, version, installer, helpers, wyvern, stage, output):
    fixture = root / ".local" / "host-fixture"
    fixture.mkdir(mode=0o700, parents=True)
    key = fixture / "mastermind-signing.key"
    run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(key))
    key.chmod(0o600)
    run("openssl", "pkey", "-in", str(key), "-pubout", "-out", str(fixture / "mastermind.pem"))
    print(run(sys.executable, "scripts/integration/build_host_candidate.py", version,
              "--servitor-installer", str(installer), "--host-helper-bundles", str(helpers),
              "--wyvern-bundle", str(wyvern), "--component-inputs", ".local/verify-components",
              "--verified-ci", f"artifacts/ci/{revision}/result.json", timeout=1200), end="", flush=True)
    release_path = f"/opt/qualification/release-assets/psewdon1m-exocortex/mastermind/releases/download/mastermind-v{version}"
    cert, tls_key = stage / "transport.crt", stage / "transport.key"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", str(tls_key),
        "-out", str(cert), "-subj", "/CN=github.com", "-addext", "subjectAltName=DNS:github.com",
        "-addext", "basicConstraints=critical,CA:TRUE")
    tls_key.chmod(0o600)
    run("docker", "exec", HOST, "mkdir", "-m", "0700", FIXTURE_ORIGIN)
    run("docker", "cp", str(cert), f"{HOST}:{FIXTURE_ORIGIN}/transport.crt")
    run("docker", "cp", str(tls_key), f"{HOST}:{FIXTURE_ORIGIN}/transport.key")
    gateway = stage / "qualification-release.conf"
    gateway.write_text(
        "server { listen 443 ssl; server_name github.com; access_log off;\n"
        f"ssl_certificate {FIXTURE_ORIGIN}/transport.crt; ssl_certificate_key {FIXTURE_ORIGIN}/transport.key;\n"
        "root /opt/qualification/release-assets; location / { try_files $uri =404; } }\n", encoding="utf-8")
    run("docker", "cp", str(gateway), f"{HOST}:/etc/nginx/conf.d/qualification-release.conf")
    run("docker", "cp", str(cert), f"{HOST}:/usr/local/share/ca-certificates/mastermind-qualification-release.crt")
    run("docker", "exec", HOST, "sh", "-ec", 'printf "\\n127.0.0.1 github.com\\n" >> /etc/hosts; '
        "update-ca-certificates; nginx -t; systemctl reload-or-restart nginx")
    hosted_bootstrap = run("docker", "exec", HOST, "sh", release_path + "/bootstrap.sh", timeout=180)
    (output / "bootstrap.log").write_text(hosted_bootstrap, encoding="utf-8")
    installation = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/installation.json"))
    local = fixture / ("release-" + version) / "mastermind-release.json"
    remote = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/mastermind-release.json"))
    if (installation["state"] != "PREPARED" or remote != json.loads(local.read_bytes())
            or remote["mastermind"]["source_sha"] != revision
            or remote["mastermind"]["dependencies"]["servitor"] != pin(root, "servitor.version")):
        raise ValueError("The signed bootstrap did not prepare the exact verified candidate")
    if run("docker", "exec", HOST, "docker", "ps", "-aq").strip():
        raise ValueError("The prepare phase started application containers")
    result = {"schema": "mastermind.hosted-bootstrap.v1", "status": "PASS", "state": installation["state"],
              "revision": revision, "version": version, "manifest_sha256": digest(local),
              "components": remote["mastermind"]["components"], "servitor": pin(root, "servitor.version")}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        parser.error("The hosted bootstrap probe requires a disposable GitHub-hosted runner")
    root = Path.cwd()
    if run("git", "rev-parse", "HEAD").strip() != args.revision:
        parser.error("The test source differs from the requested revision")
    version = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    args.output.mkdir(parents=True)
    args.stage.mkdir(mode=0o700)
    installer, helpers, wyvern = stage_inputs(root, args.stage)
    os.environ.pop("GH_TOKEN", None)
    compose = ("docker", "compose", "-f", "scripts/integration/host.compose.yml")
    create_sandbox(compose)
    result = bootstrap(root, args.revision, version, installer, helpers, wyvern, args.stage, args.output)
    (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()

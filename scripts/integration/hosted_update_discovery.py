"""Route only Mastermind candidate discovery on an already installed disposable host."""
import json
import re
import subprocess
import time

from hosted_signed_bootstrap import HOST, HOST_ROOT, PROJECT, RELEASE_TRANSPORT, run

REPOSITORY = "psewdon1m-exocortex/mastermind"
API_LOCATION = f"/repos/{REPOSITORY}/releases"
PEER = "api.github.com"


def await_catalog(route=API_LOCATION):
    command = (
        "docker", "exec", HOST, "curl", "--fail", "--silent", "--show-error",
        "--max-time", "5", "--max-filesize", "65536", f"https://{PEER}{route}",
    )
    for attempt in range(7):
        response = subprocess.run(command, check=False, capture_output=True, timeout=8)
        if response.returncode == 0:
            return json.loads(response.stdout)
        if response.returncode != 35 or b"unrecognized name" not in response.stderr.lower():
            raise ValueError(f"Qualification discovery request failed (curl status {response.returncode})")
        if attempt < 6:
            # Nginx reload can return while the old default TLS listener still serves this name.
            time.sleep(1)
    raise ValueError("Qualification discovery did not reach its named TLS listener after Nginx reload")


def configure_discovery(stage, installed, candidate_versions):
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST).strip()
    if identity != f"{HOST} {PROJECT}":
        raise ValueError("Candidate discovery needs the disposable Compose host")
    if run("docker", "exec", HOST, "sha256sum", HOST_ROOT + "/mastermind-release.json").split()[0] != installed["manifest_sha256"]:
        raise ValueError("The start slot is not the exact signed qualification release")
    target = stage / "discovery"
    target.mkdir(mode=0o700)
    metadata = []
    for version in candidate_versions:
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
            raise ValueError("A staged candidate version must be numeric")
        tag = "mastermind-v" + version
        assets = ("mastermind-release.json", "mastermind-release.json.sig.json", "mastermind-compose.tar.gz",
                  "bootstrap.sh", "mastermind.pem", "SHA256SUMS")
        release_path = f"{RELEASE_TRANSPORT}/{REPOSITORY}/releases/download/{tag}"
        manifest = json.loads(run("docker", "exec", HOST, "cat", release_path + "/mastermind-release.json"))
        if manifest["version"] != version or manifest["service"] != "mastermind":
            raise ValueError("The staged release name differs from the signed manifest")
        run("docker", "exec", HOST, "/bin/sh", "-ec",
            'asset_dir=$1; shift; for asset; do test -f "$asset_dir/$asset"; done', "fixture", release_path, *assets)
        publication = {"tag_name": tag, "draft": False, "prerelease": False,
                       "assets": [{"name": name, "browser_download_url":
                                   f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"}
                                  for name in sorted(assets)]}
        metadata.append(publication)
        (target / (tag + ".json")).write_text(json.dumps(publication), encoding="utf-8")
    (target / "index.json").write_text(json.dumps(metadata), encoding="utf-8")
    publication_root = RELEASE_TRANSPORT + "/mastermind-api"
    for path in (target / "index.json", *(target / (item["tag_name"] + ".json") for item in metadata)):
        run("docker", "cp", str(path), f"{HOST}:{publication_root}/{path.name}")
    observed = await_catalog()
    if observed != metadata:
        raise ValueError("Updater fixture is seeing a different candidate inventory")
    run("docker", "exec", HOST, "systemctl", "restart", "updater")
    return [item["tag_name"] for item in observed]

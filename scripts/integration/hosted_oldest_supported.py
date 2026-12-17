"""Test the exact oldest stable image group and Vault through a signed update."""
import json
import shutil
import sys
from pathlib import Path

from hosted_signed_bootstrap import FIXTURE_ORIGIN, HOST, digest, download, pin, run
from hosted_update_discovery import configure_discovery
from hosted_update_fixture import verify_update_receipt

REPOSITORY = "psewdon1m-exocortex/mastermind"
PREVIOUS = "0.1.0"
MANIFEST_SHA256 = "caba11525b3c81716cef55277298a53744ae84fb496d16bbcb670b6976e7344c"


def fetch_previous(stage):
    target = stage / "oldest-published"
    download(REPOSITORY, "mastermind-v" + PREVIOUS, target, "mastermind-release.json",
             "mastermind-release.json.sig.json", "mastermind-compose.tar.gz", "mastermind.pem")
    return target


def stage_previous(published, fixture):
    root = Path.cwd()
    sys.path.insert(0, str(root / "packaging"))
    sys.path.insert(0, str(root / "scripts"))
    from build_release import bootstrap, sign
    from release_verify import verify

    path = published / "mastermind-release.json"
    if digest(path) != MANIFEST_SHA256:
        raise ValueError("Published Mastermind 0.1.0 manifest differs from the compatibility floor")
    manifest = verify(path, published / "mastermind-release.json.sig.json", published / "mastermind.pem")
    bundle = "mastermind-compose.tar.gz"
    base = f"https://github.com/{REPOSITORY}/releases/download/mastermind-v{PREVIOUS}"
    if manifest["version"] != PREVIOUS or manifest["compose_bundle"] != {
            "url": f"{base}/{bundle}", "sha256": digest(published / bundle)}:
        raise ValueError("Published Mastermind 0.1.0 bundle differs from the signed manifest")
    previous = fixture / ("release-" + PREVIOUS)
    previous.mkdir(mode=0o700)
    for name in (path.name, bundle):
        shutil.copyfile(published / name, previous / name)
    public = (fixture / "mastermind.pem").read_bytes()
    (previous / "mastermind.pem").write_bytes(public)
    (previous / "bootstrap.sh").write_text(bootstrap(base, public, PREVIOUS), newline="\n")
    names = (path.name, bundle, "mastermind.pem", "bootstrap.sh")
    (previous / "SHA256SUMS").write_text("".join(f"{digest(previous / name)}  {name}\n" for name in names))
    sign(previous / path.name, fixture / "mastermind-signing.key")
    run(sys.executable, "scripts/integration/prepare_release_transport.py", "--mastermind-only")
    run("docker", "cp", str(fixture / "release-assets") + "/.", HOST + ":/opt/qualification/release-assets/")
    return previous


def exercise_oldest_upgrade(args, installed, version, helpers):
    installer = FIXTURE_ORIGIN + "/upgrade-servitor"
    worker = FIXTURE_ORIGIN + "/upgrade-backup"
    for source, target in ((args.stage / "verified-installer", installer), (helpers / "servitor-backup", worker)):
        run("docker", "exec", HOST, "install", "-d", "-m", "0700", target)
        run("docker", "cp", str(source) + "/.", f"{HOST}:{target}/")
    run("docker", "exec", HOST, "sh", installer + "/install.sh", "--install-host",
        installer + "/updater-linux-amd64", timeout=150)
    run("docker", "exec", HOST, "servitor", "backup", "upgrade", "--payload", worker, timeout=180)
    if run("docker", "exec", HOST, "servitor", "version").strip() != pin(Path.cwd(), "servitor.version"):
        raise ValueError("The host did not enter the required signed Servitor version")
    if configure_discovery(args.stage, installed, [PREVIOUS, version]) != [
            "mastermind-v" + PREVIOUS, "mastermind-v" + version]:
        raise ValueError("The compatibility fixture has a different release inventory")
    command = ("node", "scripts/probe_host_update.cjs", version)
    (args.output / "oldest-supported-update.log").write_text(run(*command, timeout=1250), encoding="utf-8")
    receipt = verify_update_receipt(Path(f"artifacts/host-update-{version}.json"), version,
                                    PREVIOUS, args.manifest_sha256)
    registry = json.loads(args.registry_receipt.read_bytes())
    proof = {"status": "PASS", "revision": args.revision, "manifest_sha256": args.manifest_sha256,
             "components": registry["components"], "previous_version": PREVIOUS,
             "previous_manifest_sha256": MANIFEST_SHA256, "update": receipt}
    (args.output / "oldest-supported-update.json").write_text(json.dumps(proof, indent=2) + "\n")

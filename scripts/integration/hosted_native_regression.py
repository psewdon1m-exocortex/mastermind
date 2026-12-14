"""Run the bounded native regression against the exact verified Core and Runtime images."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hosted_signed_bootstrap import run

PROJECT = "mastermind-runtime-soak-hosted"
FIXTURE = "runtime-soak-hosted"
PORT = "18394"
OUTPUT = Path("artifacts/native-runtime-hosted")
COMPOSE = ("docker", "compose", "-f", "scripts/integration/soak.compose.yml")


def qualified_images(revision):
    result = json.loads((Path("artifacts/ci") / revision / "result.json").read_bytes())
    if result.get("revision") != revision or result.get("status") != "PASS":
        raise ValueError("Native regression requires the exact successful image CI")
    images = {role: result["images"][role] for role in ("core", "runtime")}
    if any(not re.fullmatch(r"sha256:[a-f0-9]{64}", image) for image in images.values()):
        raise ValueError("Native regression requires complete tested image references")
    return images


def run_native(revision):
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise ValueError("The native regression requires the disposable hosted runner")
    images = qualified_images(revision)
    producer = Path(".local") / FIXTURE
    browser = Path(".local") / (FIXTURE + "-browser")
    if producer.exists() or browser.exists() or OUTPUT.exists():
        raise ValueError("Another run owns the native fixture directory")
    if run("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}").strip():
        raise ValueError("Another run owns the native Compose project")
    run(sys.executable, "scripts/integration/prepare_soak.py", "--name", FIXTURE)
    (browser / "core").mkdir(parents=True, mode=0o700)
    owner = browser / "core/bootstrap_access_key"
    shutil.copyfile(producer / "core/bootstrap_access_key", owner)
    owner.chmod(0o600)
    run("docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--user", "0:0",
        "--mount", f"type=bind,source={producer.resolve()},target=/fixture",
        "--entrypoint", "python", images["core"], "-c",
        "from pathlib import Path; import os; root=Path('/fixture'); "
        "[(os.chown(file, 10001, 10001)) for file in root.rglob('*')]")
    # Compose accepts a local tag. Confirm the created containers retain these exact IDs.
    tags = {role: f"mastermind-hosted-native-{role}:{revision}" for role in images}
    for role, image in images.items():
        run("docker", "tag", image, tags[role])
    env = {**os.environ, "SOAK_PROJECT": PROJECT, "SOAK_CREDENTIAL_ROOT": str(producer.resolve()), "SOAK_PORT": PORT,
           "SOAK_CORE_IMAGE": tags["core"], "SOAK_RUNTIME_IMAGE": tags["runtime"], "SOAK_OUTPUT": OUTPUT.as_posix()}
    try:
        subprocess.run([*COMPOSE, "up", "-d", "--no-build", "--wait", "--wait-timeout", "180"],
                       env=env, check=True, timeout=230)
        subprocess.run(["node", "scripts/native_runtime_regression.cjs", "--trust-generated-fixture", "--close-first-settings"],
                       env={**env, "SOAK_CREDENTIAL_ROOT": browser.as_posix()}, check=True, timeout=960)
    finally:
        subprocess.run([*COMPOSE, "down"], env=env, check=True, timeout=90)
    result = json.loads((OUTPUT / "result.json").read_bytes())
    if (result["revision"] != revision or result["status"] != "PASS"
            or {container["name"]: container["image"] for container in result["containers"]} != images):
        raise ValueError("The executed native regression differs from the tested image IDs")
    return result


if __name__ == "__main__":
    run_native(sys.argv[1])

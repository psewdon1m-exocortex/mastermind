"""Run the bounded native regression against the exact verified Core and Runtime images."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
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


def wait_for_owner_readiness(owner):
    # Compose health only establishes that the HTTP server is live. Core indexes
    # the seeded Vault and initializes owner authentication after startup.
    origin = f"http://localhost:{PORT}"
    endpoint = f"http://127.0.0.1:{PORT}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last = "no response"
    until = time.monotonic() + 80
    while time.monotonic() < until:
        try:
            with opener.open(endpoint + "/readyz", timeout=2) as response:
                if response.status == 200:
                    break
        except (urllib.error.URLError, ConnectionError, TimeoutError) as error:
            last = str(error)
        time.sleep(1)
    else:
        raise ValueError("Native Core readiness did not settle: " + last)
    login = urllib.request.Request(endpoint + "/api/auth/login", method="POST",
                                   headers={"Origin": origin, "Content-Type": "application/json"},
                                   data=json.dumps({"access_key": owner.read_text("utf-8")}).encode())
    try:
        with opener.open(login, timeout=8) as response:
            if response.status != 200:
                raise ValueError(f"Native owner session did not initialize: HTTP {response.status}")
    except urllib.error.HTTPError as error:
        answer = json.loads(error.read(4096))
        code = answer.get("error", {}).get("code", "")
        raise ValueError(f"Native owner session did not initialize: HTTP {error.code} {code}") from None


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
        wait_for_owner_readiness(owner)
        subprocess.run(["node", "scripts/native_runtime_regression.cjs", "--trust-generated-fixture", "--close-first-settings"],
                       env={**env, "SOAK_CREDENTIAL_ROOT": browser.as_posix()}, check=True, timeout=960)
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        if not (OUTPUT / "result.json").exists():
            (OUTPUT / "result.json").write_text(json.dumps({"status": "FAIL", "revision": revision,
                                                             "message": str(error)}, indent=2) + "\n", encoding="utf-8")
        try:
            process = subprocess.run(
                ["docker", "exec", PROJECT + "-core-1", "python", "-c",
                 "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:18390/readyz',timeout=5).status)"],
                capture_output=True, text=True, check=False, timeout=12,
            )
            diagnosis = process.stdout + process.stderr
        except (OSError, subprocess.TimeoutExpired) as diagnostic_error:
            diagnosis = str(diagnostic_error)
        (OUTPUT / "core-loopback-diagnosis.log").write_text(diagnosis, encoding="utf-8")
        raise
    finally:
        subprocess.run([*COMPOSE, "down"], env=env, check=True, timeout=90)
    result = json.loads((OUTPUT / "result.json").read_bytes())
    if (result["revision"] != revision or result["status"] != "PASS"
            or {container["name"]: container["image"] for container in result["containers"]} != images):
        raise ValueError("The executed native regression differs from the tested image IDs")
    return result


if __name__ == "__main__":
    run_native(sys.argv[1])

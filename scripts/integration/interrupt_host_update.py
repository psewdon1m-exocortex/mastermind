"""Kill only the disposable host Updater after a signed fault candidate writes."""
import argparse
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

if socket.gethostname() != "mastermind-qualification-host" or os.geteuid() != 0:
    raise SystemExit("The interruption probe requires the disposable qualification host")
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("version", nargs="?", default="0.0.5")
version = parser.parse_args().version
if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
    parser.error("Supply the exact numeric fault fixture version")
releases = Path("/opt/qualification/release-assets/psewdon1m-exocortex/mastermind/releases/download")
manifest = json.loads((releases / ("mastermind-v" + version) / "mastermind-release.json").read_text())
if manifest.get("service") != "mastermind" or manifest.get("version") != version:
    raise SystemExit("The staged fault candidate has a different identity")
image = manifest["mastermind"]["components"]["core"]
deadline = time.monotonic() + 300
while time.monotonic() < deadline:
    for path in Path("/var/lib/updater/jobs").glob("*.json"):
        job = json.loads(path.read_text())
        if job.get("service") != "mastermind" or job.get("head_id") != "mastermind" or job.get("version") != version or job.get("state") != "APPLYING" or job.get("mutation_started") is not True:
            continue
        ids = subprocess.check_output(["docker", "ps", "--filter", "label=com.docker.compose.project=mastermind", "--filter", "label=com.docker.compose.oneoff=True", "-q"], text=True).split()
        for identifier in ids:
            actual = subprocess.check_output(["docker", "inspect", "--format", "{{.Config.Image}}", identifier], text=True).strip()
            if actual != image:
                continue
            check = subprocess.run(["docker", "exec", identifier, "python", "-c", "from pathlib import Path; assert Path('/data/vault/current/Qualification rejected candidate.md').is_file()"], capture_output=True, check=False)
            if check.returncode:
                continue
            pid = subprocess.check_output(["systemctl", "show", "--property=MainPID", "--value", "updater"], text=True).strip()
            subprocess.run(["systemctl", "kill", "--kill-whom=main", "--signal=SIGKILL", "updater"], check=True)
            print(json.dumps({"status": "INJECTED", "version": version, "job_id": job["id"], "previous_pid": pid, "candidate_write_observed": True}), flush=True)
            recovery_deadline = time.monotonic() + 300
            last = None
            while time.monotonic() < recovery_deadline:
                result = json.loads(path.read_text())
                pending = result.get("recovery_pending") is True
                if result["state"] in ("ROLLED_BACK", "ROLLBACK_FAILED", "COMPLETED", "FAILED"):
                    running = subprocess.check_output(["docker", "ps", "--filter", "id=" + identifier, "-q"],
                                                      text=True, timeout=15).strip()
                    observation = {"state": result["state"], "job_id": result["id"], "request_id": result["request_id"],
                                   "recovery_pending": pending, "migration_stopped": not running}
                    if observation != last:
                        print(json.dumps(observation), flush=True)
                        last = observation
                    if result["state"] == "ROLLED_BACK":
                        raise SystemExit(0)
                    if not pending:
                        raise SystemExit(1)
                time.sleep(1)
            raise SystemExit("Recovery deadline")
    time.sleep(0.25)
raise SystemExit("The exact owned fault-candidate mutation was not observed; nothing killed")

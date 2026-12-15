"""Exercise the larger saved-copy profile on the registered disposable host."""
import json
import re
from pathlib import Path

from hosted_signed_bootstrap import HOST, HOST_ROOT, PROJECT, run

MINIMUM_BYTES = 350 * 1024**2
LIMIT_BYTES = 512 * 1024**2
# Core reserves four copies of its estimate, including a 16 MiB baseline, plus 32 MiB.
MINIMUM_STAGING_BYTES = (MINIMUM_BYTES + 16 * 1024**2) * 4 + 32 * 1024**2
LARGE_ATTACHMENT = "/data/vault/current/Host qualification.bin"
CONFIGURE = r"""
import hashlib
import os
import socket
import stat
import sys
import tempfile
from pathlib import Path

limit, expected = sys.argv[1:]
assert socket.gethostname() == 'mastermind-qualification-host' and os.geteuid() == 0
base = Path('/opt/exocortex/mastermind')
assert hashlib.sha256((base/'mastermind-release.json').read_bytes()).hexdigest() == expected

env = base/'.env'
edge = Path('/etc/nginx/conf.d/mastermind-edge.conf')
setting = b'MASTERMIND_MAX_UPDATE_BYTES='
old_rule = (b'    location ~ ^/api/owner/updates/[a-f0-9]+/saved-backup$ {\n'
            b'        client_max_body_size 128m;')
new_rule = old_rule.replace(b'128m;', limit.encode() + b';')

def ordinary(path):
    meta = path.lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_nlink != 1:
        raise ValueError(f"Expected one root-owned regular file for the owned profile: {path.name}")
    return meta

def write(path, value, mode):
    fd, raw = tempfile.mkstemp(prefix='.qualification-capacity-', dir=path.parent)
    temporary = Path(raw)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(mode))
            stream.write(value)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

old_env = ordinary(env)
old_edge = ordinary(edge)
assert stat.S_IMODE(old_env.st_mode) == 0o600
env_bytes = env.read_bytes()
edge_bytes = edge.read_bytes()
assert not any(line.startswith(setting) for line in env_bytes.splitlines())
assert edge_bytes.count(old_rule) == 1
write(edge, edge_bytes.replace(old_rule, new_rule), old_edge.st_mode)
write(env, env_bytes.rstrip(b'\n') + b'\n' + setting + limit.encode() + b'\n', old_env.st_mode)
"""


def seed_large_handoff(output, installed):
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST).strip()
    if identity != f"{HOST} {PROJECT}":
        raise ValueError("Large handoff requires the disposable qualification host")
    manifest = installed["manifest_sha256"]
    run("docker", "exec", HOST, "python3", "-c", CONFIGURE, str(LIMIT_BYTES), manifest)
    run("docker", "exec", HOST, "nginx", "-t")
    run("docker", "exec", HOST, "systemctl", "reload", "nginx")
    run("docker", "exec", HOST, "docker", "compose", "--env-file", HOST_ROOT + "/.env",
        "--project-directory", HOST_ROOT, "-f", HOST_ROOT + "/compose.production.yaml",
        "up", "-d", "--no-deps", "--force-recreate", "--no-build", "--wait", "--wait-timeout", "120", "core", timeout=160)
    run("docker", "exec", HOST, "curl", "--fail", "--silent", "--show-error", "--retry", "6",
        "--retry-all-errors", "--retry-max-time", "45", "--max-time", "6",
        "http://127.0.0.1:18390/readyz", timeout=55)
    local = ("docker", "exec", HOST, "docker", "exec", "mastermind-core-1")
    filesystem, blocks, block_size = run(*local, "stat", "-f", "-c", "%T %a %S", "/run/mastermind-update").split()
    free_bytes = int(blocks) * int(block_size)
    if filesystem != "tmpfs" or free_bytes < MINIMUM_STAGING_BYTES:
        raise ValueError("Core needs enough verified private tmpfs for the snapshot and packing files")
    actual = run(*local, "printenv", "MASTERMIND_MAX_UPDATE_BYTES").strip()
    if actual != str(LIMIT_BYTES):
        raise ValueError("The installed container did not adopt the explicit 512 MiB profile")
    script = Path("scripts/integration/seed_host_vault.py").read_text(encoding="utf-8")
    evidence = json.loads(run(*local, "python", "-c", script, timeout=180))
    if (evidence["fixture"] != Path(LARGE_ATTACHMENT).name or evidence["size"] != MINIMUM_BYTES
            or not re.fullmatch(r"[a-f0-9]{64}", evidence["sha256"])):
        raise ValueError("The generated test attachment does not match the declared profile")
    evidence["staging_free_bytes"] = free_bytes
    (output / "large-seed.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return evidence


def check_large_copy(receipt, marker):
    copies = [event for event in receipt["events"] if event["phase"] == "OPERATOR_COPY_VERIFIED"]
    if (len(copies) != 1 or copies[0]["request_id"] != receipt["state"]["request_id"]
            or not MINIMUM_BYTES <= copies[0]["size"] < LIMIT_BYTES
            or not re.fullmatch(r"[a-f0-9]{64}", copies[0]["sha256"])):
        raise ValueError("The verified operator copy did not carry the expected large full archive")
    checksum = run("docker", "exec", HOST, "docker", "exec", "mastermind-core-1",
                   "sha256sum", LARGE_ATTACHMENT, timeout=90).split()[0]
    if checksum != marker["sha256"]:
        raise ValueError("The group transition did not retain the exact large attachment")
    return copies[0]

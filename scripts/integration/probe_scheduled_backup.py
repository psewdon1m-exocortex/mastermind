"""A scheduled archive and mirror test for the disposable signed qualification host."""
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

ROOT = Path("/opt/exocortex/mastermind")
REGISTRY = Path("/var/lib/neptune/projects.json")
BACKUP_UNIT = "servitor-backup.service"
ORIGIN = "https://mastermind.qualification.test"
NOTE = "Scheduled qualification café.md"
CONTENT = "# Scheduled qualification\n\nA signed archive and a scoped mirror from the same generation.\n"
MIRROR_ROOT = "root/# mastermind"
BASENAME = MIRROR_ROOT + "/" + NOTE
LARGE_BASENAME = MIRROR_ROOT + "/Host qualification.bin"
LARGE_BYTES = 350 * 1024**2


def core(method, route, *, headers=None, value=None, digest_bytes=None):
    connection = http.client.HTTPConnection("127.0.0.1", 18390, timeout=35)
    try:
        body = None if value is None else json.dumps(value)
        combined = {"Host": "mastermind.qualification.test", "Origin": ORIGIN, **(headers or {})}
        if body is not None:
            combined["Content-Type"] = "application/json"
        connection.request(method, route, body, combined)
        response = connection.getresponse()
        if digest_bytes is not None:
            if response.status != 200 or response.getheader("Content-Length") != str(digest_bytes):
                raise ValueError(f"The Reader did not advertise the complete attachment (HTTP {response.status})")
            digest, count = hashlib.sha256(), 0
            for block in iter(lambda: response.read(1024**2), b""):
                count += len(block)
                if count > digest_bytes:
                    raise ValueError("The Reader exceeded the expected attachment size")
                digest.update(block)
            if count != digest_bytes:
                raise ValueError("The Reader delivered an incomplete attachment")
            data = digest.hexdigest()
        else:
            data = response.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                raise ValueError("The fixture expected a bounded response")
        return response.status, response.getheaders(), data
    finally:
        connection.close()


def decode(response, expected):
    status, _, body = response
    if status != expected:
        raise ValueError(f"Core contract returned HTTP {status}, expected {expected}")
    return json.loads(body)


def verify_encrypted_mirror():
    token = (ROOT / "secrets/core/neptune_export_token").read_text(encoding="utf-8").strip()
    headers = {"Authorization": f"Bearer {token}", "X-Neptune-Purpose": "mirror"}
    route = "/api/internal/neptune/mirror"
    status, _, body = core("POST", route, headers=headers)
    if status != 426 or json.loads(body)["error"]["code"] != "MIRROR_ENCRYPTION_REQUIRED":
        raise ValueError("The mirror route accepted a client that did not negotiate encryption")

    connection = http.client.HTTPConnection("127.0.0.1", 18390, timeout=180)
    try:
        protocol = "aes-gcm-hkdf-v1"
        connection.request("POST", route, headers={**headers,
            "X-Mastermind-Mirror-Encryption": protocol, "X-Mastermind-Mirror-Nonce": secrets.token_hex(16)})
        response = connection.getresponse()
        if (response.status != 200 or response.getheader("X-Mastermind-Mirror-Encryption") != protocol
                or response.getheader("Content-Type") != "application/vnd.exocortex.mastermind-mirror"
                or response.read(1) != b"\x28"):
            raise ValueError("Mastermind did not return the negotiated encrypted mirror framing")
    finally:
        connection.close()
    return {"protocol": protocol, "downgrade_status": status}


def owner_session():
    request = {"access_key": (ROOT / "secrets/core/bootstrap_access_key").read_text(encoding="utf-8")}
    response = core("POST", "/api/auth/login", value=request)
    if response[0] == 429:
        # The preceding browser probes share the owner's login window.
        time.sleep(61)
        response = core("POST", "/api/auth/login", value=request)
    login = decode(response, 200)
    cookies = SimpleCookie()
    for name, value in response[1]:
        if name.lower() == "set-cookie":
            cookies.load(value)
    if not cookies:
        raise ValueError("Owner settings login did not return its cookies")
    return {"Cookie": "; ".join(name + "=" + item.value for name, item in cookies.items()),
            "X-CSRF-Token": login["csrf"]}

def state():
    return json.loads(subprocess.check_output(
        ["docker", "exec", "mastermind-core-1", "mastermind", "replication", "status"], timeout=35))


def wait_for(accept, timeout=150):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            current = state()
        except subprocess.CalledProcessError:
            time.sleep(2)
            continue
        if accept(current):
            return current
        time.sleep(2)
    raise ValueError("The scheduled backup fixture reached its deadline")


def set_due(projects, pipeline, revision, now):
    if len(projects) != 1 or projects[0]["projectId"] != "mastermind":
        raise ValueError("The worker registry must hold only this fixture project")
    project = projects[0]
    if project["controlRevision"] != revision or project["policyPaused"] or project.get("unlinking"):
        raise ValueError("A different or paused backup policy became current")
    side = {"archive": project, "mirror": project["mirror"]}[pipeline]
    if not side["enabled"] or datetime.fromisoformat(side["nextRunAt"]) <= now:
        raise ValueError("The fixture expected an enabled scheduled future execution")
    side["nextRunAt"] = (now - timedelta(seconds=5)).isoformat()


def qualify_due(pipeline, revision):
    # Replay a due timestamp only in this owned fixture. The signed worker still
    # performs the actual timer, snapshot, transfer and receipt paths.
    subprocess.run(["systemctl", "stop", BACKUP_UNIT], check=True, timeout=35)
    try:
        before = REGISTRY.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 1024**2:
            raise ValueError("Unexpected test worker registry")
        projects = json.loads(REGISTRY.read_bytes())
        set_due(projects, pipeline, revision, datetime.now(UTC))
        fd, temporary = tempfile.mkstemp(prefix=".owned-qualification-", dir=REGISTRY.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as draft:
                os.fchown(draft.fileno(), before.st_uid, before.st_gid)
                os.fchmod(draft.fileno(), stat.S_IMODE(before.st_mode))
                json.dump(projects, draft)
                draft.flush()
                os.fsync(draft.fileno())
            os.replace(temporary, REGISTRY)
        finally:
            Path(temporary).unlink(missing_ok=True)
    finally:
        subprocess.run(["systemctl", "start", BACKUP_UNIT], check=True, timeout=35)


def main(manifest_sha256, large_sha256=None):
    if large_sha256 is not None and re.fullmatch(r"[a-f0-9]{64}", large_sha256) is None:
        raise ValueError("The seeded attachment requires its exact SHA-256")
    if socket.gethostname() != "mastermind-qualification-host" or os.geteuid() != 0:
        raise ValueError("Scheduled Backup qualification requires the owned disposable host")
    if hashlib.sha256((ROOT / "mastermind-release.json").read_bytes()).hexdigest() != manifest_sha256:
        raise ValueError("The installed signed group differs from the test receipt")
    owner = owner_session()
    decode(core("POST", "/api/notes", headers=owner, value={"path": NOTE, "text": CONTENT}), 200)
    before = state()
    path = "/api/owner/neptune/policy"
    profile = decode(core("GET", path, headers=owner), 200)
    assert profile["schema"] == "exocortex.backup.policy.v1" and profile["archive"].get("available", True) and profile["mirror"]
    requested = decode(core("PUT", path, headers=owner, value={"kind": "schedule-all", "enabled": True,
                       "intervalHours": 1, "expectedRevision": profile["revision"], "requestId": str(uuid4())}), 200)
    revision = requested["revision"]
    observed = wait_for(lambda present: present["agent"]["project"]["applied_revision"] == revision)
    project = observed["agent"]["project"]
    assert project["enabled"] and project["mirror"]["enabled"] and project["interval_hours"] == 1
    assert project["mirror"]["interval_minutes"] == 60 and not project["policy_paused"]
    generation = before["generation"]
    mirror_transfer = verify_encrypted_mirror()
    receipts = {}
    for pipeline in ("archive", "mirror"):
        qualify_due(pipeline, revision)
        report = wait_for(lambda value, role=pipeline: (value[role]["verified_generation"] or 0) >= generation)
        receipt = report[pipeline]
        assert receipt["last_success_at"] and receipt != before[pipeline]
        receipts[pipeline] = receipt
    print(json.dumps({"event": "SCHEDULED_RECEIPTS_VERIFIED", "policy_revision": revision, "receipts": receipts}),
          flush=True)
    encoded = CONTENT.encode()
    listing = decode(core("GET", "/api/owner/resources?" + urlencode({"path": MIRROR_ROOT}), headers=owner), 200)
    if not any(item["path"] == BASENAME and item["type"] == "file" and item["size_bytes"] == len(encoded)
               for item in listing["entries"]):
        raise ValueError("The scoped Reader did not list the scheduled file in the canonical Saturn mirror")
    target = "/api/owner/resources/content?" + urlencode({"path": BASENAME})
    status, headers, body = core("GET", target, headers=owner)
    content_headers = {key.lower(): value for key, value in headers}
    if status != 200 or body != encoded or content_headers.get("content-length") != str(len(encoded)):
        raise ValueError(f"Canonical Saturn Reader full read differed (HTTP {status}, {len(body)} bytes)")
    status, headers, part = core("GET", target, headers={**owner, "Range": "bytes=3-9"})
    range_headers = {key.lower(): value for key, value in headers}
    if status != 206 or range_headers.get("content-range") != f"bytes 3-9/{len(encoded)}" or part != encoded[3:10]:
        raise ValueError(f"Canonical Saturn Reader range differed (HTTP {status}, {len(part)} bytes)")
    assert core("GET", target)[0] == 401
    proof = {"status": "PASS", "fixture": "controlled due timestamps in the disposable worker",
             "policy_revision": revision, "receipts": receipts, "reader_sha256": hashlib.sha256(body).hexdigest(),
             "range_status": status, "anonymous_status": 401, "mirror_transfer": mirror_transfer}
    if large_sha256 is not None:
        if not any(item["path"] == LARGE_BASENAME and item["type"] == "file" and item["size_bytes"] == LARGE_BYTES
                   for item in listing["entries"]):
            raise ValueError("The canonical Saturn mirror did not list the entire seeded attachment")
        large_route = "/api/owner/resources/content?" + urlencode({"path": LARGE_BASENAME})
        _, _, actual = core("GET", large_route, headers=owner, digest_bytes=LARGE_BYTES)
        if actual != large_sha256 or core("GET", large_route)[0] != 401:
            raise ValueError("The large Reader payload changed or allowed anonymous access")
        proof["large_reader"] = {"size": LARGE_BYTES, "sha256": actual, "anonymous_status": 401}
    print(json.dumps(proof), flush=True)


if __name__ == "__main__":
    if not 2 <= len(sys.argv) <= 3:
        raise SystemExit("Use the signed manifest digest and optional fixture attachment digest")
    main(*sys.argv[1:])

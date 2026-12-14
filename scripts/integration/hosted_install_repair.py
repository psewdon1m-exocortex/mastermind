"""Repair the signed disposable installation and verify canonical data is preserved."""
import json
import secrets

from hosted_signed_bootstrap import HOST, HOST_ROOT, PROJECT, run

GUARD = r"""
import hashlib, http.client, json, os, socket, sys
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote

assert socket.gethostname() == 'mastermind-qualification-host' and os.geteuid() == 0
root = Path('/opt/exocortex/mastermind')
key = (root / 'secrets/core/bootstrap_access_key').read_text()
paths = ['secrets/core/bootstrap_access_key', 'secrets/core/kernel_token', 'secrets/core/updater_token',
         'secrets/core/runtime_token', 'secrets/core/bridge_token']
headers = {'Host': 'mastermind.qualification.test', 'Origin': 'https://mastermind.qualification.test'}

def call(method, route, data=None):
    connection = http.client.HTTPConnection('127.0.0.1', 18390, timeout=25)
    try:
        options = {**headers, **({'Content-Type': 'application/json'} if data is not None else {})}
        connection.request(method, route, body=json.dumps(data) if data is not None else None, headers=options)
        reply = connection.getresponse()
        value = reply.read(256 * 1024)
        if reply.status != 200:
            raise RuntimeError(f'{method} {route} returned HTTP {reply.status}')
        return json.loads(value), reply.getheaders()
    finally:
        connection.close()

login, response_headers = call('POST', '/api/auth/login', {'access_key': key})
cookies = SimpleCookie()
for name, header in response_headers:
    if name.lower() == 'set-cookie':
        cookies.load(header)
headers['Cookie'] = '; '.join(f'{name}={item.value}' for name, item in cookies.items())
headers['X-CSRF-Token'] = login['csrf']
note = 'Repair control ' + sys.argv[1] + '.md'
if sys.argv[2] == 'seed':
    call('POST', '/api/notes', {'path': note, 'text': 'Qualification data survives repair.\n'})
value, _ = call('GET', '/api/note?path=' + quote(note))
print(json.dumps({
    'note_sha256': value['sha256'],
    'credential_fingerprints': [hashlib.sha256((root / path).read_bytes()).hexdigest() for path in paths],
}))
"""


def verify_repair(output, installed):
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST).strip()
    if identity != f"{HOST} {PROJECT}":
        raise ValueError("Repair requires the disposable qualification host")
    manifest = HOST_ROOT + "/mastermind-release.json"
    actual = run("docker", "exec", HOST, "sha256sum", manifest).split()[0]
    if actual != installed["manifest_sha256"]:
        raise ValueError("Repair requires the exact signed disposable installation")
    marker = secrets.token_hex(8)
    before = json.loads(run("docker", "exec", HOST, "python3", "-c", GUARD, marker, "seed"))
    command = ("docker", "exec", HOST, "mastermind-install", "install")
    (output / "repair.log").write_text(run(*command, timeout=800), encoding="utf-8")
    after = json.loads(run("docker", "exec", HOST, "python3", "-c", GUARD, marker, "verify"))
    if before != after or actual != run("docker", "exec", HOST, "sha256sum", manifest).split()[0]:
        raise ValueError("Repair changed canonical data, credentials or the signed release identity")
    doctor = json.loads(run("docker", "exec", HOST, "docker", "exec", "mastermind-core-1", "mastermind", "doctor", timeout=90))
    if not doctor["canonical_ready"] or doctor["dependencies"]["updater"]["status"] != "PASS":
        raise ValueError("The repaired deployment did not regain local readiness")
    receipt = {"schema": "mastermind.hosted-repair.v1", "status": "PASS", "revision": installed["revision"],
               "manifest_sha256": actual, "components": installed["components"], "data_preserved": True,
               "credentials_preserved": True, "note_sha256": after["note_sha256"]}
    (output / "repair.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt

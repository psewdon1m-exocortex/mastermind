"""Capture signed preparation diagnostics from the test host's real Servitor socket."""
import http.client
import json
import os
import re
import secrets
import socket
import sys
import time
from pathlib import Path


class ServitorConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(160)
        self.sock.connect("/run/exocortex/updater.sock")


def main(version, expected):
    if (socket.gethostname() != "mastermind-qualification-host" or os.geteuid() != 0
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            or not re.fullmatch(r"[0-9a-f]{64}", expected)):
        raise ValueError("Signed preparation diagnostics require the owned host and exact manifest")
    credential = Path("/opt/exocortex/mastermind/secrets/core/updater_token").read_text()
    for attempt in range(3):
        request = {"version": version, "request_id": secrets.token_hex(16)}
        connection = ServitorConnection("updater.local")
        try:
            connection.request("POST", "/v1/heads/mastermind/preparations", json.dumps(request),
                               {"X-Updater-Token": credential, "Content-Type": "application/json"})
            response = connection.getresponse()
            status = response.status
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("The preparation diagnostic exceeded its metadata bound")
            value = json.loads(raw)
        finally:
            connection.close()
        if status == 200 and value.get("state") == "COMPLETED" and value.get("manifest_sha256") == expected:
            print(json.dumps({"status": "PASS", "version": version, "manifest_sha256": expected,
                              "prepare_attempt": attempt + 1}), flush=True)
            return
        error = str(value.get("error", value.get("message", ""))).replace(credential, "[redacted]")
        error = re.sub(r"(https?://[^\s\x22?]+)\?[^\s\x22]+", r"\1?[redacted]", error)
        print(json.dumps({"status": "FAIL", "http": status, "error": error[:240],
                          "prepare_attempt": attempt + 1}), flush=True)
        if not error.startswith("Mastermind component pre-pull failed:"):
            break
        time.sleep(5 * (attempt + 1))
    raise ValueError("Servitor did not prepare the signed test release")


if __name__ == "__main__":
    main(*sys.argv[1:])

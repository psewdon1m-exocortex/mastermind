"""Verify exact owner Access Key values on the disposable signed host."""
import hashlib
import json
import os
import socket
import sys
from http.cookies import SimpleCookie

from probe_scheduled_backup import ROOT, core, decode


def session(response):
    payload = decode(response, 200)
    cookies = SimpleCookie()
    for name, value in response[1]:
        if name.lower() == "set-cookie":
            cookies.load(value)
    if payload["authenticated"] is not True or not cookies:
        raise ValueError("The signed fixture did not return an owner session")
    return {"Cookie": "; ".join(name + "=" + cookie.value for name, cookie in cookies.items()),
            "X-CSRF-Token": payload["csrf"]}


def login(key):
    return core("POST", "/api/auth/login", value={"access_key": key})


def rotate(current, replacement, owner):
    return core("POST", "/api/auth/rotate", headers=owner, value={
        "current_access_key": current, "new_access_key": replacement, "confirm_access_key": replacement,
    })


def main(expected_manifest):
    if socket.gethostname() != "mastermind-qualification-host" or os.geteuid() != 0:
        raise ValueError("Access Key qualification requires the disposable signed host")
    manifest = ROOT / "mastermind-release.json"
    if hashlib.sha256(manifest.read_bytes()).hexdigest() != expected_manifest:
        raise ValueError("Access Key qualification encountered a different signed manifest")
    original = (ROOT / "secrets/core/bootstrap_access_key").read_bytes().decode("utf-8")
    temporary = " \r\nI\u0307stanbul-\u00df-\U0001f510 "
    previous = session(login(original))
    rotated = session(rotate(original, temporary, previous))
    restored = False
    try:
        initial_session = core("GET", "/api/auth/session", headers=previous)
        trimmed = login(temporary.strip())
        exact = login(temporary)
        if initial_session[0] != 401 or trimmed[0] != 401 or exact[0] != 200:
            raise ValueError(f"Unexpected owner Access Key statuses: {initial_session[0]}, {trimmed[0]}, {exact[0]}")
        rotated = session(exact)
        session(rotate(temporary, original, rotated))
        restored = True
        session(login(original))
    finally:
        if not restored:
            session(rotate(temporary, original, session(login(temporary))))
    print(json.dumps({"status": "PASS", "original_fixture_key_restored": restored,
                      "exact_whitespace_and_unicode": True, "prior_session_revoked": True}))


if __name__ == "__main__":
    main(sys.argv[1])

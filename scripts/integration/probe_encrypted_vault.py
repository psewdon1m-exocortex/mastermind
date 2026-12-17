"""Linux qualification for one-submit unlock of a disposable, real LUKS2 vault."""
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading

from vault_unlock import EncryptedStorage, UnlockController, UnixHTTP, command


ORIGIN = "https://mastermind.test"
CORE = ("127.0.0.1", 18390)
CORE_SOURCE = """
import sys
from pathlib import Path
import uvicorn
from mastermind.api import create_app
from mastermind.config import Config

config = Config(home=Path(sys.argv[1]), secret_directory=Path(sys.argv[2]),
                public_url=sys.argv[3], runtime_mode="offline", test_mode=True)
uvicorn.run(create_app(config), host="127.0.0.1", port=18390, access_log=False)
"""


class FixtureStorage(EncryptedStorage):
    def __init__(self, root):
        super().__init__(root, mapper="mastermind-qualification-" + secrets.token_hex(4))
        self.core = None
        self.vault_bound = False

    def start(self):
        home = self.mount / "core-data"
        destination = home / "vault"
        if not self.vault_bound:
            command("mount", "--bind", str(self.mount / "vault-data"), str(destination))
            self.vault_bound = True
        if self.core is None:
            self.core = subprocess.Popen([sys.executable, "-c", CORE_SOURCE, str(home),
                                          str(self.directory / "secrets"), ORIGIN],
                                         user=10001, group=10001, cwd="/tmp")

    def lock(self):
        if self.core is not None:
            self.core.terminate()
            self.core.wait(timeout=15)
            self.core = None
        bind = self.mount / "core-data" / "vault"
        if self.vault_bound:
            command("umount", str(bind))
            self.vault_bound = False
        self.detach()


def api(route, *, key=None, origin=ORIGIN, path=None, cookie=None, csrf=None, document=None):
    connection = http.client.HTTPConnection(*CORE, timeout=75)
    if path:
        def connect():
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.settimeout(75)
            connection.sock.connect(str(path))
        connection.connect = connect
    headers = {"Origin": origin}
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["X-CSRF-Token"] = csrf
    value = {"access_key": key} if key else document
    if value is not None:
        headers["Content-Type"] = "application/json"
    try:
        connection.request("GET" if value is None else "POST", route,
                           json.dumps(value).encode() if value is not None else None, headers)
        with connection.getresponse() as response:
            cookies = "; ".join(entry.split(";", 1)[0] for entry in response.headers.get_all("Set-Cookie", []))
            return response.status, cookies, json.loads(response.read())
    finally:
        connection.close()


def prepare(storage, old):
    storage.mount.mkdir()
    with storage.image.open("xb") as image:
        os.fchmod(image.fileno(), 0o600)
        os.posix_fallocate(image.fileno(), 0, 128 * 1024**2)
    command("cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", "--key-file", "-",
            str(storage.image), key=old.encode())
    assert storage.attach(old.encode())
    command("mkfs.ext4", "-q", str(storage.device))
    storage.mount_device()
    home, vault = storage.mount / "core-data", storage.mount / "vault-data"
    for folder in (home, home / "vault", vault, vault / "current"):
        folder.mkdir()
        os.chown(folder, 10001, 10001)
    (home / ".host-encrypted").touch()
    canary = "vault-canary-" + secrets.token_hex(48)
    (vault / "current" / "Fixture.md").write_text(canary, encoding="utf-8")
    storage.detach()
    assert not (storage.mount / "vault-data").exists()
    assert canary.encode() not in storage.image.read_bytes()


def main():
    old, new = secrets.token_urlsafe(25), secrets.token_urlsafe(25)
    with tempfile.TemporaryDirectory(prefix="mastermind-luks-smoke-") as temporary:
        root = Path(temporary)
        root.chmod(0o755)
        (root / "secrets").mkdir(mode=0o755)
        storage = FixtureStorage(root)
        try:
            prepare(storage, old)
            gate = UnlockController(storage, ORIGIN, CORE)
            path = root / "login.sock"
            with UnixHTTP(root / "secrets" / "vault-key.sock", 10001, gate, control=True) as private, \
                    UnixHTTP(path, 0, gate, control=False) as public:
                servers = private, public
                for server in servers:
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    assert api("/api/auth/login", key=old, path=path, origin="https://elsewhere.test")[0] == 403
                    assert api("/api/auth/login", key="wrong", path=path)[0] == 401
                    assert not storage.mounted()
                    code, cookie, login = api("/api/auth/login", key=old, path=path)
                    assert code == 200 and cookie and login["authenticated"] and storage.mounted()
                    assert api("/api/auth/session", cookie=cookie)[2]["authenticated"]
                    code, _, notes = api("/api/notes", cookie=cookie)
                    assert code == 200 and "Fixture.md" in json.dumps(notes)
                    assert api("/api/auth/rotate", cookie=cookie, csrf=login["csrf"], document={
                        "current_access_key": old, "new_access_key": new, "confirm_access_key": new,
                    })[0] == 200
                    storage.lock()
                    assert not storage.mounted()
                    assert api("/api/auth/login", key=old, path=path)[0] == 401
                    code, cookie, login = api("/api/auth/login", key=new, path=path)
                    assert code == 200 and login["authenticated"] and cookie
                    assert api("/api/auth/session", cookie=cookie)[2]["authenticated"]
                finally:
                    for server in servers:
                        server.shutdown()
            print("PASS real LUKS2, wrong key leaves it closed, one submission opens data and returns session, rotation survives relock")
        finally:
            storage.lock()


if __name__ == "__main__":
    main()

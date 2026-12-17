"""Linux host service for Mastermind volumes on LUKS2."""
import argparse
from collections import deque
from getpass import getpass
import grp
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import stat
import subprocess
import threading
import time
from urllib.parse import urlsplit


INSTALL = Path("/opt/exocortex/mastermind")
STORAGE = Path("/var/lib/mastermind-vault")
RUNTIME = Path("/run/mastermind-unlock")
VOLUMES = ("core-data", "vault-data", "runtime-data", "work-data")
MARKER = ".host-encrypted"
MAX_BODY = 128 * 1024


class StorageError(Exception):
    pass


def command(*args, key=None, pass_fds=(), timeout=30, allowed=(0,)):
    try:
        result = subprocess.run(args, input=key, capture_output=True, timeout=timeout,
                                pass_fds=pass_fds, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise StorageError(f"{args[0]} is unavailable or timed out") from None
    if result.returncode not in allowed:
        raise StorageError(f"{args[0]} failed")
    return result


def private_host_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise StorageError("The installation needs a root-owned configuration file")
    return path


class EncryptedStorage:
    def __init__(self, directory=STORAGE, install=INSTALL, mapper="mastermind-vault"):
        self.directory, self.install, self.mapper = directory, install, mapper
        self.image = directory / "storage.luks"
        self.mount = directory / "data"
        self.device = Path("/dev/mapper") / mapper

    def mapped(self):
        return self.device.is_block_device()

    def mounted(self):
        try:
            return self.mapped() and self.mount.is_mount() and self.mount.stat().st_dev == self.device.stat().st_rdev
        except OSError:
            return False

    def storage_ready(self):
        return self.mounted() and (self.mount / "core-data" / MARKER).is_file()

    def attach(self, key):
        private_host_file(self.image)
        if self.mount.is_symlink() or self.mount.is_mount() or any(self.mount.iterdir()) or self.mapped():
            raise StorageError("The mount point or device mapper is already in use")
        result = command("cryptsetup", "open", "--type", "luks2", "--key-file", "-", str(self.image), self.mapper,
                         key=key, allowed=(0, 2))
        return result.returncode == 0

    def mount_device(self):
        command("mount", "-t", "ext4", "-o", "nodev,nosuid", str(self.device), str(self.mount))
        if not self.mounted():
            raise StorageError("Mastermind storage was not mounted from the expected device")

    def detach(self):
        if self.mounted():
            command("umount", str(self.mount))
        if self.mapped() and not self.mount.is_mount():
            command("cryptsetup", "close", self.mapper)

    def unlock(self, key):
        if not self.attach(key):
            return False
        try:
            self.mount_device()
            if not self.storage_ready():
                raise StorageError("The encrypted volume is not provisioned for Mastermind")
        except (OSError, StorageError):
            self.detach()
            raise
        return True

    def volume_options(self, volume):
        return {"type": "none", "o": "bind", "device": str(self.mount / volume)}

    def check_volumes(self):
        expected = {"mastermind_" + name: self.volume_options(name) for name in VOLUMES}
        volumes = json.loads(command("docker", "volume", "inspect", *expected).stdout)
        actual = {volume["Name"]: volume["Options"] for volume in volumes if volume["Driver"] == "local"
                  and (volume.get("Labels") or {}).get("com.docker.compose.project") == "mastermind"}
        if actual != expected:
            raise StorageError("Docker volumes do not use the encrypted mount")

    def provision(self, size, key):
        names = set(command("docker", "volume", "ls", "--format", "{{.Name}}").stdout.decode().splitlines())
        if names & {"mastermind_" + name for name in VOLUMES}:
            raise StorageError("Existing Mastermind volumes require a verified backup and a clean encrypted installation")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.mount.mkdir(mode=0o700)
        with self.image.open("xb") as image:
            os.fchmod(image.fileno(), 0o600)
            os.posix_fallocate(image.fileno(), 0, size)
            os.fsync(image.fileno())
        command("cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", "--key-file", "-", str(self.image),
                key=key)
        if not self.attach(key):
            raise StorageError("The new encrypted volume did not accept its Access Key")
        try:
            command("mkfs.ext4", "-q", str(self.device))
            self.mount_device()
            for volume in VOLUMES:
                path = self.mount / volume
                path.mkdir(mode=0o700)
                os.chown(path, 10001, 10001)
            (self.mount / "core-data" / MARKER).touch(mode=0o600)
        finally:
            self.detach()
        for volume in VOLUMES:
            options = self.volume_options(volume)
            command("docker", "volume", "create", "--driver", "local",
                    "--label", "com.docker.compose.project=mastermind",
                    "--label", "com.docker.compose.volume=" + volume,
                    *(part for key, value in options.items() for part in ("--opt", f"{key}={value}")),
                    "mastermind_" + volume)
        self.check_volumes()

    def verify(self, key):
        if not self.storage_ready():
            raise StorageError("Mastermind storage is locked")
        result = command("cryptsetup", "open", "--type", "luks2", "--test-passphrase", "--key-file", "-",
                         str(self.image), key=key, allowed=(0, 2))
        return result.returncode == 0

    def rotate(self, current, new):
        if not self.storage_ready():
            raise StorageError("Mastermind storage is locked")
        if not new:
            return False
        # cryptsetup takes the new key from an anonymous RAM-backed descriptor.
        fd = os.memfd_create("mastermind-new-access-key", os.MFD_CLOEXEC)
        try:
            with os.fdopen(os.dup(fd), "wb") as stream:
                stream.write(new)
            os.lseek(fd, 0, os.SEEK_SET)
            result = command("cryptsetup", "luksChangeKey", "--key-file", "-", str(self.image), f"/proc/self/fd/{fd}",
                             key=current, pass_fds=(fd,), allowed=(0, 2))
            return result.returncode == 0
        finally:
            os.close(fd)

    def compose(self, *args):
        env = private_host_file(self.install / ".env")
        compose = private_host_file(self.install / "compose.production.yaml")
        command("docker", "compose", "--project-name", "mastermind", "--project-directory", str(self.install),
                "--env-file", str(env), "-f", str(compose), *args, timeout=150)

    def start(self):
        if not self.storage_ready():
            raise StorageError("Mastermind storage is locked")
        self.check_volumes()
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "110")

    def lock(self):
        if self.mounted():
            self.compose("stop", "core", "runtime", "worker")
            self.detach()


def credential(data, key):
    value = data[key]
    if not isinstance(value, str) or not value:
        raise ValueError
    return value.encode("utf-8")


class UnlockController:
    def __init__(self, storage, origin, core=("127.0.0.1", 18390)):
        self.storage, self.origin, self.core = storage, origin, core
        self.crypt = threading.Lock()
        self.startup = threading.Lock()
        self.attempts = deque()

    def control(self, route, data):
        with self.crypt:
            if route == "/verify" and set(data) == {"access_key"}:
                valid = self.storage.verify(credential(data, "access_key"))
            elif route == "/rotate" and set(data) == {"current_access_key", "new_access_key"}:
                valid = self.storage.rotate(credential(data, "current_access_key"), credential(data, "new_access_key"))
            else:
                return 400
        return 204 if valid else 401

    def login(self, body, key):
        with self.startup:
            if not self.storage.storage_ready():
                now = time.monotonic()
                while self.attempts and self.attempts[0] < now - 60:
                    self.attempts.popleft()
                if len(self.attempts) >= 6:
                    return 429, [], error_body("TOO_MANY_ATTEMPTS", "Try again in a minute.")
                self.attempts.append(now)
                with self.crypt:
                    if not self.storage.unlock(key):
                        return 401, [], error_body("UNAUTHORIZED", "The Access Key was not accepted.")
                try:
                    self.storage.start()
                except (OSError, StorageError):
                    self.storage.lock()
                    raise
            elif not self.ready():
                # The install or an interrupted restart can leave an already mounted volume.
                # Require a valid volume key before starting services from that state.
                with self.crypt:
                    if not self.storage.verify(key):
                        return 401, [], error_body("UNAUTHORIZED", "The Access Key was not accepted.")
                self.storage.start()
        deadline = time.monotonic() + 20
        while not self.ready():
            if time.monotonic() >= deadline:
                raise StorageError("Core did not become ready")
            time.sleep(.25)
        connection = http.client.HTTPConnection(*self.core, timeout=25)
        try:
            connection.request("POST", "/api/auth/login", body, {
                "Origin": self.origin, "Host": urlsplit(self.origin).netloc,
                "Content-Type": "application/json",
            })
            with connection.getresponse() as response:
                payload = response.read(MAX_BODY + 1)
                if len(payload) > MAX_BODY:
                    raise StorageError("Unexpected owner authentication response")
                return response.status, response.headers.get_all("Set-Cookie", []), payload
        finally:
            connection.close()

    def ready(self):
        connection = http.client.HTTPConnection(*self.core, timeout=2)
        try:
            connection.request("GET", "/readyz")
            with connection.getresponse() as response:
                return response.status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()


def error_body(code, message):
    return json.dumps({"error": {"code": code, "message": message}}).encode()


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        self.connection.settimeout(15)
        status, cookies, content = 400, [], error_body("INVALID_REQUEST", "Invalid unlock request.")
        try:
            if not self.server.control and (self.path != "/api/auth/login"
                    or self.headers.get("Origin") != self.server.controller.origin
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                status, content = 403, error_body("FORBIDDEN", "The login origin was not accepted.")
            else:
                length = int(self.headers.get("Content-Length", "0"))
                limit = MAX_BODY if self.server.control else 64 * 1024
                if not 0 < length <= limit or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                body = self.rfile.read(length)
                document = json.loads(body)
                if not isinstance(document, dict):
                    raise ValueError
                if self.server.control:
                    status = self.server.controller.control(self.path, document)
                    content = b""
                elif set(document) == {"access_key"}:
                    status, cookies, content = self.server.controller.login(body, credential(document, "access_key"))
        except (ValueError, KeyError):
            pass
        except (OSError, StorageError, http.client.HTTPException):
            status, content = 503, error_body("VAULT_UNAVAILABLE", "The host could not open the Mastermind Vault.")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        for item in cookies:
            self.send_header("Set-Cookie", item)
        self.end_headers()
        if content:
            self.wfile.write(content)


class UnixHTTP(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, gid, controller, *, control):
        self.path = Path(path)
        self.controller, self.control = controller, control
        if self.path.is_socket() and self.path.lstat().st_uid == 0:
            self.path.unlink()
        if self.path.exists() or self.path.is_symlink():
            raise StorageError("Unexpected host socket path")
        super().__init__(str(path), RequestHandler)
        os.chown(path, 0, gid)
        os.chmod(path, 0o660)

    def server_close(self):
        super().server_close()
        self.path.unlink(missing_ok=True)


def serve(storage, origin, nginx_group):
    origin = origin.rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise StorageError("Use the exact HTTPS Mastermind origin")
    storage.check_volumes()
    controller = UnlockController(storage, origin)
    public = RUNTIME / "login.sock"
    internal = storage.install / "secrets" / "core" / "vault-key.sock"
    with UnixHTTP(internal, 10001, controller, control=True) as service, \
            UnixHTTP(public, grp.getgrnam(nginx_group).gr_gid, controller, control=False) as gate:
        worker = threading.Thread(target=service.serve_forever, daemon=True)
        worker.start()
        try:
            gate.serve_forever()
        finally:
            service.shutdown()
            worker.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    provision = commands.add_parser("provision")
    provision.add_argument("--size-gib", required=True, type=int)
    daemon = commands.add_parser("serve")
    daemon.add_argument("--origin", required=True)
    daemon.add_argument("--nginx-group", default="www-data")
    commands.add_parser("unlock")
    commands.add_parser("lock")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("The host volume service requires root")
    storage = EncryptedStorage()
    try:
        if args.action == "provision":
            if args.size_gib <= 0:
                parser.error("Volume capacity must be positive")
            key = getpass("New Access Key: ")
            if not key or key != getpass("Repeat Access Key: "):
                parser.error("The Access Keys must match")
            storage.provision(args.size_gib * 1024**3, key.encode())
        elif args.action == "serve":
            serve(storage, args.origin, args.nginx_group)
        elif args.action == "unlock":
            if not storage.unlock(getpass("Access Key: ").encode()):
                parser.error("The Access Key was not accepted")
        else:
            storage.lock()
    except (OSError, StorageError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()

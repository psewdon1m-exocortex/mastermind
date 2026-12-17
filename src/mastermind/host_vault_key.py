"""Owner credential checks against the host's encrypted volume."""
import http.client
import json
import socket

from .errors import DomainError


class HostVaultKey:
    def __init__(self, socket_path):
        self.socket_path = socket_path

    def request(self, action, **credentials):
        connection = http.client.HTTPConnection("localhost", timeout=20)

        def connect():
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.settimeout(connection.timeout)
            connection.sock.connect(str(self.socket_path))

        connection.connect = connect
        try:
            connection.request("POST", "/" + action, json.dumps(credentials, ensure_ascii=False).encode(),
                               {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status in (204, 401):
                    return response.status == 204
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        raise DomainError("VAULT_KEY_UNAVAILABLE", "The host volume key service is unavailable.", 503)

    def verify(self, value):
        return self.request("verify", access_key=value)

    def rotate(self, current, new):
        return self.request("rotate", current_access_key=current, new_access_key=new)

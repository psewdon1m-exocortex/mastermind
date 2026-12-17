import hashlib
import json
import socket
import ssl

import httpx
import pytest

from mastermind.errors import DomainError
from mastermind.kernel import Kernel, checked_origin
from mastermind.secret_store import SHELL_BINDINGS, ShellSecrets

REF = "volt://7183e550-f61b-4c3c-827f-434aa07ba3af/1"


def fixture_peer():
    values = {"services": {"mastermind": {"secrets": {"chronos_service_token": REF}}}}
    snapshot = {"schema": "exocortex.register.snapshot.v1", "values": values,
                "checksum": "sha256:" + hashlib.sha256(json.dumps({"values": values},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
    state = {"calls": 0, "value": "  opaque\n秘密\t  ", "status": 200, "snapshot": snapshot}

    def handler(request):
        state["calls"] += 1
        assert request.headers["authorization"] == "Bearer fixture-credential"
        if request.method == "GET":
            return httpx.Response(state["status"], json=state["snapshot"])
        assert json.loads(request.content) == {"keys": [SHELL_BINDINGS["chronos_service_token"]]}
        return httpx.Response(state["status"], json={"schema": "exocortex.register.resolution.v1", "values": {
            SHELL_BINDINGS["chronos_service_token"]: {"value": state["value"], "secret": True, "volt_revision": 1}}})
    return state, httpx.Client(transport=httpx.MockTransport(handler))


def test_repository_uses_fresh_public_register_value():
    key = "repositories.mastermind.url"
    values = {"repositories": {"mastermind": {"url": REF}}}
    snapshot = {"schema": "exocortex.register.snapshot.v1", "values": values,
                "checksum": "sha256:" + hashlib.sha256(json.dumps({"values": values},
                    separators=(",", ":"), sort_keys=True).encode()).hexdigest()}
    item = {"value": "https://github.com/register-fixture/mastermind.git", "secret": False, "volt_revision": 1}

    def handler(request):
        assert request.headers["authorization"] == "Bearer fixture-credential"
        if request.method == "GET":
            return httpx.Response(200, json=snapshot)
        assert json.loads(request.content) == {"keys": [key]}
        return httpx.Response(200, json={"schema": "exocortex.register.resolution.v1", "values": {key: item}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        kernel = Kernel("https://kernel.test", lambda: "fixture-credential", client=client)
        assert kernel.github_repository("mastermind") == "register-fixture/mastermind"
        item["value"] = "https://github.com/other-owner/renamed/"
        assert kernel.github_repository("mastermind") == "other-owner/renamed"
        for url, secret in (
            ("https://github.com/other-owner/renamed", True),
            ("https://user:credential@github.com/org/repo", False),
            ("https://github.com.attacker.invalid/org/repo", False),
            ("https://github.com:8443/org/repo", False),
            ("http://github.com/org/repo", False),
            ("https://github.com/org/repo/releases", False),
            ("https://github.com/org/repo?label=branch", False),
            ("https://github.com/org/..", False),
        ):
            item.update(value=url, secret=secret)
            with pytest.raises(DomainError) as error:
                kernel.github_repository("mastermind")
            assert error.value.code == "REGISTER_REPOSITORY_INVALID"
            assert url not in str(error.value)


def test_exact_memory_cache_expiry_rotation_and_cold_start(tmp_path):
    peer, client = fixture_peer()
    clock = [0]
    kernel = Kernel("https://kernel.local", lambda: "fixture-credential", client=client, clock=lambda: clock[0])
    store = ShellSecrets(tmp_path, kernel)
    assert store.read("chronos_service_token") == "  opaque\n秘密\t  "
    assert peer["calls"] == 2
    peer["status"] = 503
    assert store.read("chronos_service_token") == peer["value"]
    clock[0] = 61
    with pytest.raises(DomainError):
        store.read("chronos_service_token")
    # A local plaintext file cannot become a fallback when Kernel resolution fails.
    (tmp_path / "chronos_service_token").write_text("forbidden-fallback")
    assert not store.available("chronos_service_token")
    peer.update(status=200, value="rotated")
    assert store.read("chronos_service_token") == "rotated"
    kernel.invalidate()
    peer["status"] = 503
    assert not store.available("chronos_service_token")
    assert list(tmp_path.iterdir()) == [tmp_path / "chronos_service_token"]
    kernel.close()
    assert kernel.cache == {}


@pytest.mark.parametrize("fault", ["hash", "plaintext", "missing", "schema", "oversize", "redirect"])
def test_untrusted_register_responses_are_bounded_and_do_not_replace_cache(fault):
    peer, client = fixture_peer()
    kernel = Kernel("https://kernel.local", lambda: "fixture-credential", client=client)
    if fault == "hash":
        peer["snapshot"]["checksum"] = "sha256:" + "0" * 64
    elif fault == "plaintext":
        peer["snapshot"]["values"]["services"]["mastermind"]["secrets"]["chronos_service_token"] = "not-a-volt-ref"
    elif fault == "missing":
        peer["snapshot"]["values"] = {}
    elif fault == "schema":
        peer["snapshot"]["schema"] = "wrong"
    elif fault == "oversize":
        peer["snapshot"]["padding"] = "x" * (1024 * 1024)
    elif fault == "redirect":
        peer["status"] = 302
    with pytest.raises(DomainError):
        kernel.resolve([SHELL_BINDINGS["chronos_service_token"]])
    assert kernel.cache == {}


@pytest.mark.parametrize(("fault", "code", "default_code"), [
    (socket.gaierror(socket.EAI_NONAME, "private fixture details"), "KERNEL_DNS", "KERNEL_UNAVAILABLE"),
    (ssl.SSLCertVerificationError("private fixture details"), "KERNEL_TLS", "KERNEL_UNAVAILABLE"),
    (httpx.ConnectTimeout("private fixture details"), "KERNEL_TIMEOUT", "KERNEL_UNAVAILABLE"),
    (httpx.ConnectError("private fixture details"), "KERNEL_NETWORK", "KERNEL_UNAVAILABLE"),
    (401, "KERNEL_AUTHENTICATION", "DEPENDENCY_UNAVAILABLE"),
    (403, "KERNEL_SCOPE", "DEPENDENCY_UNAVAILABLE"),
    (404, "KERNEL_ROUTE", "DEPENDENCY_UNAVAILABLE"),
    (200, "KERNEL_RESPONSE_INVALID", "KERNEL_UNAVAILABLE"),
])
def test_register_diagnoses_operator_failures_without_echoing_private_details(fault, code, default_code):
    def handler(request):
        if isinstance(fault, httpx.HTTPError):
            raise fault
        if isinstance(fault, OSError):
            raise httpx.ConnectError("private fixture details") from fault
        return httpx.Response(fault, json={"schema": "private fixture details"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        kernel = Kernel("https://kernel.test", lambda: "fixture-credential", client=client)
        for diagnose, expected_code in ((False, default_code), (True, code)):
            with pytest.raises(DomainError) as raised:
                kernel.resolve([SHELL_BINDINGS["chronos_service_token"]], fresh=True, diagnose=diagnose)
            assert raised.value.status == 503 and raised.value.code == kernel.failure == expected_code
            assert "private fixture details" not in str(raised.value)
            assert "fixture-credential" not in str(raised.value)
            assert kernel.cache == {}


@pytest.mark.parametrize("origin", ["http://external.test", "https://user@host.test", "https://host.test/path",
    "https://host.test?token=secret", "https://host.test:0", "https://host.test:65536", "https://host.test/#fragment"])
def test_bad_bootstrap_origins(origin):
    with pytest.raises(DomainError):
        checked_origin(origin)


@pytest.mark.parametrize("origin", ["https://kernel.test", "https://kernel.test:443", "http://localhost:18180", "http://127.0.0.1:18180"])
def test_good_bootstrap_origins(origin):
    assert checked_origin(origin) == origin

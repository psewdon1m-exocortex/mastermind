"""Exercise ingress and native owner setup against the exact signed host fixture."""
import json
import shutil
from pathlib import Path

from hosted_signed_bootstrap import HOST, HOST_ROOT, PROJECT, local_doctor, run

DOMAIN = "mastermind.qualification.test"
TLS_ROOT = "/opt/mastermind-qualification-edge"


def exercise_edge(stage, output, installed):
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', HOST).strip()
    if identity != f"{HOST} {PROJECT}" or installed["state"] not in {"OWNER_SETUP_REQUIRED", "LOCAL_READY"}:
        raise ValueError("Ingress fixture requires a qualified signed installation on the disposable host")
    installation = json.loads(run("docker", "exec", HOST, "cat", HOST_ROOT + "/installation.json"))
    actual = run("docker", "exec", HOST, "sha256sum", HOST_ROOT + "/mastermind-release.json").split()[0]
    if installation["state"] != installed["state"] or actual != installed["manifest_sha256"]:
        raise ValueError("The installed candidate differs from the verified receipt")

    edge = stage / "edge"
    edge.mkdir(mode=0o700)
    cert = edge / "server.crt"
    key = edge / "server.key"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=" + DOMAIN, "-addext", "subjectAltName=DNS:" + DOMAIN,
        "-keyout", str(key), "-out", str(cert))
    key.chmod(0o600)
    server_template = HOST_ROOT + "/packaging/nginx/mastermind-server.conf.template"
    rendered = run("docker", "exec", HOST, "cat", server_template)
    for label, value in (("__MASTERMIND_HOST__", DOMAIN), ("__MASTERMIND_CERTIFICATE__", TLS_ROOT + "/server.crt"),
                         ("__MASTERMIND_CERTIFICATE_KEY__", TLS_ROOT + "/server.key")):
        if label not in rendered:
            raise ValueError("The signed ingress template lacks " + label)
        rendered = rendered.replace(label, value)
    configuration = edge / "mastermind-edge.conf"
    configuration.write_text(
        "server { listen 443 ssl default_server; ssl_reject_handshake on; return 444; }\n" + rendered,
        encoding="utf-8",
    )
    run("docker", "exec", HOST, "install", "-d", "-m", "0700", TLS_ROOT)
    for path in (cert, key):
        run("docker", "cp", str(path), f"{HOST}:{TLS_ROOT}/{path.name}")
    staged_configuration = f"{TLS_ROOT}/{configuration.name}"
    run("docker", "cp", str(configuration), f"{HOST}:{staged_configuration}")
    run("docker", "exec", HOST, "install", "-T", "-m", "0644", "-o", "0", "-g", "0", staged_configuration,
        f"/etc/nginx/conf.d/{configuration.name}")
    run("docker", "exec", HOST, "cp", HOST_ROOT + "/packaging/nginx/mastermind-http.conf",
        "/etc/nginx/conf.d/00-mastermind-http.conf")
    run("docker", "exec", HOST, "nginx", "-t")
    run("docker", "exec", HOST, "systemctl", "reload", "nginx")

    native = ("--trust-generated-vault",) if installed["state"] == "OWNER_SETUP_REQUIRED" else ()
    (output / "native.log").write_text(run("node", ".local/hosted-probe-native.cjs", *native, timeout=125), encoding="utf-8")
    (output / "edge.log").write_text(run("node", "scripts/probe_host_edge.cjs", timeout=150), encoding="utf-8")
    edge_result = Path("artifacts/host-edge.json")
    if json.loads(edge_result.read_bytes())["status"] != "PASS":
        raise ValueError("Canonical HTTPS probe did not pass")
    shutil.copyfile(edge_result, output / "edge.json")
    for screenshot in ("host-native-initial.png", "host-native-trusted.png"):
        artifact = edge_result.with_name(screenshot)
        if artifact.is_file():
            shutil.copyfile(artifact, output / screenshot)
    doctor = local_doctor(installed["version"])
    if doctor["dependencies"]["runtime"]["status"] != "PASS" or not doctor["canonical_ready"]:
        raise ValueError("Doctor did not confirm canonical storage and the native Bridge through the host")
    receipt = {"schema": "mastermind.hosted-ingress.v1", "status": "PASS", "revision": installed["revision"],
               "manifest_sha256": actual, "components": installed["components"], "doctor": doctor}
    (output / "ingress.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt

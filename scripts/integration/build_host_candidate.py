"""Build unpublished signed candidates for the disposable qualification host."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / ".local/host-fixture"
COMPONENTS = ("core", "runtime", "worker")


def run(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, text=True, stderr=subprocess.STDOUT)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--fault", choices=("none", "migration", "functional", "delay"), default="none")
    parser.add_argument("--base", type=Path)
    parser.add_argument("--servitor-installer", type=Path)
    parser.add_argument("--host-helper-bundles", type=Path)
    parser.add_argument("--wyvern-bundle", type=Path)
    parser.add_argument("--component-inputs", type=Path)
    parser.add_argument("--verified-ci", type=Path, help="Reuse the exact local images from this source revision's CI")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", args.version):
        raise SystemExit("Invalid numeric candidate version")
    published = args.servitor_installer is not None
    supplied = (args.host_helper_bundles, args.wyvern_bundle, args.component_inputs)
    if (published and not all(supplied)) or (not published and any(supplied)):
        parser.error("Published Servitor requires the exact host helper, Wyvern and component input directories")
    if args.verified_ci and (not published or args.fault != "none"):
        parser.error("--verified-ci requires published Servitor and a candidate without an injected fault")
    output = FIXTURE / ("release-" + args.version)
    lock = FIXTURE / ("components-" + args.version + ".json")
    if output.exists() or lock.exists():
        raise SystemExit("A staged candidate already exists for this version")
    required_identity = ("mastermind.pem", "mastermind-signing.key")
    if not all((FIXTURE / name).is_file() for name in required_identity):
        raise SystemExit("Prepare the private Mastermind identity with prepare_host_fixture.py")
    base = args.base or (ROOT if published or args.fault == "none" else ROOT / ".local/release-source/0.0.2")
    base = base.resolve()
    old_version = tomllib.loads((base / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    exact = args.version == old_version and args.fault == "none"
    if args.verified_ci and not exact:
        parser.error("--verified-ci requires the base source's exact version")
    if published and exact:
        source = base
    else:
        source = ROOT / ".local/release-source" / args.version
        if source.exists():
            raise SystemExit("Candidate source already exists")
        run("git", "clone", "--no-hardlinks", str(base), str(source))
        prepare_fixture_source(source, old_version, args.version, args.fault)
    if run("git", "status", "--porcelain", "--untracked-files=all", cwd=source):
        raise SystemExit("The qualification source must be a clean checkout")
    revision = run("git", "rev-parse", "HEAD", cwd=source).strip()
    python = sys.executable
    ready_images = None
    if published:
        args.component_inputs = args.component_inputs.resolve()
        pinned = json.loads(run(python, "scripts/component_inputs.py", "check",
                                "--output", str(args.component_inputs), cwd=source))["components"]
        if args.verified_ci:
            ready_images = verified_images(args.verified_ci, revision, pinned)
    else:
        npm = "npm.cmd" if os.name == "nt" else "npm"
        run(npm, "ci", cwd=source / "bridge")
        run(npm, "run", "build", cwd=source / "bridge")

    host = "mastermind-qualification-host"
    identity = run("docker", "inspect", "--format",
                   '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}', host)
    if identity.strip() != host + " mastermind-host-qualification":
        raise SystemExit("The signed fixture requires the disposable Compose host")
    components = stage_images(source, revision, args.version, args.component_inputs, ready_images)
    if published:
        host_arguments = ["--servitor-installer", str(args.servitor_installer.resolve()), "--wyvern-bundle",
                          str(args.wyvern_bundle.resolve()), "--host-helper-bundles", str(args.host_helper_bundles.resolve())]
    else:
        helpers = FIXTURE / "helpers"
        if not all((helpers / helper).is_dir() for helper in ("neptune", "gryphon")):
            helper_env = {**os.environ, "UPDATER_BUNDLE_DIR": str(FIXTURE / "updater"), "HOST_HELPER_BUNDLE_DIR": str(helpers)}
            subprocess.run(["bash", "scripts/fetch-host-helpers.sh", "neptune", "gryphon"], cwd=source, env=helper_env, check=True)
        host_arguments = ["--updater-bundle", str(FIXTURE / "updater"), "--wyvern-bundle", str(FIXTURE / "wyvern"),
                          "--host-helper-bundles", str(helpers)]
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=FIXTURE) as work:
        staged = Path(work) / "release"
        image_lock = Path(work) / "components.json"
        image_lock.write_text(json.dumps(components, indent=2) + "\n", newline="\n")
        print(run(python, "scripts/build_release.py", "build", "--output", str(staged), "--components", str(image_lock),
                  "--public-key", str(FIXTURE / "mastermind.pem"), *host_arguments,
                  "--repository", "psewdon1m-exocortex/mastermind", "--source-sha", revision, cwd=source))
        print(run(python, "scripts/build_release.py", "sign", str(staged / "mastermind-release.json"),
                  "--key-file", str(FIXTURE / "mastermind-signing.key"), cwd=source))
        staged.rename(output)
        image_lock.rename(lock)
    transport_flags = ["--mastermind-only"] if published else []
    print(run(python, "scripts/integration/prepare_release_transport.py", *transport_flags))
    print(run("docker", "cp", str(FIXTURE / "release-assets") + "/.", host + ":/opt/qualification/release-assets/"))
    print("READY: unpublished", args.version, args.fault, revision)


def prepare_fixture_source(source, old_version, version, fault):
    for name in ("src/mastermind/__init__.py", "pyproject.toml"):
        path = source / name
        body = path.read_text("utf-8")
        declaration = '__version__' if name.endswith('__init__.py') else 'version'
        body, count = re.subn(r'^' + declaration + r'\s*=\s*"' + re.escape(old_version) + r'"',
                             declaration + ' = "' + version + '"', body, count=1, flags=re.MULTILINE)
        assert count == 1, "Exact version declaration is absent"
        path.write_text(body, encoding="utf-8", newline="\n")
    for name in ("package.json", "package-lock.json", "component-lock.json"):
        path = source / name
        data = json.loads(path.read_text("utf-8"))
        assert data["version"] == old_version
        data["version"] = version
        if name.endswith("package-lock.json"):
            assert data["packages"][""]["version"] == old_version
            data["packages"][""]["version"] = version
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    cli = source / "src/mastermind/cli.py"
    needle = "            migrate(config, args.request, args.version, args.schema)\n"
    injection = needle + "            from .fs import atomic_write\n            atomic_write(config.vault / 'Qualification rejected candidate.md', b'Unaccepted candidate wrote this file.\\n')\n"
    if fault == "migration":
        injection += "            raise DomainError('QUALIFICATION_MIGRATION_FAILURE', 'Injected unpublished candidate failure.', 500)\n"
    if fault == "delay":
        injection += "            time.sleep(45)\n"
    if fault != "none":
        body = cli.read_text("utf-8")
        assert needle in body, "Migration fault injection point is absent"
        cli.write_text(body.replace(needle, injection), encoding="utf-8", newline="\n")
    if fault == "functional":
        api = source / "src/mastermind/api.py"
        body = api.read_text("utf-8")
        needle = '        def verify():\n            identity = data["request_id"]'
        if body.count(needle) != 1:
            raise ValueError("Functional fault injection point is absent or ambiguous")
        api.write_text(body.replace(needle, '        def verify():\n            raise DomainError('
                                    '"QUALIFICATION_FUNCTIONAL_FAILURE", "Injected unpublished candidate failure.", 503)'
                                    '\n            identity = data["request_id"]'), encoding="utf-8", newline="\n")
    run("git", "add", ".", cwd=source)
    run("git", "-c", "user.name=Mastermind qualification", "-c", "user.email=qualification@localhost", "commit",
        "-m", "Unpublished " + fault + " qualification candidate " + version, cwd=source)


def verified_images(path, revision, component_pins):
    report = json.loads(path.read_bytes())
    images = report.get("images", {})
    if (report.get("schema") != "mastermind.ci.v1" or report.get("status") != "PASS" or
            report.get("revision") != revision or report.get("component_inputs") != component_pins or
            set(images) != set(COMPONENTS) or any(not re.fullmatch(r"sha256:[a-f0-9]{64}", value) for value in images.values())):
        raise ValueError("Expected a passing CI result for the exact source and published component pins")
    for image in images.values():
        actual = run("docker", "image", "inspect", "--format",
                     '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}', image).split()
        if actual != [image, revision]:
            raise ValueError("The available Docker image differs from the tested identity or source")
    return images


def stage_images(source, revision, version, inputs, ready_images):
    components = {}
    artifacts = ROOT / "artifacts"
    artifacts.mkdir(exist_ok=True)
    for component in COMPONENTS:
        tag = f"127.0.0.1:18500/mastermind/{component}:qualification-{version}"
        command = ["docker", "build", "-f", str(source / ("Dockerfile" if component == "core" else "Dockerfile." + component)), "-t", tag]
        if inputs:
            command += ["--build-context", "weaver_source=" + str(inputs / "weaver")]
            if component != "worker":
                command += ["--build-context", "bridge_source=" + str(inputs / "bridge")]
        if component == "worker":
            command += ["--build-context", "embedding=" + str(ROOT / ".local/models/multilingual-e5-small")]
            command += ["--build-context", "curator=" + str(ROOT / ".local/models/curator")]
        command += ["--label", "org.opencontainers.image.revision=" + revision, str(source)]
        log = artifacts / f"candidate-{version}-{component}.log"
        with log.open("w") as output:
            stage = ["docker", "tag", ready_images[component], tag] if ready_images else command
            subprocess.run(stage, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, check=True)
            subprocess.run(["docker", "push", tag], cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, check=True)
        pushed = re.search(r"(?m)^qualification-" + re.escape(version) + r": digest: (sha256:[a-f0-9]{64}) ",
                           log.read_text(encoding="utf-8", errors="replace"))
        if not pushed:
            raise ValueError("The registry did not report a manifest digest")
        reference = tag.rsplit(":", 1)[0] + "@" + pushed[1]
        refs = json.loads(run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", tag))
        if reference not in refs:
            raise ValueError("The staged manifest digest differs from the tagged image")
        components[component] = reference.replace("127.0.0.1:18500", "registry.mastermind.test:5000", 1)
        print("Staged unpublished", version, component, flush=True)
    return components


if __name__ == "__main__":
    main()

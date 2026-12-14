"""Select an exact unpublished Git bundle in a disposable verification checkout."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

REF = "refs/heads/codex/mastermind-servitor-components"
SOURCE_INPUT = "MASTERMIND_QUALIFICATION_BUNDLE"
CHECKOUT_LIMIT = 48 * 1024


def checkout(encoded, revision, base, sha256, worktree, scratch, output):
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or not re.fullmatch(r"[a-f0-9]{40}", base):
        raise ValueError("Qualification needs full source and base revisions")
    if not encoded or len(encoded) > CHECKOUT_LIMIT:
        raise ValueError("Qualification source bundle is missing or oversized")
    body = base64.b64decode(encoded, validate=True)
    if hashlib.sha256(body).hexdigest() != sha256:
        raise ValueError("Qualification source bundle differs from the requested SHA-256")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(worktree), *args], text=True, stderr=subprocess.PIPE).strip()

    if git("status", "--porcelain", "--untracked-files=all") or output.exists():
        raise ValueError("Qualification needs a clean, fresh checkout")
    workflow_revision = git("rev-parse", "HEAD")
    git("merge-base", "--is-ancestor", base, workflow_revision)
    with tempfile.TemporaryDirectory(prefix="mastermind-source-", dir=scratch) as temporary:
        bundle = Path(temporary) / "candidate.bundle"
        bundle.write_bytes(body)
        if git("bundle", "list-heads", str(bundle)).split() != [revision, REF]:
            raise ValueError("Qualification bundle has a different source or ref")
        git("bundle", "verify", str(bundle))
        git("fetch", "--no-tags", "--no-write-fetch-head", str(bundle), REF)
    git("merge-base", "--is-ancestor", base, revision)
    git("switch", "--detach", revision)
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Prepared qualification checkout differs from the requested revision")
    result = {
        "schema": "mastermind.hosted-source.v1",
        "status": "PASS",
        "revision": revision,
        "base_revision": base,
        "workflow_revision": workflow_revision,
        "bundle_sha256": sha256,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--worktree", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = checkout(os.environ.pop(SOURCE_INPUT, "").strip(), args.revision, args.base, args.sha256,
                          args.worktree, args.scratch, args.output)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Git rejected the qualification source ({error.cmd[3]})\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Qualification checkout rejected: {error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()

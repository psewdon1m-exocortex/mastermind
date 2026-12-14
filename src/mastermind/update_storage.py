"""Storage for transient saved-copy bytes in the Core container."""
import shutil
from pathlib import Path

from .errors import DomainError

STAGING = Path("/run/mastermind-update")


def staging_root(config):
    if config.test_mode:
        return config.home / "recovery/updates"
    return STAGING


def verify_staging(config, required_bytes=0):
    root = staging_root(config)
    if config.test_mode:
        return root
    try:
        lines = Path("/proc/self/mountinfo").read_text("utf-8").splitlines()
        matches = [line.split(" - ", 1) for line in lines]
        fs_types = [tail.split()[0] for head, tail in matches if head.split()[4] == str(root)]
        valid = fs_types == ["tmpfs"] and root.is_dir() and root.resolve() == root
        free = shutil.disk_usage(root).free if valid else 0
    except (OSError, ValueError, IndexError):
        valid, free = False, 0
    if not valid:
        raise DomainError("UPDATE_STAGING_UNAVAILABLE", "Update staging requires the private tmpfs mount.", 503)
    if free < required_bytes:
        raise DomainError("UPDATE_STAGING_FULL", "The private tmpfs has insufficient space for the update snapshot.", 507)
    return root


def update_zip_limit(config):
    return min(config.max_update_bytes, config.max_backup_bytes)

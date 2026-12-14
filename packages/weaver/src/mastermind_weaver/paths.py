"""Shared canonical path validation and content identity."""
import hashlib
import re
import stat
import unicodedata
from pathlib import Path, PurePosixPath

from .errors import DomainError

WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def safe_relative(value: str) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 4096:
        raise DomainError("UNSAFE_PATH", "A bounded relative path is required.")
    if "\\" in value or "\0" in value or ":" in value or value.startswith("/"):
        raise DomainError("UNSAFE_PATH", "Only relative forward-slash paths are accepted.")
    parts = value.split("/")
    if any(p in ("", ".", "..") or p.endswith((" ", ".")) or any(ord(c) < 32 for c in p)
           or WINDOWS_RESERVED.match(p) for p in parts):
        raise DomainError("UNSAFE_PATH", "The path contains an unsafe component.")
    if len(parts) > 64:
        raise DomainError("UNSAFE_PATH", "Path depth exceeds the supported limit.")
    return str(PurePosixPath(value))


def resolve(root: Path, relative: str, *, internal: bool = False) -> Path:
    relative = safe_relative(relative)
    if not internal and any(p.startswith(".") for p in relative.split("/")):
        raise DomainError("RESERVED_PATH", "Hidden application paths are not exposed.")
    current = root
    if root.is_symlink() or root.is_junction():
        raise DomainError("UNSAFE_PATH", "The root must not be a symbolic link.")
    for part in relative.split("/"):
        current = current / part
        if current.is_symlink() or current.is_junction():
            raise DomainError("UNSAFE_PATH", "Symbolic links are not followed.")
        if current.exists():
            st = current.stat(follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) and not stat.S_ISREG(st.st_mode):
                raise DomainError("UNSAFE_PATH", "Special files are not accepted.")
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                raise DomainError("UNSAFE_PATH", "Hard-linked files are not accepted.")
    if not current.resolve().is_relative_to(root.resolve()):
        raise DomainError("UNSAFE_PATH", "The resolved path is outside the root.")
    return current


def sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()

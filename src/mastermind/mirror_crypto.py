"""Tink AES-GCM-HKDF Streaming AEAD framing for Mastermind mirror transfer."""
import hashlib
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .deadline import check
from .errors import DomainError
from .spool import private_open

PROTOCOL = "aes-gcm-hkdf-v1"
MEDIA_TYPE = "application/vnd.exocortex.mastermind-mirror"
CONTEXT = b"exocortex/mastermind/mirror/v1"
SEGMENT = 1024 * 1024
HEADER = 40
TAG = 16


def mirror_key(credential):
    # This credential is shared for the Unix control channel, never sent in
    # the HTTP export request. Each encrypted file has independent HKDF salt.
    if not isinstance(credential, str) or len(credential.encode()) < 32:
        raise DomainError("MIRROR_KEY_UNAVAILABLE", "The Mastermind mirror control credential is unavailable.", 503)
    return hashlib.sha256(credential.encode()).digest()


def seal_mirror(source, destination, key, challenge, generation, limit):
    size = source.stat().st_size
    segments = (size + HEADER + SEGMENT - TAG - 1) // (SEGMENT - TAG)
    if size + HEADER + segments * TAG > limit:
        raise DomainError("SIZE_LIMIT", "The encrypted mirror exceeds its transfer limit.", 413)
    salt, prefix = os.urandom(32), os.urandom(7)
    context = CONTEXT + f":{challenge}:{generation}".encode("ascii")
    cipher = AESGCM(HKDF(hashes.SHA256(), 32, salt, context).derive(key))
    with source.open("rb") as raw, private_open(destination) as encrypted:
        encrypted.write(bytes([HEADER]) + salt + prefix)
        remaining = size
        for index in range(segments):
            check()
            capacity = SEGMENT - TAG - (HEADER if index == 0 else 0)
            piece = raw.read(capacity)
            if len(piece) != min(capacity, remaining):
                raise DomainError("EXPORT_INTEGRITY", "The staged mirror changed before encryption.", 503)
            remaining -= len(piece)
            nonce = prefix + index.to_bytes(4, "big") + bytes([remaining == 0])
            encrypted.write(cipher.encrypt(nonce, piece, None))
        if remaining or raw.read(1):
            raise DomainError("EXPORT_INTEGRITY", "The staged mirror changed before encryption.", 503)
        encrypted.flush()
        os.fsync(encrypted.fileno())

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_SALT = b"slot-booking/v1"


def derive_key(secret: str, purpose: str, length: int = 32) -> bytes:
    """HKDF-SHA256: an independent key per ``purpose`` from one random secret."""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=length, salt=_SALT, info=purpose.encode())
    return hkdf.derive(secret.encode())


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class DecryptionError(Exception):
    pass


class SecretBox:
    """AES-256-GCM with ``context`` as associated data: a ciphertext moved to another
    user's row does not decrypt.

    Ciphertexts name their key (``v2:<key id>:<data>``), so previous keys can stay
    available for decryption while data is re-encrypted with the current one.
    ``v1`` ciphertexts (release 1.2.0) carry no key id and are tried with every key.
    """

    def __init__(self, master_secret: str, old_secrets: Iterable[str] = ()) -> None:
        keys = [derive_key(master_secret, "secret-box")]
        keys += [derive_key(secret, "secret-box") for secret in old_secrets]
        self._keys = {_key_id(key): AESGCM(key) for key in keys}
        self.current_key_id = _key_id(keys[0])

    def encrypt(self, plaintext: str, *, context: str) -> str:
        nonce = os.urandom(12)
        aead = self._keys[self.current_key_id]
        sealed = aead.encrypt(nonce, plaintext.encode(), context.encode())
        return f"v2:{self.current_key_id}:{b64url(nonce + sealed)}"

    def decrypt(self, token: str, *, context: str) -> str:
        version, _, rest = token.partition(":")
        if version == "v2":
            key_id, _, payload = rest.partition(":")
            aead = self._keys.get(key_id)
            if aead is None:
                raise DecryptionError(f"unknown key {key_id}: add it to DATA_ENCRYPTION_OLD_KEYS")
            candidates = [aead]
        elif version == "v1":
            payload, candidates = rest, list(self._keys.values())
        else:
            raise DecryptionError("unknown ciphertext version")
        try:
            raw = b64url_decode(payload)
        except ValueError as exc:
            raise DecryptionError("malformed ciphertext") from exc
        if len(raw) < 12 + 16:  # nonce + GCM tag
            raise DecryptionError("malformed ciphertext")
        for aead in candidates:
            try:
                return aead.decrypt(raw[:12], raw[12:], context.encode()).decode()
            except InvalidTag:
                continue
        raise DecryptionError("ciphertext was tampered with or the key is wrong")

    def is_current(self, token: str) -> bool:
        return token.startswith(f"v2:{self.current_key_id}:")


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]

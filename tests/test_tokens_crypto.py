from __future__ import annotations

import pytest

from app.core import totp
from app.core.crypto import DecryptionError, SecretBox, derive_key
from app.core.tokens import KeyRing, hash_refresh_token, new_refresh_token, signing_key_from_secret


def test_derived_keys_are_independent_per_purpose() -> None:
    assert derive_key("s" * 40, "a") != derive_key("s" * 40, "b")
    assert derive_key("s" * 40, "a") == derive_key("s" * 40, "a")


def test_secret_box_binds_ciphertext_to_context() -> None:
    box = SecretBox("k" * 40)
    sealed = box.encrypt("JBSWY3DPEHPK3PXP", context="user:1:totp")
    assert box.decrypt(sealed, context="user:1:totp") == "JBSWY3DPEHPK3PXP"
    with pytest.raises(DecryptionError):  # copied into another user's row
        box.decrypt(sealed, context="user:2:totp")
    with pytest.raises(DecryptionError):  # other key
        SecretBox("z" * 40).decrypt(sealed, context="user:1:totp")
    with pytest.raises(DecryptionError):
        box.decrypt("v9:abc", context="user:1:totp")
    assert box.encrypt("x", context="c") != box.encrypt("x", context="c")  # random nonce


def test_signing_key_is_deterministic_and_kid_is_fingerprint() -> None:
    a = KeyRing(signing_key_from_secret("a" * 40), [])
    b = KeyRing(signing_key_from_secret("a" * 40), [])
    c = KeyRing(signing_key_from_secret("c" * 40), [b.signing.public_key()])
    assert a.signing_kid == b.signing_kid  # every replica derives the same key
    assert set(c.public) == {c.signing_kid, a.signing_kid}
    assert len(c.jwks()["keys"]) == 2


def test_refresh_tokens_are_random_and_hashed() -> None:
    token, digest = new_refresh_token()
    other, _ = new_refresh_token()
    assert token != other
    assert token.startswith("rt_")
    assert digest == hash_refresh_token(token)
    assert token not in digest


def test_totp_window_and_format() -> None:
    secret = totp.new_secret()
    now = 1_800_000_000.0
    assert totp.matching_step(secret, totp.code_at(secret, now), now=now) == int(now // 30)
    assert totp.matching_step(secret, totp.code_at(secret, now - 30), now=now) is not None  # drift
    assert totp.matching_step(secret, totp.code_at(secret, now - 90), now=now) is None
    assert totp.matching_step(secret, "12345", now=now) is None
    assert totp.matching_step(secret, "abcdef", now=now) is None
    assert totp.provisioning_uri(secret, account="a@b.co", issuer="X").startswith("otpauth://")


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    from app.cli import main

    main(["keygen"])
    out = capsys.readouterr().out
    secret = out.splitlines()[0].split("=", 1)[1]
    assert "kid=" in out
    assert "public_key=" in out
    main(["public-key", f"--signing-key={secret}"])  # a key may start with "-"
    assert capsys.readouterr().out.strip() == "\n".join(out.strip().splitlines()[1:])
    main(["totp-secret"])
    assert len(capsys.readouterr().out.strip()) == 32
    main(["secret"])
    assert len(capsys.readouterr().out.strip()) >= 32
    with pytest.raises(SystemExit):
        main(["public-key"])


def test_totp_window_accepts_drift_and_nothing_beyond() -> None:
    secret = totp.new_secret()
    now = 1_800_000_000.0
    for offset, window, accepted in [
        (0, 1, True),
        (-30, 1, True),
        (30, 1, True),
        (60, 1, False),
        (60, 2, True),
        (-90, 2, False),
    ]:
        code = totp.code_at(secret, now + offset)
        assert (totp.matching_step(secret, code, now=now, window=window) is not None) is accepted


def test_secret_box_key_rotation() -> None:
    old = SecretBox("old-" + "k" * 40)
    sealed_old = old.encrypt("JBSWY3DPEHPK3PXP", context="user:1:totp")
    assert sealed_old.startswith(f"v2:{old.current_key_id}:")

    rotated = SecretBox("new-" + "k" * 40, ["old-" + "k" * 40])
    assert rotated.decrypt(sealed_old, context="user:1:totp") == "JBSWY3DPEHPK3PXP"
    assert not rotated.is_current(sealed_old)
    fresh = rotated.encrypt("JBSWY3DPEHPK3PXP", context="user:1:totp")
    assert rotated.is_current(fresh)

    forgot_old_key = SecretBox("new-" + "k" * 40)
    with pytest.raises(DecryptionError, match="DATA_ENCRYPTION_OLD_KEYS"):
        forgot_old_key.decrypt(sealed_old, context="user:1:totp")
    with pytest.raises(DecryptionError):
        rotated.decrypt(sealed_old, context="user:2:totp")
    with pytest.raises(DecryptionError, match="malformed"):
        rotated.decrypt("v2:" + rotated.current_key_id + ":***", context="user:1:totp")
    with pytest.raises(DecryptionError, match="version"):
        rotated.decrypt("v9:abc", context="user:1:totp")


def test_secret_box_reads_v1_with_any_key() -> None:
    import os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from app.core.crypto import b64url

    nonce = os.urandom(12)
    key = derive_key("old-" + "k" * 40, "secret-box")
    legacy = "v1:" + b64url(nonce + AESGCM(key).encrypt(nonce, b"S3CRET", b"user:5:totp"))
    rotated = SecretBox("new-" + "k" * 40, ["old-" + "k" * 40])
    assert rotated.decrypt(legacy, context="user:5:totp") == "S3CRET"
    assert not rotated.is_current(legacy)

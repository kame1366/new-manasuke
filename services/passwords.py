from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
PBKDF2_ITERATIONS = 600_000
_SALT_LENGTH = 16
_DIGEST_LENGTH = 32
_DUMMY_SALT = bytes([0xA5]) * _SALT_LENGTH


def validate_password(password: str) -> None:
    if not isinstance(password, str):
        raise TypeError("パスワードを入力してください。")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"パスワードは{PASSWORD_MIN_LENGTH}文字以上で入力してください。"
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(
            f"パスワードは{PASSWORD_MAX_LENGTH}文字以内で入力してください。"
        )


def _derive_digest(
    password: str,
    salt: bytes,
    iterations: int = PBKDF2_ITERATIONS,
) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
        dklen=_DIGEST_LENGTH,
    )


def hash_password(password: str) -> str:
    validate_password(password)
    salt = secrets.token_bytes(_SALT_LENGTH)
    digest = _derive_digest(password, salt)
    encoded_salt = base64.urlsafe_b64encode(salt).decode("ascii")
    encoded_digest = base64.urlsafe_b64encode(digest).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${encoded_salt}${encoded_digest}"


def verify_password(
    password: str,
    encoded_hash: str | None,
) -> bool:
    if not isinstance(password, str) or len(password) > PASSWORD_MAX_LENGTH:
        return False

    if encoded_hash is None:
        _derive_digest(password, _DUMMY_SALT)
        return False

    try:
        algorithm, raw_iterations, raw_salt, raw_digest = encoded_hash.split("$")
        iterations = int(raw_iterations)
        salt = base64.b64decode(
            raw_salt,
            altchars=b"-_",
            validate=True,
        )
        expected_digest = base64.b64decode(
            raw_digest,
            altchars=b"-_",
            validate=True,
        )
    except (AttributeError, ValueError, binascii.Error):
        return False

    if (
        algorithm != "pbkdf2_sha256"
        or not 100_000 <= iterations <= PBKDF2_ITERATIONS
        or len(salt) != _SALT_LENGTH
        or len(expected_digest) != _DIGEST_LENGTH
    ):
        return False

    actual_digest = _derive_digest(password, salt, iterations)
    return hmac.compare_digest(actual_digest, expected_digest)

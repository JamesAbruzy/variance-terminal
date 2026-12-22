"""Password hashing with argon2id (the current OWASP recommendation).

``PasswordHasher()`` defaults are the RFC 9106 low-memory profile (64 MiB, t=3, p=4). The
parameters are stored inside the hash string, so ``verify`` always uses the right ones and
compares in constant time.
"""

from __future__ import annotations

from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

ARGON2ID_PREFIX = "$argon2id$"

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """True only for the right password. Any problem (wrong password, odd hash) is False.

    This is CPU-heavy (~100 ms by design), so async code should run it in a thread.
    """
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def is_argon2id_hash(value: str | None) -> bool:
    """True if ``value`` looks like a usable argon2id hash (right prefix and parseable)."""
    if not value or not value.startswith(ARGON2ID_PREFIX):
        return False
    try:
        extract_parameters(value)
    except (InvalidHashError, ValueError):
        return False
    return True

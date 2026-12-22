"""Unit tests for the auth building blocks: throttle, origin check, passwords, tokens."""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from argon2 import PasswordHasher, Type
from helpers import START_TIME, TEST_PASSWORD, TEST_PASSWORD_HASH

from app.auth.origin import origin_allowed
from app.auth.passwords import hash_password, is_argon2id_hash, verify_password
from app.auth.sessions import hash_token, new_token
from app.auth.throttle import LoginThrottle
from app.core.config import DEV_ALLOWED_ORIGINS, PROD_ALLOWED_ORIGINS

WINDOW = timedelta(minutes=15)


# --------------------------------------------------------------------------- throttle


def test_throttle_allows_until_limit() -> None:
    throttle = LoginThrottle(3, WINDOW)
    for _ in range(2):
        throttle.record_failure("ip", START_TIME)
        assert throttle.retry_after("ip", START_TIME) is None
    throttle.record_failure("ip", START_TIME)
    assert throttle.retry_after("ip", START_TIME) == 900


def test_throttle_waits_for_oldest_failure_to_expire() -> None:
    throttle = LoginThrottle(2, WINDOW)
    throttle.record_failure("ip", START_TIME)
    throttle.record_failure("ip", START_TIME + timedelta(minutes=5))
    now = START_TIME + timedelta(minutes=6)
    assert throttle.retry_after("ip", now) == 9 * 60  # first failure leaves at minute 15
    assert throttle.retry_after("ip", START_TIME + WINDOW) is None


def test_throttle_retry_after_rounds_up_and_is_at_least_one() -> None:
    throttle = LoginThrottle(1, WINDOW)
    throttle.record_failure("ip", START_TIME)
    almost = START_TIME + WINDOW - timedelta(milliseconds=1)
    assert throttle.retry_after("ip", almost) == 1
    assert throttle.retry_after("ip", START_TIME + timedelta(seconds=0.5)) == 900


def test_throttle_keys_are_independent_and_reset_works() -> None:
    throttle = LoginThrottle(1, WINDOW)
    throttle.record_failure("a", START_TIME)
    assert throttle.retry_after("a", START_TIME) is not None
    assert throttle.retry_after("b", START_TIME) is None
    throttle.reset("a")
    assert throttle.retry_after("a", START_TIME) is None
    throttle.reset("never-seen")  # no error


def test_throttle_prunes_many_keys() -> None:
    throttle = LoginThrottle(5, WINDOW)
    for i in range(10_000):
        throttle.record_failure(f"ip{i}", START_TIME)
    later = START_TIME + WINDOW
    throttle.record_failure("new", later)
    assert len(throttle._failures) == 1  # old, expired entries were dropped


def test_throttle_reports_each_block_once() -> None:
    throttle = LoginThrottle(2, WINDOW)
    assert throttle.claim_block_report("k", START_TIME) is False  # not blocked
    throttle.record_failure("k", START_TIME)
    throttle.record_failure("k", START_TIME)
    assert throttle.claim_block_report("k", START_TIME) is True  # first throttled attempt
    later = START_TIME + timedelta(minutes=5)
    assert throttle.claim_block_report("k", later) is False  # same block
    # The block ends, new failures start a new block, which is reported again.
    after = START_TIME + WINDOW
    assert throttle.retry_after("k", after) is None
    throttle.record_failure("k", after)
    throttle.record_failure("k", after)
    assert throttle.claim_block_report("k", after) is True
    # A successful login forgets everything, including what was reported.
    throttle.reset("k")
    assert throttle.claim_block_report("k", after) is False


@pytest.mark.parametrize(("failures", "window"), [(0, WINDOW), (1, timedelta(0))])
def test_throttle_rejects_bad_config(failures: int, window: timedelta) -> None:
    with pytest.raises(ValueError):
        LoginThrottle(failures, window)


# --------------------------------------------------------------------------- origin


def test_origin_allowed() -> None:
    allowed = frozenset(DEV_ALLOWED_ORIGINS + PROD_ALLOWED_ORIGINS)
    assert origin_allowed("http://127.0.0.1:5173", allowed)
    assert origin_allowed("http://LOCALHOST:8080/", allowed)
    assert origin_allowed("  http://localhost:5173  ", allowed)
    assert not origin_allowed(None, allowed)
    assert not origin_allowed("", allowed)
    assert not origin_allowed("null", allowed)
    assert not origin_allowed("NULL", allowed)
    assert not origin_allowed("https://127.0.0.1:5173", allowed)  # scheme matters
    assert not origin_allowed("http://127.0.0.1:5173.evil.example", allowed)


# --------------------------------------------------------------------------- passwords


def test_hash_and_verify() -> None:
    hashed = hash_password("a long enough password")
    assert hashed.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert verify_password(hashed, "a long enough password")
    assert not verify_password(hashed, "a different password")


def test_verify_uses_parameters_from_hash() -> None:
    assert verify_password(TEST_PASSWORD_HASH, TEST_PASSWORD)  # cheap test hash still verifies


def test_verify_fails_closed_on_garbage_hash() -> None:
    assert not verify_password("not a hash", TEST_PASSWORD)
    assert not verify_password("$argon2id$broken", TEST_PASSWORD)


def test_is_argon2id_hash() -> None:
    assert is_argon2id_hash(TEST_PASSWORD_HASH)
    assert not is_argon2id_hash(None)
    assert not is_argon2id_hash("")
    assert not is_argon2id_hash("$argon2id$")
    argon2i = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.I)
    assert not is_argon2id_hash(argon2i.hash("x"))


# --------------------------------------------------------------------------- tokens


def test_tokens_are_random_and_hashed_with_sha256() -> None:
    tokens = {new_token() for _ in range(100)}
    assert len(tokens) == 100
    token = next(iter(tokens))
    assert len(token) == 43  # 32 bytes in URL-safe base64 without padding
    assert hash_token(token) == hashlib.sha256(token.encode()).hexdigest()
    assert len(hash_token(token)) == 64

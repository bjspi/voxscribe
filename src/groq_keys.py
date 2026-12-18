"""Rotation of several Groq API keys with per-key cooldowns.

Every request starts at the next key in round-robin order, which spreads the
load evenly. A key that answers HTTP 429 is locked until Groq's ``Retry-After``
has passed and the request moves on to the next free key at once. With several
keys, a key that Groq rejects (401/403) is locked for an hour, so one revoked key
does not fail every n-th voice.

Groq applies rate limits per organization, so extra keys only add capacity when
they belong to different Groq accounts.

The pool is shared by all requests of the process: SDK calls run in worker
threads, so its state is guarded by a lock.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

import groq
from groq import Groq

from src.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

# A key Groq rejects stays locked this long; a fixed config replaces the pool anyway.
REJECTED_KEY_LOCK_SECONDS = 3600.0
RETRY_AFTER_HEADER = "retry-after"


@dataclass(frozen=True)
class CooldownSettings:
    """How rate-limited keys are locked and how long a request may wait for one."""

    # Lock for a 429 that carries no usable Retry-After.
    rate_limit_seconds: float = 60.0
    # When every key is locked, wait for the next free one up to this long;
    # beyond that the request fails fast, so the provider fallback can take over.
    max_wait_seconds: float = 20.0


@dataclass(frozen=True)
class _KeyLock:
    """Why and until when (monotonic seconds) a key is skipped."""

    until: float
    rate_limited: bool


class GroqKeysLocked(RuntimeError):
    """Every Groq key is locked for longer than a request may wait."""

    def __init__(self, message: str, rate_limited: bool) -> None:
        super().__init__(message)
        # False when all keys were rejected, which is an authentication problem.
        self.rate_limited = rate_limited


class GroqKeyPool:
    """A fixed set of Groq keys with their clients and shared lock deadlines."""

    def __init__(self, keys: tuple[str, ...]) -> None:
        """Create one client per key; retries are left to the pool and the recovery loop.

        The SDK's own retries would wait on a rate-limited key instead of rotating.
        """
        self.keys = keys
        self._clients = {key: Groq(api_key=key, max_retries=0) for key in keys}
        self._locks: dict[str, _KeyLock] = {}
        self._next = 0
        self._guard = threading.Lock()

    def run(self, request: Callable[[Groq], T], settings: CooldownSettings) -> T:
        """Send ``request`` with the next free key and rotate on rate limits.

        Each key is tried at most once per call. When every untried key is locked,
        the call waits for the next free one if that takes at most
        ``settings.max_wait_seconds``.

        Raises:
            groq.APIError: The last error when every key failed, or any error
                that another key would not fix.
            GroqKeysLocked: No key was free and none frees up in time.
        """
        tried: set[str] = set()
        last_error: groq.APIStatusError | None = None
        while True:
            key = self._acquire(tried, settings.max_wait_seconds)
            if key is None:
                if last_error is not None:
                    raise last_error
                raise self._locked_error()
            tried.add(key)
            try:
                return request(self._clients[key])
            except groq.RateLimitError as error:
                self._lock(key, _retry_after_seconds(error) or settings.rate_limit_seconds, rate_limited=True)
                last_error = error
            except (groq.AuthenticationError, groq.PermissionDeniedError) as error:
                if len(self.keys) == 1:
                    raise
                self._lock(key, REJECTED_KEY_LOCK_SECONDS, rate_limited=False)
                # A rate limit stays the reported cause: it is retryable and allows the provider fallback.
                if not isinstance(last_error, groq.RateLimitError):
                    last_error = error

    def _acquire(self, tried: set[str], max_wait_seconds: float) -> str | None:
        """Take the next free key, waiting briefly if all untried keys are locked.

        Returns:
            The key to use, or None when no untried key frees up in time.
        """
        with self._guard:
            now = time.monotonic()
            untried = [key for key in self._round_robin_order() if key not in tried]
            free = [key for key in untried if self._lock_ends(key) <= now]
            if free:
                return self._take(free[0])
            if not untried:
                return None
            soonest = min(untried, key=self._lock_ends)
            wait = self._lock_ends(soonest) - now
            if wait > max_wait_seconds:
                return None
            self._take(soonest)
        logger.info("All Groq keys are locked; waiting %.1fs for key %s", wait, self._label(soonest))
        time.sleep(wait)
        return soonest

    def _round_robin_order(self) -> list[str]:
        """All keys, starting at the slot the next request is due to use."""
        return list(self.keys[self._next :] + self.keys[: self._next])

    def _take(self, key: str) -> str:
        """Hand out ``key`` and move the round-robin slot past it (guard held)."""
        self._next = (self.keys.index(key) + 1) % len(self.keys)
        return key

    def _lock_ends(self, key: str) -> float:
        """Monotonic time at which ``key`` is free again (guard held)."""
        lock = self._locks.get(key)
        return lock.until if lock else 0.0

    def _lock(self, key: str, seconds: float, *, rate_limited: bool) -> None:
        """Skip ``key`` for ``seconds``; an existing longer lock is kept."""
        with self._guard:
            until = max(self._lock_ends(key), time.monotonic() + seconds)
            self._locks[key] = _KeyLock(until=until, rate_limited=rate_limited)
        reason = "rate limited" if rate_limited else "rejected"
        rotating = "; rotating to the next key" if len(self.keys) > 1 else ""
        logger.warning("Groq key %s %s; locked for %.0fs%s", self._label(key), reason, seconds, rotating)

    def _locked_error(self) -> GroqKeysLocked:
        """Describe the current locks without revealing any key."""
        with self._guard:
            now = time.monotonic()
            locks = {key: lock for key, lock in self._locks.items() if lock.until > now}
        rate_limited = any(lock.rate_limited for lock in locks.values())
        details = ", ".join(
            f"{self._label(key)} {'rate limit' if lock.rate_limited else 'rejected'} for {lock.until - now:.0f}s"
            for key, lock in locks.items()
        )
        return GroqKeysLocked(f"All Groq keys are locked: {details}", rate_limited)

    def _label(self, key: str) -> str:
        """Position and last characters of a key, enough to find it in the config."""
        return f"#{self.keys.index(key) + 1}/{len(self.keys)} (…{key[-4:]})"


def _retry_after_seconds(error: groq.APIStatusError) -> float | None:
    """Groq's Retry-After in seconds, or None when it is missing or not a number."""
    raw = error.response.headers.get(RETRY_AFTER_HEADER)
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


_pool: GroqKeyPool | None = None
_pool_guard = threading.Lock()


def groq_key_pool(keys: tuple[str, ...]) -> GroqKeyPool | None:
    """The shared pool for ``keys``; a changed key list starts a fresh pool.

    Returns:
        None when no Groq key is configured.
    """
    global _pool
    if not keys:
        return None
    with _pool_guard:
        if _pool is None or _pool.keys != keys:
            _pool = GroqKeyPool(keys)
        return _pool

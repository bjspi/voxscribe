"""Tests for the Groq key rotation and its configuration."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

import groq
import httpx

from src.groq_keys import CooldownSettings, GroqKeyPool, GroqKeysLocked, groq_key_pool
from src.transcription import _classify_provider_error, get_current_config

NO_WAIT = CooldownSettings(rate_limit_seconds=60, max_wait_seconds=0)


def _status_error(error_type: type[groq.APIStatusError], status: int, headers: dict[str, str] | None = None) -> Any:
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return error_type(f"Error code: {status}", response=response, body=None)


def _api_key(client: Any) -> str:
    return str(client.api_key)


class Clock:
    """A controllable ``time.monotonic`` whose ``sleep`` only advances the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class GroqKeyPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.enterContext(patch("src.groq_keys.time", self.clock))
        self.pool = GroqKeyPool(("key-a", "key-b", "key-c"))

    def test_requests_start_at_the_next_key(self) -> None:
        used = [self.pool.run(_api_key, NO_WAIT) for _ in range(4)]
        self.assertEqual(used, ["key-a", "key-b", "key-c", "key-a"])

    def test_rate_limit_rotates_and_locks_for_retry_after(self) -> None:
        calls: list[str] = []

        def limited_a(client: Any) -> str:
            calls.append(client.api_key)
            if client.api_key == "key-a":
                raise _status_error(groq.RateLimitError, 429, {"retry-after": "30"})
            return str(client.api_key)

        self.assertEqual(self.pool.run(limited_a, NO_WAIT), "key-b")
        self.assertEqual(calls, ["key-a", "key-b"])
        # key-a stays locked for 30 s although it is next in turn after key-c.
        self.assertEqual([self.pool.run(_api_key, NO_WAIT) for _ in range(3)], ["key-c", "key-b", "key-c"])
        self.clock.now += 30
        self.assertEqual(self.pool.run(_api_key, NO_WAIT), "key-a")

    def test_missing_retry_after_uses_the_configured_cooldown(self) -> None:
        pool = GroqKeyPool(("key-a",))

        def limited(client: Any) -> str:
            raise _status_error(groq.RateLimitError, 429)

        with self.assertRaises(groq.RateLimitError):
            pool.run(limited, CooldownSettings(rate_limit_seconds=45, max_wait_seconds=0))
        self.clock.now += 44
        with self.assertRaises(GroqKeysLocked) as locked:
            pool.run(_api_key, NO_WAIT)
        self.assertTrue(locked.exception.rate_limited)
        self.clock.now += 1
        self.assertEqual(pool.run(_api_key, NO_WAIT), "key-a")

    def test_waits_for_the_next_free_key_within_the_limit(self) -> None:
        for key in self.pool.keys:
            self.pool._lock(key, 5 if key == "key-b" else 50, rate_limited=True)
        result = self.pool.run(_api_key, CooldownSettings(max_wait_seconds=10))
        self.assertEqual(result, "key-b")
        self.assertEqual(self.clock.slept, [5])

    def test_all_keys_limited_too_long_fails_without_a_request(self) -> None:
        for key in self.pool.keys:
            self.pool._lock(key, 120, rate_limited=True)
        with self.assertRaises(GroqKeysLocked) as locked:
            self.pool.run(lambda client: self.fail("no request expected"), NO_WAIT)
        self.assertEqual(_classify_provider_error(locked.exception)[0], "rate_limit")
        self.assertNotIn("key-", str(locked.exception))

    def test_rejected_key_is_skipped_but_a_single_key_is_not_locked(self) -> None:
        def reject_a(client: Any) -> str:
            if client.api_key == "key-a":
                raise _status_error(groq.AuthenticationError, 401)
            return str(client.api_key)

        self.assertEqual(self.pool.run(reject_a, NO_WAIT), "key-b")
        self.assertEqual([self.pool.run(_api_key, NO_WAIT) for _ in range(2)], ["key-c", "key-b"])

        single = GroqKeyPool(("key-a",))
        for _ in range(2):
            with self.assertRaises(groq.AuthenticationError):
                single.run(reject_a, NO_WAIT)

    def test_rate_limit_stays_the_reported_cause_over_a_rejection(self) -> None:
        def fail(client: Any) -> str:
            if client.api_key == "key-a":
                raise _status_error(groq.RateLimitError, 429, {"retry-after": "30"})
            raise _status_error(groq.AuthenticationError, 401)

        with self.assertRaises(groq.RateLimitError):
            self.pool.run(fail, NO_WAIT)

    def test_other_errors_are_not_rotated(self) -> None:
        def unavailable(client: Any) -> str:
            raise _status_error(groq.InternalServerError, 503)

        with self.assertRaises(groq.InternalServerError):
            self.pool.run(unavailable, NO_WAIT)
        self.assertEqual(self.pool.run(_api_key, NO_WAIT), "key-b")


class GroqKeyConfigTests(unittest.TestCase):
    def _runtime(self, config: dict[str, Any]) -> Any:
        with patch("src.transcription.load_bot_config", return_value=config):
            return get_current_config()

    def test_single_key_and_list_with_blanks_and_duplicates(self) -> None:
        self.assertEqual(self._runtime({"api": {"keys": {"groq": " gsk_1 "}}})["groq_api_keys"], ("gsk_1",))
        keys = ["gsk_1", "", None, "gsk_2", "gsk_1"]
        self.assertEqual(self._runtime({"api": {"keys": {"groq": keys}}})["groq_api_keys"], ("gsk_1", "gsk_2"))
        self.assertEqual(self._runtime({})["groq_api_keys"], ())

    def test_cooldowns_fall_back_to_defaults(self) -> None:
        runtime = self._runtime({"recovery": {"groq_rate_limit_cooldown_seconds": 90}})
        self.assertEqual(runtime["groq_cooldowns"], CooldownSettings(rate_limit_seconds=90, max_wait_seconds=20))
        runtime = self._runtime({"recovery": {"groq_rate_limit_max_wait_seconds": "x"}})
        self.assertEqual(runtime["groq_cooldowns"], CooldownSettings())

    def test_shared_pool_survives_reloads_until_the_keys_change(self) -> None:
        first = groq_key_pool(("gsk_1", "gsk_2"))
        self.assertIs(groq_key_pool(("gsk_1", "gsk_2")), first)
        self.assertIsNot(groq_key_pool(("gsk_2", "gsk_1")), first)
        self.assertIsNone(groq_key_pool(()))


if __name__ == "__main__":
    unittest.main()

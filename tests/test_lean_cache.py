from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from lean_cache import CheckOutcome, LeanResultCache, LEAN_STOPPED, LEAN_TIMEOUT


COMPLETE = CheckOutcome((True, "Proof complete", ""), "'t' does not depend on any axioms", True)
OPEN = CheckOutcome((True, "Open goals", "n : Nat\n⊢ n = n"), cacheable=True)


class TestLeanResultCache(unittest.TestCase):
    def check(self, cache, action, source="theorem t : True := by\n  trivial", *,
              environment="toolchain+imports", scope="session", timeout=5, cancelled=lambda: False):
        return cache.get_or_run(environment, source, action,
                                deadline=time.monotonic() + timeout,
                                cancelled=cancelled, flight_scope=scope)

    def wait_for_stat(self, cache, name, count):
        deadline = time.monotonic() + 3
        tick = threading.Event()
        while cache.snapshot()[name] < count and time.monotonic() < deadline:
            tick.wait(0.005)
        self.assertGreaterEqual(cache.snapshot()[name], count, cache.snapshot())

    def test_reuses_complete_open_and_explicitly_cacheable_rejected_checks(self):
        rejected = CheckOutcome((False, "unknown identifier 'missing'", ""), cacheable=True)
        for outcome in [COMPLETE, OPEN, rejected]:
            with self.subTest(outcome=outcome):
                cache = LeanResultCache()
                action = Mock(return_value=outcome)
                self.assertEqual(self.check(cache, action), outcome)
                self.assertEqual(self.check(cache, action), outcome)
                action.assert_called_once()
                self.assertEqual(cache.snapshot()["hits"], 1)

    def test_keys_match_exact_source_and_environment_but_share_completed_scopes(self):
        cache = LeanResultCache()
        action = Mock(return_value=OPEN)
        self.check(cache, action, "source", scope="one")
        self.check(cache, action, "source", scope="two")
        self.check(cache, action, "source ")
        self.check(cache, action, "source", environment="new-imports")
        self.assertEqual(action.call_count, 3)

    def test_identical_live_requests_share_one_check_even_without_retention(self):
        for cache in [LeanResultCache(), LeanResultCache(max_bytes=0)]:
            with self.subTest(retention=cache.max_bytes):
                started, release = threading.Event(), threading.Event()

                def run():
                    started.set()
                    self.assertTrue(release.wait(3))
                    return COMPLETE

                action = Mock(side_effect=run)
                with ThreadPoolExecutor(max_workers=4) as workers:
                    owner = workers.submit(self.check, cache, action)
                    self.assertTrue(started.wait(3))
                    followers = [workers.submit(self.check, cache, action) for _ in range(3)]
                    try:
                        self.wait_for_stat(cache, "coalesced", 3)
                    finally:
                        release.set()
                    self.assertEqual(owner.result(3), COMPLETE)
                    self.assertTrue(all(f.result(3) == COMPLETE for f in followers))
                action.assert_called_once()
                self.assertEqual(cache.snapshot()["active"], 0)

    def test_waiter_deadline_does_not_cancel_the_owner(self):
        cache = LeanResultCache()
        started, release = threading.Event(), threading.Event()

        def run():
            started.set()
            self.assertTrue(release.wait(3))
            return OPEN

        action = Mock(side_effect=run)
        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(self.check, cache, action)
            self.assertTrue(started.wait(3))
            try:
                timed_out = self.check(cache, action, timeout=0.05)
                self.assertEqual(timed_out.result, (False, LEAN_TIMEOUT, ""))
                self.assertFalse(owner.done())
            finally:
                release.set()
            self.assertEqual(owner.result(3), OPEN)
        self.assertEqual(self.check(cache, action), OPEN)
        action.assert_called_once()

    def test_waiter_cancellation_does_not_cancel_the_owner(self):
        cache = LeanResultCache()
        started, release, stopped = (threading.Event() for _ in range(3))

        def run():
            started.set()
            self.assertTrue(release.wait(3))
            return COMPLETE

        action = Mock(side_effect=run)
        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(self.check, cache, action)
            self.assertTrue(started.wait(3))
            follower = workers.submit(self.check, cache, action, cancelled=stopped.is_set)
            try:
                self.wait_for_stat(cache, "coalesced", 1)
                stopped.set()
                self.assertEqual(follower.result(3).result, (False, LEAN_STOPPED, ""))
                self.assertFalse(owner.done())
            finally:
                release.set()
            self.assertEqual(owner.result(3), COMPLETE)
        action.assert_called_once()

    def test_transient_failure_is_not_retained_and_waiter_retries(self):
        cache = LeanResultCache()
        started, release = threading.Event(), threading.Event()
        transient = CheckOutcome((False, LEAN_TIMEOUT, ""))
        calls = []

        def run():
            calls.append(True)
            if len(calls) == 1:
                started.set()
                self.assertTrue(release.wait(3))
                return transient
            return COMPLETE

        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(self.check, cache, run)
            self.assertTrue(started.wait(3))
            follower = workers.submit(self.check, cache, run)
            try:
                self.wait_for_stat(cache, "coalesced", 1)
            finally:
                release.set()
            self.assertEqual(owner.result(3), transient)
            self.assertEqual(follower.result(3), COMPLETE)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.check(cache, Mock(side_effect=AssertionError("Unexpected replay"))), COMPLETE)

    def test_startup_exception_releases_waiters_and_does_not_poison_key(self):
        cache = LeanResultCache()
        started, release = threading.Event(), threading.Event()
        calls = []

        def run():
            calls.append(True)
            if len(calls) == 1:
                started.set()
                self.assertTrue(release.wait(3))
                raise OSError("compiler unavailable")
            return COMPLETE

        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(self.check, cache, run)
            self.assertTrue(started.wait(3))
            follower = workers.submit(self.check, cache, run)
            try:
                self.wait_for_stat(cache, "coalesced", 1)
            finally:
                release.set()
            with self.assertRaises(OSError):
                owner.result(3)
            self.assertEqual(follower.result(3), COMPLETE)
        self.assertEqual(cache.snapshot()["exceptions"], 1)
        self.assertEqual(cache.snapshot()["active"], 0)

    def test_separate_session_scopes_do_not_share_live_cancellation(self):
        cache = LeanResultCache()
        started, release, stopped = (threading.Event() for _ in range(3))

        def first_run():
            started.set()
            self.assertTrue(release.wait(3))
            return COMPLETE

        with ThreadPoolExecutor(max_workers=1) as workers:
            owner = workers.submit(self.check, cache, first_run, scope="first", cancelled=stopped.is_set)
            self.assertTrue(started.wait(3))
            try:
                self.assertEqual(self.check(cache, lambda: OPEN, scope="second"), OPEN)
                stopped.set()
            finally:
                release.set()
            self.assertEqual(owner.result(3).result, (False, LEAN_STOPPED, ""))
        self.assertEqual(self.check(cache, Mock(side_effect=AssertionError("Unexpected replay"))), OPEN)
        self.assertEqual(cache.snapshot()["runs"], 2)

    def test_cancellation_and_expired_deadlines_are_respected_on_cache_hits(self):
        cache = LeanResultCache()
        action = Mock(return_value=COMPLETE)
        self.check(cache, action)
        self.assertEqual(self.check(cache, action, timeout=0).result, (False, LEAN_TIMEOUT, ""))
        self.assertEqual(self.check(cache, action, cancelled=lambda: True).result, (False, LEAN_STOPPED, ""))
        action.assert_called_once()

    def test_lru_entry_limit_and_byte_limit(self):
        cache = LeanResultCache(max_entries=2)
        action = Mock(return_value=COMPLETE)
        for source in ["a", "b", "a", "c", "a", "b"]:
            self.check(cache, action, source)
        self.assertEqual(action.call_count, 4)
        self.assertEqual(cache.snapshot()["entries"], 2)
        self.assertEqual(cache.snapshot()["evictions"], 2)
        small = LeanResultCache(max_bytes=cache.snapshot()["bytes"] // 2)
        for source in ["a", "b", "c", "d"]:
            self.check(small, action, source)
            self.assertLessEqual(small.snapshot()["bytes"], small.max_bytes)
            self.assertLessEqual(small.snapshot()["entries"], 1)
        tiny = LeanResultCache(max_bytes=1)
        self.check(tiny, action)
        self.assertEqual(tiny.snapshot()["entries"], 0)
        self.assertEqual(tiny.snapshot()["bytes"], 0)

    def test_environment_invalidation_leaves_other_completed_results(self):
        cache = LeanResultCache()
        action = Mock(return_value=COMPLETE)
        self.check(cache, action, environment="old")
        self.check(cache, action, environment="other")
        cache.invalidate("old")
        self.check(cache, action, environment="other")
        self.check(cache, action, environment="old")
        self.assertEqual(action.call_count, 3)
        cache.invalidate()
        self.assertEqual(cache.snapshot()["bytes"], 0)
        self.assertEqual(cache.snapshot()["entries"], 0)

    def test_invalidation_detaches_waiters_and_blocks_stale_inflight_publication(self):
        cache = LeanResultCache()
        started, release = threading.Event(), threading.Event()

        def old_run():
            started.set()
            self.assertTrue(release.wait(3))
            return OPEN

        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(self.check, cache, old_run)
            self.assertTrue(started.wait(3))
            follower = workers.submit(self.check, cache, lambda: COMPLETE)
            try:
                self.wait_for_stat(cache, "coalesced", 1)
                cache.invalidate()
                self.assertEqual(follower.result(3), COMPLETE)
            finally:
                release.set()
            self.assertEqual(owner.result(3), OPEN)
        self.assertEqual(self.check(cache, Mock(side_effect=AssertionError("Unexpected replay"))), COMPLETE)
        self.assertEqual(cache.snapshot()["active"], 0)

    def test_callbacks_run_without_cache_lock_and_bad_outputs_cleanup(self):
        cache = LeanResultCache()

        def action():
            self.assertEqual(cache.snapshot()["active"], 1)
            return COMPLETE

        self.assertEqual(self.check(cache, action, cancelled=lambda: cache.snapshot()["active"] < 0), COMPLETE)
        with self.assertRaises(TypeError):
            self.check(cache, lambda: (True, "wrong return type", ""), "new")
        self.assertEqual(cache.snapshot()["active"], 0)

    def test_invalid_bounds_are_rejected(self):
        for field in ["max_entries", "max_bytes"]:
            for value in [-1, True, 1.5]:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    LeanResultCache(**{field: value})


if __name__ == "__main__":
    unittest.main()

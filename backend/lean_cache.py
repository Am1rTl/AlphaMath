"""Bounded reuse of completed Lean checks, separate from worker lifetimes.

The caller owns the environment fingerprint and decides which compiler outcomes
are reproducible.  Cache entries compare the complete source, not printed goals.
Concurrent requests share work only inside their cancellation scope; completed
results can be reused by any scope with the same environment.
"""
from collections import OrderedDict
from dataclasses import dataclass
import sys
import threading
import time
from typing import Callable, Hashable


LEAN_TIMEOUT = "Lean check timed out"
LEAN_STOPPED = "Lean session stopped"


@dataclass(frozen=True)
class CheckOutcome:
    result: tuple[bool, str, str]
    axioms: str = ""
    cacheable: bool = False


@dataclass
class _Flight:
    generation: int
    done: bool = False
    outcome: CheckOutcome | None = None


class LeanResultCache:
    """An LRU for finished checks and a rendezvous for identical live requests.

    ``max_bytes`` bounds conservatively accounted retained source/result objects;
    ``max_entries`` also bounds per-entry dictionary overhead. Active caller-owned
    requests are not retained entries, and are bounded by the caller's admission
    policy. Setting either bound to zero disables retention, but still coalesces
    requests that are already in flight.

    ``action`` must enforce its own execution deadline. This class enforces the
    same deadline while waiting and before returning a hit. It never holds its
    lock while executing user callbacks.
    """

    def __init__(self, max_entries: int = 256, max_bytes: int = 8 * 1024 * 1024):
        if type(max_entries) is not int or max_entries < 0:
            raise ValueError("max_entries must be a nonnegative integer")
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("max_bytes must be a nonnegative integer")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._condition = threading.Condition()
        self._entries = OrderedDict()
        self._flights = {}
        self._generation = 0
        self._bytes = 0
        self._stats = dict(requests=0, hits=0, coalesced=0, runs=0,
                           evictions=0, invalidations=0, exceptions=0,
                           timeouts=0, cancellations=0)

    @staticmethod
    def _interrupted(deadline, cancelled):
        if cancelled():
            return CheckOutcome((False, LEAN_STOPPED, ""))
        if time.monotonic() >= deadline:
            return CheckOutcome((False, LEAN_TIMEOUT, ""))
        return None

    @staticmethod
    def _entry_bytes(key, outcome):
        # Include Python's Unicode storage (not just UTF-8 length), tuple and
        # object headers, plus an allowance for OrderedDict's per-entry nodes.
        return (256 + sys.getsizeof(key) + sum(sys.getsizeof(part) for part in key)
                + sys.getsizeof(outcome) + sys.getsizeof(outcome.result)
                + sum(sys.getsizeof(part) for part in outcome.result)
                + sys.getsizeof(outcome.axioms))

    def get_or_run(self, environment: str, source: str,
                   action: Callable[[], CheckOutcome], *, deadline: float,
                   cancelled: Callable[[], bool], flight_scope: Hashable) -> CheckOutcome:
        """Return a matching result, share a live check, or execute ``action``.

        A waiting caller's timeout/cancellation never cancels the owner. If an
        owner fails transiently or raises, waiters may try again within their
        own deadlines. Use a session identifier as ``flight_scope`` when stopping
        one session kills only that session's compiler processes.
        """
        with self._condition:
            self._stats["requests"] += 1
        result = self._get_or_run((environment, source), action, deadline,
                                  cancelled, flight_scope)
        with self._condition:
            if result.result == (False, LEAN_TIMEOUT, ""):
                self._stats["timeouts"] += 1
            elif result.result == (False, LEAN_STOPPED, ""):
                self._stats["cancellations"] += 1
        return result

    def _get_or_run(self, key, action, deadline, cancelled, flight_scope):
        joined = False
        while True:
            interrupted = self._interrupted(deadline, cancelled)
            if interrupted is not None:
                return interrupted
            cached = None
            with self._condition:
                entry = self._entries.get(key)
                if entry is not None:
                    self._entries.move_to_end(key)
                    cached = entry[0]
                    self._stats["hits"] += 1
                else:
                    flight_key = (key, flight_scope, self._generation)
                    flight = self._flights.get(flight_key)
                    if flight is None:
                        flight = _Flight(self._generation)
                        self._flights[flight_key] = flight
                        self._stats["runs"] += 1
                        break
                    if not joined:
                        self._stats["coalesced"] += 1
                        joined = True
                    # Poll only the cancellation predicate; completed checks and
                    # invalidations wake waiters immediately through notify_all.
                    self._condition.wait(timeout=min(0.05, max(0, deadline - time.monotonic())))
                    if (flight.done and flight.outcome is not None
                            and flight.outcome.cacheable
                            and flight.generation == self._generation):
                        cached = flight.outcome
            if cached is not None:
                return self._interrupted(deadline, cancelled) or cached

        # The owner is the only caller executing this action for this live key.
        # Always wake waiters, including when startup raises or code is cancelled.
        try:
            outcome = action()
            if not isinstance(outcome, CheckOutcome):
                raise TypeError("Lean cache action must return CheckOutcome")
            outcome = self._interrupted(deadline, cancelled) or outcome
        except BaseException:
            with self._condition:
                self._stats["exceptions"] += 1
                flight.done = True
                self._flights.pop(flight_key, None)
                self._condition.notify_all()
            raise
        with self._condition:
            if outcome.cacheable and flight.generation == self._generation:
                cost = self._entry_bytes(key, outcome)
                if self.max_entries and cost <= self.max_bytes:
                    previous = self._entries.pop(key, None)
                    if previous is not None:
                        self._bytes -= previous[1]
                    while self._entries and (len(self._entries) >= self.max_entries
                                             or self._bytes + cost > self.max_bytes):
                        _, (_, removed_cost) = self._entries.popitem(last=False)
                        self._bytes -= removed_cost
                        self._stats["evictions"] += 1
                    self._entries[key] = (outcome, cost)
                    self._bytes += cost
            flight.outcome = outcome
            flight.done = True
            self._flights.pop(flight_key, None)
            self._condition.notify_all()
        return outcome

    def invalidate(self, environment: str | None = None):
        """Discard matching entries and prevent older results being retained.

        Advancing a generation also detaches waiters from older computations.
        Running actions are not killed; their owners remain responsible for
        cancellation and any validation needed when dependencies change.
        """
        with self._condition:
            if environment is None:
                self._entries.clear()
                self._bytes = 0
            else:
                for key in [key for key in self._entries if key[0] == environment]:
                    self._bytes -= self._entries.pop(key)[1]
            self._generation += 1
            self._stats["invalidations"] += 1
            self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            return dict(self._stats, entries=len(self._entries), bytes=self._bytes,
                        active=len(self._flights), maxEntries=self.max_entries,
                        maxBytes=self.max_bytes)

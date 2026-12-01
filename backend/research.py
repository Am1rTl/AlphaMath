"""Per-search accounting, shared by the search loop and its model client."""
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Optional


class BudgetExceeded(Exception):
    pass


class ModelCallLimitExceeded(BudgetExceeded):
    def __init__(self):
        super().__init__("Model call limit reached")


@dataclass
class SearchBudget:
    max_nodes: int = 128
    max_seconds: int = 300
    max_calls: int = 24
    calls: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_reports: int = 0
    max_output_tokens: Optional[int] = None
    model: str = ""
    reasoning_effort: str = ""
    service_tier: str = ""
    started: float = field(default_factory=time.monotonic)
    _counter_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def remaining(self):
        seconds = self.max_seconds - (time.monotonic() - self.started)
        if seconds <= 0:
            raise BudgetExceeded("Session time limit reached")
        return seconds

    def before_model(self, request_limit=45, *, minimum_time=0):
        timeout = min(request_limit, self.remaining())
        if timeout < minimum_time:
            raise BudgetExceeded(f"Only {timeout:.0f}s left in this attempt; deferring model requests (need {minimum_time:.0f}s)")
        with self._counter_lock:
            if self.calls >= self.max_calls:
                raise ModelCallLimitExceeded()
            self.calls += 1
        return timeout

    def calls_left(self):
        with self._counter_lock:
            return self.max_calls - self.calls

    def set_max_calls(self, max_calls):
        with self._counter_lock:
            self.max_calls = max_calls

    def record_usage(self, tokens, cost):
        with self._counter_lock:
            self.tokens += tokens
            if cost is not None:
                self.cost_usd += float(cost)
                self.cost_reports += 1

    def snapshot(self):
        with self._counter_lock:
            return dict(nodesLimit=self.max_nodes, secondsLimit=self.max_seconds,
                        callsLimit=self.max_calls, calls=self.calls, tokens=self.tokens,
                        elapsedSeconds=round(time.monotonic() - self.started, 3),
                        costUSD=self.cost_usd if self.cost_reports == self.calls else None)


active_budget = ContextVar("active_budget", default=None)

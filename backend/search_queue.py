"""FIFO queue of runnable search attempts. Delayed retries occupy no worker."""
from collections import OrderedDict
from dataclasses import asdict, dataclass
import threading
import time
from lean_limits import DEFAULT_LEAN_CHECK_SECONDS, MAX_LEAN_CHECK_SECONDS, MIN_LEAN_CHECK_SECONDS


MAX_PROVIDER_CONCURRENCY = 64
MAX_MODEL_CALLS_PER_ATTEMPT = 100000
MAX_OUTPUT_TOKENS_PER_REQUEST = 1000000


@dataclass(frozen=True)
class SearchSettings:
    maxConcurrent: int = 1
    maxCalls: int = 24
    maxOutputTokens: int = 8192
    maxNodes: int = 128
    maxSeconds: int = 300
    maxAttempts: int = 0
    maxConcurrentLean: int = 0
    leanCheckSeconds: int = DEFAULT_LEAN_CHECK_SECONDS

    @classmethod
    def updated(cls, old, changes, *, lean_capacity):
        fields = asdict(old)
        if not isinstance(changes, dict) or set(changes) - fields.keys():
            raise ValueError("Unknown search setting")
        fields.update(changes)
        for key, value in fields.items():
            minimum = {"maxNodes": 3, "maxAttempts": 0, "maxConcurrentLean": 0,
                       "leanCheckSeconds": MIN_LEAN_CHECK_SECONDS}.get(key, 1)
            maximum = {"maxConcurrent": MAX_PROVIDER_CONCURRENCY, "maxConcurrentLean": lean_capacity,
                       "maxCalls": MAX_MODEL_CALLS_PER_ATTEMPT, "maxOutputTokens": MAX_OUTPUT_TOKENS_PER_REQUEST,
                       "maxNodes": 100000,
                       "maxSeconds": 604800, "maxAttempts": 100000, "leanCheckSeconds": MAX_LEAN_CHECK_SECONDS}[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key} must be an integer from {minimum} to {maximum}")
        return cls(**fields)


class SearchQueue:
    def __init__(self, limit, run):
        self.lock = threading.RLock()
        self.limit = limit
        self.run = run
        self.pending = OrderedDict()
        self.active = set()
        self.timer = None

    def resize(self, limit):
        with self.lock:
            self.limit = limit
            self._dispatch()

    def submit(self, session, delay=0):
        with self.lock:
            self.pending[session.id] = (session, time.monotonic() + delay)
            self._dispatch()

    def cancel(self, key):
        with self.lock:
            self.pending.pop(key, None)
            self._dispatch()

    def has_ready_waiter(self):
        with self.lock:
            now = time.monotonic()
            return any(key not in self.active and due <= now
                       for key, (_session, due) in self.pending.items())

    def counts(self):
        with self.lock:
            return dict(running=len(self.active), queued=len(self.pending))

    def _dispatch(self):
        # Caller holds the lock. A retry queued by the current worker becomes
        # eligible only after its finally block has released that job ID.
        if self.timer:
            self.timer.cancel()
            self.timer = None
        delay = None
        for key, (session, due) in list(self.pending.items()):
            if len(self.active) >= self.limit:
                break
            if key in self.active:
                continue
            remaining = due - time.monotonic()
            if remaining > 0:
                delay = remaining if delay is None else min(delay, remaining)
                continue
            self.pending.pop(key)
            self.active.add(key)
            thread = threading.Thread(target=self._work, args=(session,), daemon=True,
                                      name=f"proof-{key[:8]}")
            session.thread = thread
            thread.start()
        if delay is not None:
            self.timer = threading.Timer(delay, self._wake)
            self.timer.daemon = True
            self.timer.start()

    def _wake(self):
        with self.lock:
            self._dispatch()

    def _work(self, session):
        try:
            self.run(session)
        finally:
            with self.lock:
                self.active.discard(session.id)
                self._dispatch()

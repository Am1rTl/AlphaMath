"""Process-wide admission for actual model calls, including interactive previews."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import threading


# Extra proposals are disposable: if an ordinary caller is waiting, skip them.
spare_proposal = ContextVar("spare_proposal", default=False)


class NoSpareSlot(Exception):
    pass


class GenerationSlots:
    def __init__(self, limit=1):
        self.condition = threading.Condition()
        self.limit = limit
        self.active = 0
        self.waiting = deque()

    def resize(self, limit):
        with self.condition:
            self.limit = limit
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return {"active": self.active, "limit": self.limit}

    def extra_capacity(self):
        with self.condition:
            # Leave one admission for the primary proposal.
            return 0 if self.waiting else max(0, self.limit - self.active - 1)

    @contextmanager
    def slot(self, timeout=None):
        with self.condition:
            if spare_proposal.get():
                if self.waiting or self.active >= self.limit:
                    raise NoSpareSlot()
            else:
                ticket = object()
                self.waiting.append(ticket)
                try:
                    if not self.condition.wait_for(
                        lambda: self.waiting[0] is ticket and self.active < self.limit, timeout
                    ):
                        raise TimeoutError("Timed out waiting for a model request slot")
                finally:
                    self.waiting.remove(ticket)
                    self.condition.notify_all()
            self.active += 1
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()


provider_slots = GenerationSlots()

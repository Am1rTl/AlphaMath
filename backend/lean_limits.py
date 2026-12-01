"""Process-wide admission for independent Lean sandboxes on a Linux host."""
import os
import threading
from contextlib import contextmanager
from pathlib import Path


GIB = 1024 ** 3
# Lean's -M2048 limit covers its own allocations. Allow additional runtime overhead.
CHECK_MEMORY = 5 * GIB // 2
SERVICE_RESERVE = GIB


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _memory_available(meminfo):
    for line in meminfo.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    return 0


def _cgroup_capacity(cpus, available, group, root):
    while True:
        quota = _read(group / "cpu.max").split()
        if len(quota) == 2 and quota[0] != "max":
            cpus = min(cpus, max(1, int(quota[0]) // int(quota[1])))
        ceilings = [_read(group / name) for name in ("memory.high", "memory.max")]
        finite = [int(value) for value in ceilings if value.isdecimal()]
        if finite:
            used = int(_read(group / "memory.current") or 0)
            # Inactive file pages can be reclaimed under pressure, including Mathlib imports.
            for line in _read(group / "memory.stat").splitlines():
                if line.startswith("inactive_file "):
                    used = max(0, used - int(line.split()[1]))
                    break
            available = min(available, min(finite) - used)
        if group == root:
            break
        group = group.parent
    return max(1, min(cpus, (available - SERVICE_RESERVE) // CHECK_MEMORY))


def lean_capacity():
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return 1
    available = _memory_available(_read(Path("/proc/meminfo")))
    root = Path("/sys/fs/cgroup")
    for line in _read(Path("/proc/self/cgroup")).splitlines():
        if line.startswith("0::/"):
            group = (root / line[4:]).resolve()
            if group.is_relative_to(root) and group.is_dir():
                return _cgroup_capacity(cpus, available, group, root)
    return 1


class LeanSlots:
    def __init__(self, limit):
        self.limit = limit
        self._semaphore = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._active = 0
        self._peak = 0

    @contextmanager
    def slot(self, timeout=None):
        if not self._semaphore.acquire(timeout=timeout):
            raise TimeoutError("Timed out waiting for a Lean sandbox")
        with self._lock:
            self._active += 1
            self._peak = max(self._active, self._peak)
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1
            self._semaphore.release()

    def snapshot(self):
        with self._lock:
            return {"limit": self.limit, "active": self._active, "peak": self._peak}


lean_slots = LeanSlots(lean_capacity())

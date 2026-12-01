import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from lean_limits import GIB, LeanSlots, _cgroup_capacity


class TestLeanCapacity(unittest.TestCase):
    def test_inherited_cpu_and_memory_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "system.slice"
            group = parent / "search.service"
            group.mkdir(parents=True)
            (group / "memory.high").write_text(str(10 * GIB))
            (group / "memory.current").write_text(str(2 * GIB))
            (group / "memory.stat").write_text(f"inactive_file {GIB}")
            self.assertEqual(_cgroup_capacity(4, 16 * GIB, group, root), 3)
            (parent / "cpu.max").write_text("200000 100000")
            self.assertEqual(_cgroup_capacity(4, 16 * GIB, group, root), 2)
            (parent / "memory.max").write_text(str(3 * GIB))
            self.assertEqual(_cgroup_capacity(4, 16 * GIB, group, root), 1)
            self.assertEqual(_cgroup_capacity(4, 0, group, root), 1)

    def test_admission_metrics_and_cleanup(self):
        slots = LeanSlots(2)
        with slots.slot(), slots.slot():
            self.assertEqual(slots.snapshot(), {"capacity": 2, "limit": 2, "active": 2, "peak": 2})
            with self.assertRaises(TimeoutError), slots.slot(timeout=0):
                self.fail("An extra sandbox was admitted")
        with self.assertRaises(ValueError), slots.slot():
            raise ValueError()
        self.assertEqual(slots.snapshot(), {"capacity": 2, "limit": 2, "active": 0, "peak": 2})

    def test_lowering_limit_lets_running_checks_finish(self):
        slots = LeanSlots(2)
        with slots.slot():
            with slots.slot():
                slots.resize(1)
                self.assertEqual(slots.limit, 1)
                self.assertEqual(slots.snapshot()["active"], 2)
            with self.assertRaises(TimeoutError), slots.slot(timeout=0):
                self.fail("A sandbox was admitted at the new limit")
        with slots.slot(timeout=0):
            self.assertEqual(slots.snapshot()["active"], 1)

    def test_automatic_limit_wakes_waiting_checks(self):
        slots = LeanSlots(2)
        slots.resize(1)

        def verify():
            with slots.slot(timeout=2):
                return slots.snapshot()["active"]

        with ThreadPoolExecutor(max_workers=1) as pool, slots.slot():
            waiting = pool.submit(verify)
            with self.assertRaises(FutureTimeoutError):
                waiting.result(timeout=.05)
            slots.resize(0)
            self.assertEqual(waiting.result(timeout=1), 2)

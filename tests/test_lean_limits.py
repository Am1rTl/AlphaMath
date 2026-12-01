import sys
import tempfile
import unittest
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
            self.assertEqual(slots.snapshot(), {"limit": 2, "active": 2, "peak": 2})
            with self.assertRaises(TimeoutError), slots.slot(timeout=0):
                self.fail("An extra sandbox was admitted")
        with self.assertRaises(ValueError), slots.slot():
            raise ValueError()
        self.assertEqual(slots.snapshot(), {"limit": 2, "active": 0, "peak": 2})

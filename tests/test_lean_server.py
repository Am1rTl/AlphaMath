from concurrent.futures import ThreadPoolExecutor
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from lean_server import LeanServerProcess


@unittest.skipUnless(shutil.which("lake"), "Lean toolchain required")
class TestLeanServer(unittest.TestCase):
    def test_consecutive_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            shutil.copy(ROOT / "Lean/lean-toolchain", project)
            (project / "lakefile.toml").write_text('name = "test"\n')
            lean = LeanServerProcess(project)
            try:
                header = "example (n : Nat) : n + 0 = n := by\n  "
                for tactic, valid, complete in [
                    ("skip", True, False), ("rfl", True, True),
                    ("exact false", False, False), ("sorry", False, False),
                    ("skip", True, False), ("rfl", True, True),
                ]:
                    with self.subTest(tactic=tactic):
                        ok, message, goal = lean.verify(header + tactic, timeout=20)
                        self.assertEqual(ok, valid, message)
                        self.assertEqual(ok and not goal, complete, message)
                        if valid and not complete:
                            self.assertIn("⊢", goal)
                ok, message, _ = lean.verify(header + "have hav\u200b\u200boid := n")
                self.assertFalse(ok)
                self.assertIn("line 2, column", message)
                self.assertIn("hav⟨U+200B⟩⟨U+200B⟩oid", message)
                header = "axiom unreviewed : False\ntheorem checked : False := by"
                ok, report = lean.audit(header + "\n  exact unreviewed", header, 10)
                self.assertFalse(ok)
                self.assertIn("unreviewed", report)
                header = "example : True := by"
                self.assertTrue(lean.audit(header + "\n  trivial", header, 10)[0])
                # Interleave two audits after Lean prints the declaration-specific report.
                barrier = threading.Barrier(2)
                verify = lean.verify
                def simultaneous_report(text, timeout):
                    result = verify(text, timeout)
                    barrier.wait(timeout=10)
                    return result
                lean.verify = simultaneous_report
                def audit(name):
                    header = f"theorem {name} : True := by"
                    return lean.audit(header + "\n  trivial", header, 10)
                with ThreadPoolExecutor(max_workers=2) as workers:
                    results = list(workers.map(audit, ["firstProof", "secondProof"]))
                self.assertTrue(all(ok for ok, _ in results), results)
            finally:
                lean.shutdown()

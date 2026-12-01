from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from lean_server import LeanServerProcess
from lean_cache import CheckOutcome


class TestLeanDeadline(unittest.TestCase):
    def test_configured_check_can_exceed_ninety_seconds(self):
        service = Mock(unsafe=True, reuse_enabled=False)
        service.execute.return_value = CheckOutcome((True, "Proof complete", ""))
        with patch("lean_server.time.monotonic", return_value=1000):
            lean = LeanServerProcess(ROOT / "Lean", service=service)
            lean.verify("example : True := by trivial", timeout=120)
        self.assertEqual(service.prepare.call_args.args[0], 1120)
        self.assertEqual(service.execute.call_args.args[2], 1120)


class TestLeanAudit(unittest.TestCase):
    """Target binding is checked even on hosts without a Lean installation."""

    def setUp(self):
        self.lean = LeanServerProcess.__new__(LeanServerProcess)
        self.lean.output = threading.local()
        self.lean.verify_fresh = Mock()

    def _report(self, report):
        def verify(source, timeout):
            self.lean.output.axioms = report
            return True, "Proof complete", ""
        self.lean.verify_fresh.side_effect = verify

    def test_rejects_decoy_theorem_before_running_compiler(self):
        header = """theorem decoy : True := by
  trivial
axiom bad : False
theorem target : False := by"""
        ok, report = self.lean.audit(header + "\n  exact bad", header, 10)
        self.assertFalse(ok)
        self.assertIn("Invalid selected statement", report)
        self.lean.verify_fresh.assert_not_called()

    def test_ignores_declaration_text_inside_comments(self):
        header = """/-
theorem decoy : True := by
-/
theorem Selected.α₁' : True := by"""
        self._report("'Selected.α₁'' does not depend on any axioms")
        ok, _ = self.lean.audit(header + "\n  trivial", header, 10)
        self.assertTrue(ok)
        checked = self.lean.verify_fresh.call_args.args[0]
        self.assertTrue(checked.endswith("\n#print axioms Selected.α₁'"))

    def test_requires_exact_header_and_a_new_line(self):
        header = "theorem target : True := by"
        for source in [header, header + " trivial", header.replace("True", "False") + "\n  trivial"]:
            with self.subTest(source=source):
                ok, report = self.lean.audit(source, header, 10)
                self.assertFalse(ok)
                self.assertIn("does not extend", report)
        self.lean.verify_fresh.assert_not_called()

    def test_rejects_foreign_or_missing_axiom_report(self):
        header = "theorem target : True := by"
        for report in ["", "'decoy' does not depend on any axioms",
                       "'target' depends on axioms: [unreviewed]",
                       "'target' depends on axioms: [sorryAx]"]:
            with self.subTest(report=report):
                self._report(report)
                self.assertFalse(self.lean.audit(header + "\n  trivial", header, 10)[0])

    def test_preserves_reviewed_axiom_policy(self):
        header = "theorem target : True := by"
        for report in ["'target' does not depend on any axioms",
                       "'target' depends on axioms: [propext, Classical.choice, Quot.sound]"]:
            with self.subTest(report=report):
                self._report(report)
                self.assertTrue(self.lean.audit(header + "\n  trivial", header, 10)[0])

    def test_example_is_renamed_at_the_parsed_declaration(self):
        header = """/- example decoy -/
example : True := by"""
        self._report("'AlphaMathAuditedExample_fixture' does not depend on any axioms")
        with patch("lean_server.uuid.uuid4") as unique:
            unique.return_value.hex = "fixture"
            self.assertTrue(self.lean.audit(header + "\n  trivial", header, 10)[0])
        checked = self.lean.verify_fresh.call_args.args[0]
        self.assertIn("/- example decoy -/\ntheorem AlphaMathAuditedExample_fixture : True", checked)
        self.assertTrue(checked.endswith("\n#print axioms AlphaMathAuditedExample_fixture"))


@unittest.skipUnless(shutil.which("lean"), "Lean toolchain required")
class TestLeanAuditCompilerFixtures(unittest.TestCase):
    """Compile only these fixed, trusted fixtures; no runtime sandbox fallback."""

    def test_fixed_qualified_unicode_and_anonymous_targets_match_compiler_reports(self):
        fixtures = [
            ("theorem Identity.reflexive (n : Nat) : n = n := by", "Identity.reflexive"),
            ("theorem Algebra.α₁' (n : Nat) : n + 0 = n := by", "Algebra.α₁'"),
            ("theorem _root_.Identity.reflexive (n : Nat) : n = n := by", "Identity.reflexive"),
            ("/- The anonymous declaration is the audit target. -/\nexample (n : Nat) : n = n := by",
             "AlphaMathAuditedExample_compiler_fixture"),
        ]
        for header, name in fixtures:
            with self.subTest(name=name):
                lean = LeanServerProcess.__new__(LeanServerProcess)
                lean.output = threading.local()

                def compile_fixture(source, timeout):
                    # This direct compiler invocation is only for the literal,
                    # benign core-Lean fixtures above. Production replay stays
                    # covered separately through the real namespace sandbox.
                    result = subprocess.run(
                        ["lean", "-j2", "-M512", "--stdin", "--json"], input=source,
                        text=True, capture_output=True, timeout=timeout, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    diagnostics = [json.loads(line) for line in result.stdout.splitlines()]
                    lean.output.axioms = diagnostics[-1]["data"]
                    return True, "Proof complete", ""

                lean.verify_fresh = compile_fixture
                with patch("lean_server.uuid.uuid4") as unique:
                    unique.return_value.hex = "compiler_fixture"
                    ok, report = lean.audit(header + "\n  rfl", header, 20)
                self.assertTrue(ok, report)
                self.assertEqual(report, f"'{name}' does not depend on any axioms")

    def test_old_decoy_attack_is_valid_lean_but_is_now_rejected(self):
        header = """theorem decoy : True := by
  trivial
axiom bad : False
theorem target : False := by"""
        source = header + "\n  exact bad"
        compiled = subprocess.run(["lean", "--stdin", "--json"], input=source + "\n#print axioms decoy",
                                  text=True, capture_output=True, timeout=20, check=False)
        self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
        self.assertIn("'decoy' does not depend on any axioms", compiled.stdout)
        lean = LeanServerProcess.__new__(LeanServerProcess)
        lean.verify_fresh = Mock()
        self.assertFalse(lean.audit(source, header, 10)[0])
        lean.verify_fresh.assert_not_called()


@unittest.skipUnless(shutil.which("lake"), "Lean toolchain required")
class TestLeanServer(unittest.TestCase):
    def test_mounted_compiled_module_is_reused_and_invalidated_after_rebuild(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            shutil.copy(ROOT / "Lean/lean-toolchain", project)
            (project / "lakefile.toml").write_text('name = "test"\n')
            build = project / ".lake/build/lib/lean"
            build.mkdir(parents=True)
            fixture = project / "ReusableFixture.lean"

            def compile_fixture(value):
                # Only this fixed, trusted data definition is compiled outside
                # the runtime sandbox. Candidate checks below use production.
                fixture.write_text(f"def fixtureValue : Nat := {value}\n")
                result = subprocess.run(
                    ["lean", "-o", str(build / "ReusableFixture.olean"), str(fixture)],
                    cwd=project, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            compile_fixture(3)
            lean = LeanServerProcess(project)
            try:
                header = "import ReusableFixture\nexample : fixtureValue = 3 := by"
                source = header + "\n  rfl"
                self.assertTrue(lean.verify(source)[0])
                self.assertTrue(lean.verify(source)[0])
                self.assertEqual(lean.service.snapshot()["cache"]["hits"], 1)
                compile_fixture(4)
                self.assertFalse(lean.verify(source)[0])
                updated = header.replace("= 3", "= 4")
                self.assertTrue(lean.verify(updated + "\n  rfl")[0])
                snapshot = lean.service.snapshot()
                self.assertEqual(snapshot["fallbacks"], 0, snapshot)
                self.assertGreaterEqual(snapshot["environmentChanges"], 1)
                self.assertTrue(lean.audit(updated + "\n  rfl", updated, 20)[0])
            finally:
                lean.shutdown()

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
                snapshot = lean.service.snapshot()
                self.assertEqual(snapshot["fallbacks"], 0, snapshot)
                self.assertEqual(snapshot["workerStarts"], 1, snapshot)
                self.assertGreater(snapshot["workerReuses"], 0, snapshot)
                ok, message, _ = lean.verify(header + "have hav\u200b\u200boid := n")
                self.assertFalse(ok)
                self.assertIn("line 2, column", message)
                self.assertIn("hav⟨U+200B⟩⟨U+200B⟩oid", message)
                header = "theorem decoy : True := by\n  trivial\naxiom unreviewed : False\ntheorem checked : False := by"
                ok, report = lean.audit(header + "\n  exact unreviewed", header, 10)
                self.assertFalse(ok)
                self.assertIn("Invalid selected statement", report)
                header = "example : True := by"
                self.assertTrue(lean.audit(header + "\n  trivial", header, 10)[0])
                # Interleave two audits after Lean prints the declaration-specific report.
                barrier = threading.Barrier(2)
                verify = lean.verify_fresh
                def simultaneous_report(text, timeout):
                    result = verify(text, timeout)
                    barrier.wait(timeout=10)
                    return result
                lean.verify_fresh = simultaneous_report
                def audit(name):
                    header = f"theorem {name} : True := by"
                    return lean.audit(header + "\n  trivial", header, 10)
                with ThreadPoolExecutor(max_workers=2) as workers:
                    results = list(workers.map(audit, ["firstProof", "secondProof"]))
                self.assertTrue(all(ok for ok, _ in results), results)
            finally:
                lean.shutdown()

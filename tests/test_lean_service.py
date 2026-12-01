"""Exercise admission, reuse and audits without executing generated Lean code."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from lean_cache import LEAN_STOPPED, LEAN_TIMEOUT
from lean_limits import LeanSlots
from lean_lsp import LeanLspError, LeanLspTimeout
from lean_server import LeanServerProcess
from lean_service import LeanCheckService, LeanEnvironmentChanged, _kill


HEADER = "theorem checked : True := by"
SOURCE = HEADER + "\n  trivial"


def error(message):
    return [{"severity": "error", "data": message, "pos": {"line": 2, "column": 2}}]


def axiom_report(source, report="'checked' does not depend on any axioms"):
    return [{"severity": "information", "data": report,
             "pos": {"line": len(source.splitlines()), "column": 0}}]


class FakeMonitor:
    def __init__(self):
        self.generation = 0
        self.reusable = True

    def token(self):
        if not self.reusable:
            self.generation += 1
        return f"environment:{self.generation}"

    def close(self):
        self.reusable = False


class FakeWorker:
    def __init__(self, behavior):
        self.behavior = behavior
        self.source = ""
        self.checks = 0
        self.closed = threading.Event()

    def check(self, source, deadline):
        if self.closed.is_set():
            raise LeanLspError("worker stopped")
        self.source = source
        result = self.behavior(self, source, deadline)
        self.checks += 1
        return result

    def close(self):
        self.closed.set()


class FakeCompiler:
    """A process double writing controlled JSON into the real cold output file."""

    def __init__(self, output, behavior, *, timeout=False):
        self.output = output
        self.behavior = behavior
        self.timeout = timeout
        self.returncode = None
        self.killed = False
        self.calls = 0

    def communicate(self, source=None, timeout=None):
        self.calls += 1
        if self.killed:
            self.returncode = -9
            return None, None
        if self.timeout:
            raise subprocess.TimeoutExpired("fixture compiler", timeout)
        messages, self.returncode = self.behavior(source.decode())
        for message in messages:
            self.output.write((json.dumps(message) + "\n").encode())
        return None, None


class TestColdProcessCleanup(unittest.TestCase):
    def test_reaped_cold_process_never_signals_a_reusable_numeric_pid(self):
        process = Mock(pid=999999, returncode=0)
        with patch("lean_service.os.killpg") as killpg:
            _kill(process)
        killpg.assert_not_called()
        process.kill.assert_not_called()


class TestLeanCheckService(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.monitor = FakeMonitor()
        self.slots = LeanSlots(2)
        self.workers = []
        self.compilers = []
        self.command_calls = 0
        self.command_hook = None
        self.worker_behavior = lambda worker, source, deadline: []
        self.compiler_behavior = lambda source: (axiom_report(source), 0)
        self.compiler_timeout = False
        self.compiler_start = None

        def commands(service, deadline):
            self.command_calls += 1
            service.command = ["fixture-cold", str(self.monitor.generation)]
            service.server_command = ["fixture-warm", str(self.monitor.generation)]
            if self.command_hook is not None:
                self.command_hook()
            return self.root / "toolchain"

        def worker_factory(*args, **kwargs):
            worker = FakeWorker(lambda worker, source, deadline:
                                self.worker_behavior(worker, source, deadline))
            self.workers.append(worker)
            return worker

        def compiler_factory(*args, **kwargs):
            if self.compiler_start is not None:
                self.compiler_start()
            compiler = FakeCompiler(kwargs["stdout"], self.compiler_behavior,
                                    timeout=self.compiler_timeout)
            self.compilers.append(compiler)
            return compiler

        self.stack.enter_context(patch("lean_service.lean_slots", self.slots))
        self.stack.enter_context(patch("lean_service.EnvironmentMonitor", return_value=self.monitor))
        self.stack.enter_context(patch.object(LeanCheckService, "_commands", commands))
        self.stack.enter_context(patch("lean_service.LeanLspWorker", side_effect=worker_factory))
        self.stack.enter_context(patch("lean_service.subprocess.Popen", side_effect=compiler_factory))
        self.stack.enter_context(patch("lean_service._kill", side_effect=lambda proc: setattr(proc, "killed", True)))
        self.service = LeanCheckService(self.root, mode="incremental", idle_seconds=3600)
        self.stack.callback(self.service.close)

    def handle(self, scope="session"):
        handle = LeanServerProcess(self.root, service=self.service, flight_scope=scope)
        self.stack.callback(handle.shutdown)
        return handle

    def test_stopped_owner_cannot_borrow_or_start_a_worker(self):
        handle = self.handle()
        handle.shutdown()
        with self.assertRaises(InterruptedError):
            self.service._borrow(handle, SOURCE)
        self.assertEqual(handle.verify(SOURCE), (False, LEAN_STOPPED, ""))
        self.assertEqual(self.workers, [])
        self.assertEqual(self.compilers, [])

    def test_preparation_rebuilds_mounts_if_inputs_change_during_construction(self):
        def change_during_first_watched_build():
            if self.command_calls == 2:
                self.monitor.generation += 1

        self.command_hook = change_during_first_watched_build
        handle = self.handle()
        self.assertEqual(self.command_calls, 3)
        self.assertEqual(self.service.server_command[-1], "1")
        self.assertEqual(self.service._token, self.monitor.token())
        self.assertTrue(handle.verify(SOURCE)[0])

    def test_continuously_changing_preparation_fails_closed(self):
        self.command_hook = lambda: setattr(self.monitor, "generation", self.monitor.generation + 1)
        with self.assertRaises(LeanEnvironmentChanged):
            self.service.prepare(time.monotonic() + 5)
        self.assertEqual(self.command_calls, 4)
        self.assertEqual(self.workers, [])
        self.assertEqual(self.service.cache.snapshot()["entries"], 0)

    def test_dependency_mutation_invalidates_result_and_retires_old_worker(self):
        handle = self.handle()
        self.assertTrue(handle.verify(SOURCE)[0])
        old_worker = self.workers[0]
        self.monitor.generation += 1
        self.worker_behavior = lambda *args: error("unknown identifier 'changed_dependency'")
        rejected = handle.verify(SOURCE)
        self.assertFalse(rejected[0])
        self.assertIn("changed_dependency", rejected[1])
        self.assertTrue(old_worker.closed.is_set())
        self.assertEqual(len(self.workers), 2)
        self.assertEqual(handle.verify(SOURCE), rejected)
        self.assertEqual(self.workers[-1].checks, 1)
        self.assertEqual(self.service.snapshot()["environmentChanges"], 1)

    def test_mutation_during_check_cannot_publish_a_successful_cache_entry(self):
        handle = self.handle()

        def mutate(worker, source, deadline):
            self.monitor.generation += 1
            return []

        self.worker_behavior = mutate
        with self.assertRaises(LeanEnvironmentChanged):
            handle.verify(SOURCE)
        self.assertEqual(self.service.cache.snapshot()["entries"], 0)
        self.assertEqual(self.slots.snapshot()["active"], 0)
        self.worker_behavior = lambda *args: []
        self.assertTrue(handle.verify(SOURCE)[0])

    def test_final_audit_always_starts_fresh_compiler_after_warm_cache_hit(self):
        handle = self.handle()
        replay = SOURCE + "\n#print axioms checked"
        self.worker_behavior = lambda worker, source, deadline: axiom_report(source)
        self.assertTrue(handle.verify(replay)[0])
        self.assertTrue(handle.verify(replay)[0])
        self.assertEqual(self.service.cache.snapshot()["hits"], 1)
        self.assertTrue(handle.audit(SOURCE, HEADER, 5)[0])
        self.compiler_behavior = lambda source: (axiom_report(
            source, "'checked' depends on axioms: [sorryAx]"), 0)
        accepted, report = handle.audit(SOURCE, HEADER, 5)
        self.assertFalse(accepted)
        self.assertIn("sorryAx", report)
        self.assertEqual(len(self.compilers), 2)
        self.assertEqual(sum(worker.checks for worker in self.workers), 1)
        self.assertEqual(self.slots.snapshot()["active"], 0)

    def test_round_handle_shutdown_preserves_shared_service_cache_and_idle_worker(self):
        first = self.handle("round-session")
        self.assertTrue(first.verify(SOURCE)[0])
        first.shutdown()
        self.assertFalse(self.service._closed.is_set())
        self.assertFalse(self.workers[0].closed.is_set())
        second = self.handle("round-session")
        self.assertTrue(second.verify(SOURCE)[0])
        self.assertTrue(second.verify(SOURCE + "\n")[0])
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.workers[0].checks, 2)
        self.assertEqual(self.service.cache.snapshot()["hits"], 1)

    def test_semantic_rejection_is_reused_but_resource_failure_is_retried(self):
        handle = self.handle()
        self.worker_behavior = lambda *args: error("unknown identifier 'missing'")
        first = handle.verify(SOURCE)
        self.assertEqual(handle.verify(SOURCE), first)
        self.assertEqual(self.workers[0].checks, 1)
        self.worker_behavior = lambda *args: error("maximum number of heartbeats exceeded")
        for _ in range(2):
            result = handle.verify(SOURCE + "\n-- expensive candidate")
            self.assertFalse(result[0])
            self.assertIn("heartbeats", result[1])
        self.assertEqual(self.workers[0].checks, 3)
        self.assertEqual(self.service.cache.snapshot()["entries"], 1)

    def test_lsp_failure_falls_back_cold_and_does_not_cache_cold_timeout(self):
        handle = self.handle()

        def unavailable(*args):
            raise LeanLspError("protocol worker exited")

        self.worker_behavior = unavailable
        self.compiler_timeout = True
        self.assertEqual(handle.verify(SOURCE), (False, LEAN_TIMEOUT, ""))
        self.assertEqual(self.service.cache.snapshot()["entries"], 0)
        self.assertEqual(len(self.compilers), 1)
        self.assertTrue(self.compilers[0].killed)
        self.assertTrue(self.workers[0].closed.is_set())
        self.assertEqual(self.slots.snapshot()["active"], 0)
        self.worker_behavior = lambda *args: []
        self.compiler_timeout = False
        self.assertTrue(handle.verify(SOURCE)[0])
        self.assertEqual(len(self.workers), 2)
        self.assertEqual(self.service.snapshot()["fallbacks"], 1)

    def test_lsp_timeout_discards_worker_without_a_second_full_time_budget(self):
        handle = self.handle()

        def timeout(*args):
            raise LeanLspTimeout("request deadline expired")

        self.worker_behavior = timeout
        self.assertEqual(handle.verify(SOURCE), (False, LEAN_TIMEOUT, ""))
        self.assertEqual(self.compilers, [])
        self.assertTrue(self.workers[0].closed.is_set())
        self.assertEqual(self.service.cache.snapshot()["entries"], 0)
        self.worker_behavior = lambda *args: []
        self.assertTrue(handle.verify(SOURCE)[0])
        self.assertEqual(len(self.workers), 2)

    def test_unavailable_input_watches_use_uncached_cold_checks(self):
        self.monitor.reusable = False
        handle = self.handle()
        self.assertTrue(handle.verify(SOURCE)[0])
        self.assertTrue(handle.verify(SOURCE)[0])
        self.assertEqual(len(self.compilers), 2)
        self.assertEqual(self.workers, [])
        self.assertEqual(self.service.cache.snapshot()["requests"], 0)
        self.assertFalse(self.service.snapshot()["reuseAvailable"])

    def test_cancel_one_session_leaves_other_active_worker_running(self):
        first, second = self.handle("first"), self.handle("second")
        first_started, second_started, release_second = (threading.Event() for _ in range(3))
        active_workers = {}

        def run(worker, source, deadline):
            if source.endswith("-- first"):
                active_workers["first"] = worker
                first_started.set()
                self.assertTrue(worker.closed.wait(3))
                raise LeanLspError("cancelled worker")
            active_workers["second"] = worker
            second_started.set()
            self.assertTrue(release_second.wait(3))
            return []

        self.worker_behavior = run
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(first.verify, SOURCE + "\n-- first", 5)
            b = pool.submit(second.verify, SOURCE + "\n-- second", 5)
            try:
                self.assertTrue(first_started.wait(3))
                self.assertTrue(second_started.wait(3))
                first.shutdown()
                self.assertEqual(a.result(3), (False, LEAN_STOPPED, ""))
                self.assertFalse(b.done())
                self.assertFalse(active_workers["second"].closed.is_set())
            finally:
                release_second.set()
            self.assertTrue(b.result(3)[0])
        self.assertEqual(self.compilers, [])
        self.assertEqual(self.slots.snapshot()["active"], 0)

    def test_fresh_audit_retires_idle_worker_to_respect_memory_capacity(self):
        first, second = self.handle("first"), self.handle("second")
        both_started = threading.Barrier(3)
        release = threading.Event()

        def run(worker, source, deadline):
            both_started.wait(3)
            self.assertTrue(release.wait(3))
            return []

        self.worker_behavior = run
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(handle.verify, SOURCE + f"\n-- {index}", 5)
                       for index, handle in enumerate([first, second])]
            try:
                both_started.wait(3)
            finally:
                release.set()
            self.assertTrue(all(f.result(3)[0] for f in futures))
        self.assertEqual(self.service.snapshot()["workers"], 2)
        self.assertEqual(self.service.snapshot()["busyWorkers"], 0)

        def inspect_cold_admission():
            snapshot = self.service.snapshot()
            self.assertEqual(snapshot["activeCold"], 1)
            self.assertLessEqual(snapshot["workers"] + snapshot["activeCold"], self.slots.limit)
            self.assertEqual(self.slots.snapshot()["active"], 1)

        self.compiler_start = inspect_cold_admission
        self.assertTrue(first.audit(SOURCE, HEADER, 5)[0])
        self.assertEqual(sum(worker.closed.is_set() for worker in self.workers), 1)
        self.assertEqual(self.service.snapshot()["activeCold"], 0)
        self.assertEqual(self.slots.snapshot()["active"], 0)

    def test_cache_hit_needs_no_lean_slot_but_uncached_check_obeys_deadline(self):
        handle = self.handle()
        self.assertTrue(handle.verify(SOURCE)[0])
        with self.slots.slot(), self.slots.slot():
            self.assertTrue(handle.verify(SOURCE, timeout=0.1)[0])
            self.assertEqual(handle.verify(SOURCE + "\n", timeout=0.01),
                             (False, LEAN_TIMEOUT, ""))
        self.assertEqual(self.workers[0].checks, 1)
        self.assertEqual(self.slots.snapshot()["active"], 0)


if __name__ == "__main__":
    unittest.main()

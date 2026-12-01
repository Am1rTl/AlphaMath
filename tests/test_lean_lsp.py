from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from lean_lsp import LeanLspError, LeanLspTimeout, LeanLspWorker, compiler_diagnostics, text_change


# A fixed protocol peer exercises actual pipes, framing, backpressure, cancellation
# and version barriers without running generated code or needing Lean installed.
PEER = r'''
import json, os, subprocess, sys, time
mode = sys.argv[1]
def receive():
    size = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line: sys.exit()
        if line == b'\r\n': break
        if line.lower().startswith(b'content-length:'):
            size = int(line.split(b':', 1)[1])
    return json.loads(sys.stdin.buffer.read(size))
def send(message):
    raw = json.dumps(dict(jsonrpc='2.0', **message)).encode()
    frame = f'Content-Length: {len(raw)}\r\n\r\n'.encode() + raw
    # Split the frame inside a header, inside its delimiter and inside the body.
    for part in (frame[:5], frame[5:19], frame[19:25], frame[25:]):
        sys.stdout.buffer.write(part)
        sys.stdout.buffer.flush()
def offset(text, position):
    lines = text.splitlines(keepends=True)
    before = ''.join(lines[:position['line']])
    line = lines[position['line']] if position['line'] < len(lines) else ''
    units = 0
    for n, char in enumerate(line):
        if units == position['character']: return len(before) + n
        units += len(char.encode('utf-16-le')) // 2
    assert units == position['character']
    return len(before) + len(line)
text = ''
while True:
    msg = receive()
    method = msg.get('method')
    if method == 'initialize':
        send({'id': 'register', 'method': 'client/registerCapability', 'params': {}})
        reply = receive()
        assert reply == {'jsonrpc': '2.0', 'id': 'register', 'result': None}, reply
        send({'id': msg['id'], 'result': {'capabilities': {}}})
        if mode == 'blocked': time.sleep(30)
        if mode == 'detached':
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                     start_new_session=True)
    elif method == 'textDocument/didOpen':
        text = msg['params']['textDocument']['text']
    elif method == 'textDocument/didChange':
        for change in msg['params']['contentChanges']:
            start = offset(text, change['range']['start'])
            end = offset(text, change['range']['end'])
            text = text[:start] + change['text'] + text[end:]
    elif method == 'textDocument/waitForDiagnostics':
        version = msg['params']['version']
        uri = msg['params']['uri']
        if mode == 'missing':
            send({'id': msg['id'], 'result': {}})
            continue
        if mode == 'oversized':
            sys.stdout.buffer.write(b'Content-Length: 999999999\r\n\r\n')
            sys.stdout.buffer.flush()
            continue
        if mode == 'invalid-json':
            sys.stdout.buffer.write(b'Content-Length: 1\r\n\r\n{')
            sys.stdout.buffer.flush()
            continue
        if mode == 'flood':
            sys.stderr.buffer.write(b'x' * 4096)
            sys.stderr.buffer.flush()
        if mode == 'crash': os._exit(4)
        if mode == 'stderr-exit':
            sys.stderr.write('fixture startup failure: missing worker path\n')
            sys.stderr.flush()
            os._exit(4)
        if mode == 'fatal':
            send({'method': '$/lean/fileProgress', 'params': {
                'textDocument': {'uri': uri, 'version': version},
                'processing': [{'kind': 2, 'range': {
                    'start': {'line': 0, 'character': 0}, 'end': {'line': 0, 'character': 0}}}]}})
        params = {'uri': uri, 'version': version, 'diagnostics': []}
        if mode == 'stale': params['version'] -= 1
        if mode == 'future': params['version'] += 1
        send({'method': 'textDocument/publishDiagnostics', 'params': params})
        if mode in ('final-error', 'echo', 'incremental', 'detached'):
            params = dict(params, diagnostics=[{
                'range': {'start': {'line': 0, 'character': 0},
                          'end': {'line': 0, 'character': 1}},
                'message': str(child.pid) if mode == 'detached' else
                           text if mode == 'echo' else 'real final error', 'severity': 1}])
            send({'method': 'textDocument/publishDiagnostics', 'params': params})
            if mode == 'incremental':
                send({'method': 'textDocument/publishDiagnostics', 'params':
                      dict(params, diagnostics=[], isIncremental=True)})
        send({'id': msg['id'], 'result': {}})
'''


class TestLeanLspTransport(unittest.TestCase):
    def worker(self, mode, **kwargs):
        worker = LeanLspWorker([sys.executable, '-u', '-c', PEER, mode], **kwargs)
        self.addCleanup(worker.close)
        return worker

    def test_utf16_changes_preserve_prefix_suffix_and_report_final_version(self):
        worker = self.worker('echo')
        sources = ['-- 🧠 α\nexample : True := by\n  skip\n',
                   '-- 🧠 α\nexample : True := by\n  trivial\n',
                   '-- 🧠 β\nexample : True := by\n  trivial\n',
                   '-- 🧠 β\nexample : True := by\n  trivial\n']
        pid = None
        for source in sources:
            with self.subTest(source=source):
                diagnostics = worker.check(source, time.monotonic() + 5)
                self.assertEqual(diagnostics[0]['data'], source)
                pid = worker.pid if pid is None else pid
                self.assertEqual(worker.pid, pid)
        self.assertEqual(worker.checks, 4)
        self.assertEqual(worker.version, 4)
        edit = text_change('🧠 α = old', '🧠 α = new')
        self.assertEqual(edit['range']['start'], {'line': 0, 'character': 7})
        self.assertEqual(edit['text'], 'new')

    def test_waits_for_final_diagnostics_after_an_early_empty_publication(self):
        for mode in ('final-error', 'incremental'):
            with self.subTest(mode=mode):
                diagnostics = self.worker(mode).check('fixture', time.monotonic() + 5)
                self.assertEqual(diagnostics[0]['data'], 'real final error')
                self.assertEqual(diagnostics[0]['severity'], 'error')

    def test_missing_stale_future_fatal_and_crashed_workers_fail_closed(self):
        for mode in ('missing', 'stale', 'future', 'fatal', 'crash', 'oversized', 'invalid-json'):
            with self.subTest(mode=mode):
                worker = self.worker(mode)
                with self.assertRaises(LeanLspError):
                    worker.check('fixture', time.monotonic() + 5)
                self.assertTrue(worker.closed)
                self.assertIsNotNone(worker.process.poll())
                with self.assertRaises(LeanLspError):
                    worker.check('fixture', time.monotonic() + 5)

    def test_diagnostic_output_budget_includes_stderr(self):
        worker = self.worker('flood', max_output_bytes=1024)
        with self.assertRaisesRegex(LeanLspError, 'output limit'):
            worker.check('fixture', time.monotonic() + 5)
        self.assertTrue(worker.closed)

    def test_exit_preserves_stderr_even_when_stdout_eof_is_ready_first(self):
        worker = self.worker('stderr-exit')
        with self.assertRaisesRegex(LeanLspError, 'fixture startup failure: missing worker path'):
            worker.check('fixture', time.monotonic() + 5)

    def test_reaped_watchdog_never_signals_a_reusable_numeric_pid(self):
        worker = LeanLspWorker(['unused-fixture-command'])
        process = Mock(pid=999999, returncode=None)
        worker.process = process

        def finish_diagnostics(*args):
            worker._diagnostics = []
            return {}

        def reap():
            process.returncode = 1
            return 1

        process.poll.side_effect = reap
        with patch.object(worker, '_request', side_effect=finish_diagnostics), \
                patch('lean_lsp._kill_descendants') as descendants, \
                patch('lean_lsp.os.killpg') as killpg:
            with self.assertRaisesRegex(LeanLspError, 'exited before completing'):
                worker.check('fixture', time.monotonic() + 5)
            worker.close()
        process.poll.assert_called_once()
        descendants.assert_not_called()
        killpg.assert_not_called()
        process.kill.assert_not_called()
        self.assertTrue(worker.closed)

    @unittest.skipUnless(hasattr(os, 'pidfd_open') and
                         Path(f'/proc/self/task/{os.getpid()}/children').exists(),
                         'Linux pidfds and descendant procfs required')
    def test_close_terminates_a_verified_child_in_a_separate_session(self):
        worker = self.worker('detached')
        diagnostics = worker.check('fixture', time.monotonic() + 5)
        child = int(diagnostics[0]['data'])
        self.assertNotEqual(os.getsid(child), os.getsid(worker.pid))
        worker.close()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                state = Path(f'/proc/{child}/stat').read_text().rsplit(')', 1)[1].split()[0]
            except FileNotFoundError:
                break
            if state == 'Z':
                break  # Dead; its new parent is responsible for reaping it.
            time.sleep(0.005)
        else:
            self.fail('The detached descendant survived worker shutdown')

    def test_timeout_covers_a_child_that_stops_reading_large_requests(self):
        worker = self.worker('blocked')
        start = time.monotonic()
        with self.assertRaises(LeanLspTimeout):
            worker.check('x' * 200000, start + 0.3)
        self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(worker.closed)
        self.assertIsNotNone(worker.process.poll())

    def test_close_interrupts_an_inflight_check(self):
        worker = self.worker('blocked')
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(worker.check, 'fixture', time.monotonic() + 20)
            deadline = time.monotonic() + 5
            while worker.pid is None and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertIsNotNone(worker.pid)
            worker.close()
            with self.assertRaises(LeanLspError):
                future.result(timeout=2)
        self.assertIsNotNone(worker.process.poll())

    def test_unsolved_goals_require_the_lean_tag_and_sorry_remains_visible(self):
        base = {'message': 'unsolved goals\n⊢ True', 'severity': 1,
                'range': {'start': {'line': 3, 'character': 5},
                          'end': {'line': 3, 'character': 7}}}
        plain, tagged, sorry = compiler_diagnostics([
            base, dict(base, leanTags=[1]),
            dict(base, message="declaration uses 'sorry'", severity=2)])
        self.assertNotIn('kind', plain)
        self.assertEqual(tagged['kind'], 'Tactic.unsolvedGoals')
        self.assertEqual(tagged['pos'], {'line': 4, 'column': 5})
        self.assertEqual(sorry['severity'], 'warning')
        self.assertIn("uses 'sorry'", sorry['data'])


@unittest.skipUnless(shutil.which('lean'), 'Lean toolchain required')
class TestLeanLspCompilerFixtures(unittest.TestCase):
    """Only fixed trusted core-Lean sources run outside the production sandbox."""

    def test_consecutive_valid_invalid_and_incomplete_versions_reuse_one_process(self):
        worker = LeanLspWorker([shutil.which('lean'), '-j2', '-M512',
                                '-Dserver.reportDelayMs=0', '--server'], cwd='/tmp')
        self.addCleanup(worker.close)
        header = 'example (n : Nat) : n + 0 = n := by\n  '
        cases = [('skip', 'Tactic.unsolvedGoals'), ('rfl', None),
                 ('exact false', 'error'), ('sorry', 'warning'),
                 ('skip', 'Tactic.unsolvedGoals'), ('rfl', None)]
        pid = None
        for tactic, expected in cases:
            with self.subTest(tactic=tactic):
                diagnostics = worker.check(header + tactic + '\n', time.monotonic() + 20)
                pid = worker.pid if pid is None else pid
                self.assertEqual(worker.pid, pid)
                if expected is None:
                    self.assertEqual(diagnostics, [])
                elif expected == 'Tactic.unsolvedGoals':
                    self.assertEqual(diagnostics[0]['kind'], expected)
                else:
                    self.assertEqual(diagnostics[0]['severity'], expected)
                    if tactic == 'sorry':
                        self.assertIn("uses 'sorry'", diagnostics[0]['data'])
        self.assertEqual(worker.checks, len(cases))

    def test_unchanged_tactic_prefix_is_not_reexecuted(self):
        worker = LeanLspWorker([shutil.which('lean'), '-j2', '-M512',
                                '-Dserver.reportDelayMs=0', '--server'], cwd='/tmp')
        self.addCleanup(worker.close)
        with tempfile.TemporaryDirectory(prefix='lean-prefix-') as directory:
            marker = Path(directory) / 'executions.txt'
            marker.write_text('')
            # This fixed benign fixture counts executions outside Lean's message
            # log, so replayed or omitted diagnostics cannot fake prefix reuse.
            header = ('import Lean\nexample (n : Nat) : n + 0 = n := by\n'
                      '  run_tac do\n'
                      f'    let previous ← IO.FS.readFile "{marker}"\n'
                      f'    IO.FS.writeFile "{marker}" (previous ++ "x")\n  ')
            for tactic in ('skip', 'rfl', 'exact false', 'rfl'):
                worker.check(header + tactic + '\n', time.monotonic() + 20)
                self.assertEqual(marker.read_text(), 'x')


if __name__ == '__main__':
    unittest.main()

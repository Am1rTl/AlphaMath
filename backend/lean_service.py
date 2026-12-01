"""Bounded, isolated Lean workers shared across search rounds and sessions."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from lean_cache import CheckOutcome, LeanResultCache, LEAN_TIMEOUT, LEAN_STOPPED
from lean_environment import EnvironmentMonitor
from lean_limits import MAX_LEAN_CHECK_SECONDS, lean_slots
from lean_lsp import LeanLspWorker, LeanLspError, LeanLspTimeout


class LeanEnvironmentChanged(RuntimeError):
    """Inputs changed during a check; its diagnostics cannot be committed."""


def parse_diagnostics(text, messages, returncode):
    """Use identical acceptance rules for batch compiler and LSP diagnostics."""
    goals, axioms = [], ""
    lines = text.splitlines()
    transient = ("out of memory", "memory limit", "excessive memory", "maximum recursion depth",
                 "maximum number of heartbeats", "maxheartbeats", "maxrecdepth",
                 "interrupted", "timed out", "timeout")
    for item in messages:
        if not isinstance(item, dict):
            return CheckOutcome((False, "Unexpected compiler output", ""))
        message = str(item.get("data", ""))
        if item.get("kind") == "Tactic.unsolvedGoals":
            goals.append(message)
        elif item.get("severity") == "error" or "uses 'sorry'" in message:
            reproducible = not any(part in message.lower() for part in transient)
            position = item.get("pos") or {}
            line_no = position.get("line")
            if isinstance(line_no, int) and 1 <= line_no <= len(lines):
                column = position.get("column", 0) + 1
                snippet = lines[line_no - 1][:240].replace("\u200b", "⟨U+200B⟩")
                message = f"{message} (line {line_no}, column {column})\n{snippet}"
            return CheckOutcome((False, message, ""), cacheable=reproducible and returncode in (0, 1))
        elif (item.get("severity") == "information"
              and (item.get("pos") or {}).get("line") == len(lines)):
            axioms = message
    if returncode == 1 and goals:
        return CheckOutcome((True, "Open goals", "\n\n".join(goals)), axioms, True)
    if returncode or goals:
        return CheckOutcome((False, f"Lean exited with status {returncode}", ""))
    return CheckOutcome((True, "Proof complete", ""), axioms, True)


def _kill(proc):
    if proc.returncode is not None:
        return  # communicate()/poll() already reaped it; its PID can be reused.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


@dataclass
class _Worker:
    client: LeanLspWorker
    owner: object = None
    last_used: float = 0


class LeanCheckService:
    """Own one pool and result cache, independently of session cancellation.

    Construction is lazy. Idle workers expire, but completed results survive
    search-round boundaries. Both cold checks and active workers use lean_slots.
    """

    def __init__(self, lean_root, *, mode=None, cache=None, idle_seconds=30,
                 worker_checks=128):
        self.project = Path(lean_root).resolve()
        self.mode = mode or os.environ.get("ALPHAMATH_LEAN_MODE", "incremental")
        if self.mode not in {"incremental", "cold"}:
            raise ValueError("ALPHAMATH_LEAN_MODE must be incremental or cold")
        self.cache = cache if cache is not None else LeanResultCache()
        self.idle_seconds = idle_seconds
        self.worker_checks = worker_checks
        self._lock = threading.RLock()
        self._workers = []
        self._cold = {}
        self._cold_reservations = 0
        self._monitor = None
        self._token = None
        self._toolchain = None
        self._closed = threading.Event()
        self._reaper = None
        self._last_fallback_error = ""
        self._stats = dict(incrementalChecks=0, coldChecks=0, workerStarts=0,
                           workerReuses=0, workerRestarts=0, fallbacks=0,
                           environmentChanges=0)

    def _commands(self, deadline):
        bwrap, prlimit = shutil.which("bwrap"), shutil.which("prlimit")
        if not bwrap or not prlimit:
            raise RuntimeError("Lean requires Linux bubblewrap and prlimit")
        toolchain = Path(subprocess.check_output(
            ["lean", "--print-prefix"], cwd=self.project, text=True,
            timeout=max(.001, min(10, deadline - time.monotonic()))
        ).strip()).resolve()
        args = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
                "--new-session", "--cap-drop", "ALL", "--clearenv", "--dev", "/dev",
                "--proc", "/proc", "--size", "67108864", "--tmpfs", "/tmp",
                "--chdir", "/tmp", "--setenv", "HOME", "/tmp",
                "--setenv", "LEAN_SYSROOT", "/lean",
                "--setenv", "LEAN_WORKER_PATH", "/lean/bin/lean",
                "--ro-bind", str(toolchain), "/lean"]
        # Lean 4.26 initializes its logging clock even with logging disabled,
        # and reads /etc/localtime directly (TZ=UTC does not bypass that read).
        # Expose just one public timezone file, preferably UTC, never host /etc.
        for timezone in (Path("/usr/share/zoneinfo/Etc/UTC"), Path("/etc/localtime")):
            if timezone.is_file():
                args.extend(["--ro-bind", str(timezone.resolve()), "/etc/localtime"])
                break
        for directory in ("/usr/lib", "/usr/lib64", "/lib", "/lib64"):
            if Path(directory).exists():
                args.extend(["--ro-bind", directory, directory])
        libraries = []
        builds = [self.project / ".lake/build/lib/lean",
                  *sorted(self.project.glob(".lake/packages/*/.lake/build/lib/lean"))]
        for build in builds:
            if build.is_dir():
                mount = f"/packages/{len(libraries)}"
                args.extend(["--ro-bind", str(build), mount])
                libraries.append(mount)
        args.extend(["--setenv", "LEAN_PATH", ":".join(libraries + ["/lean/lib/lean"])])
        # CPU remains a lifetime bound. A worker killed after cumulative CPU use
        # is discarded; a fresh sandbox may retry within the original deadline.
        command = [*args, "--ro-bind", prlimit, "/limit", "/limit", "--as=17179869184",
                   f"--cpu={2 * MAX_LEAN_CHECK_SECONDS}", "--fsize=4194304", "--nofile=32768", "--nproc=256", "--",
                   "/lean/bin/lean", "-j2", "-M2048"]
        self.command = [*command, "--stdin", "--json"]
        self.server_command = [*command, "-Dserver.reportDelayMs=0", "--server"]
        return toolchain

    def prepare(self, deadline):
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("Lean service stopped")
            if self._monitor is None:
                self._toolchain = self._commands(deadline)
                self._monitor = EnvironmentMonitor(self.project, self._toolchain)
            token = self._monitor.token()
            if token != self._token or not self._monitor.reusable:
                if self._token is not None:
                    self._stats["environmentChanges"] += 1
                self.cache.invalidate()
                for worker in self._workers:
                    worker.client.close()
                self._workers.clear()
                # Arm watches BEFORE constructing mounts. Never bless a newer
                # input token for a command assembled from an earlier tree.
                for _ in range(3):
                    before = self._monitor.token()
                    toolchain = self._commands(deadline)
                    if toolchain != self._toolchain:
                        self._monitor.close()
                        self._toolchain = toolchain
                        self._monitor = EnvironmentMonitor(self.project, toolchain)
                        continue
                    after = self._monitor.token()
                    if before == after or not self._monitor.reusable:
                        self._token = after if self._monitor.reusable else None
                        break
                else:
                    raise LeanEnvironmentChanged("Lean inputs kept changing while preparing verification")
            return self._token

    @property
    def reuse_enabled(self):
        return (self.mode == "incremental" and self._monitor is not None
                and self._monitor.reusable)

    def assert_current(self, token):
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("Lean service stopped")
            # None is used only for an uncached cold check when watching is
            # unavailable. Losing watch coverage invalidates earlier warm work.
            if token is None:
                return
            if (token != self._token or not self._monitor.reusable
                    or self._monitor.token() != token):
                raise LeanEnvironmentChanged("Lean inputs changed during verification; retry with the updated environment")

    @contextmanager
    def _slot(self, owner, deadline):
        while True:
            if owner.closed or self._closed.is_set():
                raise InterruptedError(LEAN_STOPPED)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(LEAN_TIMEOUT)
            slot = lean_slots.slot(timeout=min(.1, remaining))
            try:
                slot.__enter__()
                break
            except TimeoutError:
                continue
        try:
            yield
        finally:
            slot.__exit__(None, None, None)

    def _trim_idle(self):
        now = time.monotonic()
        capacity = max(0, lean_slots.limit - self._cold_reservations)
        for worker in sorted(self._workers, key=lambda item: item.last_used):
            if worker.owner is None and (len(self._workers) > capacity
                    or now - worker.last_used >= self.idle_seconds
                    or worker.client.checks >= self.worker_checks):
                self._workers.remove(worker)
                worker.client.close()

    def _reap(self):
        while not self._closed.wait(min(5, max(.01, self.idle_seconds))):
            with self._lock:
                self._trim_idle()

    def _borrow(self, owner, source):
        with self._lock:
            if owner.closed or self._closed.is_set():
                raise InterruptedError(LEAN_STOPPED)
            self._trim_idle()
            idle = [worker for worker in self._workers if worker.owner is None]
            if idle:
                worker = max(idle, key=lambda item: len(os.path.commonprefix([item.client.source, source])))
                self._stats["workerReuses"] += 1
            else:
                worker = _Worker(LeanLspWorker(self.server_command, cwd="/", env={}))
                self._workers.append(worker)
                self._stats["workerStarts"] += 1
            worker.owner = owner
            if self._reaper is None:
                self._reaper = threading.Thread(target=self._reap, name="lean-idle", daemon=True)
                self._reaper.start()
            return worker

    def _release(self, worker, broken=False):
        with self._lock:
            if worker not in self._workers:
                return
            worker.owner = None
            worker.last_used = time.monotonic()
            if broken:
                self._workers.remove(worker)
                worker.client.close()
                self._stats["workerRestarts"] += 1
            else:
                self._trim_idle()

    def _run_cold(self, owner, source, deadline):
        with self._lock:
            self._cold_reservations += 1
            self._trim_idle()
            self._stats["coldChecks"] += 1
        try:
            with tempfile.TemporaryFile() as output:
                with self._lock:
                    if owner.closed or self._closed.is_set():
                        return CheckOutcome((False, LEAN_STOPPED, ""))
                    if time.monotonic() >= deadline:
                        return CheckOutcome((False, LEAN_TIMEOUT, ""))
                    proc = subprocess.Popen(self.command, cwd="/", env={}, start_new_session=True,
                                            stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT)
                    self._cold[proc] = owner
                try:
                    proc.communicate(source.encode(), timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    _kill(proc)
                    proc.communicate()
                    return CheckOutcome((False, LEAN_TIMEOUT, ""))
                finally:
                    with self._lock:
                        self._cold.pop(proc, None)
                output.seek(0)
                raw = output.read(4 * 1024 * 1024 + 1).decode(errors="replace")
            try:
                diagnostics = [json.loads(line) for line in raw.splitlines()]
            except ValueError:
                return CheckOutcome((False, raw[:500], ""))
            return parse_diagnostics(source, diagnostics, proc.returncode)
        finally:
            with self._lock:
                self._cold_reservations -= 1

    def execute(self, owner, source, deadline, token, *, fresh=False):
        try:
            with self._slot(owner, deadline):
                self.assert_current(token)
                if fresh or not self.reuse_enabled:
                    outcome = self._run_cold(owner, source, deadline)
                else:
                    worker = self._borrow(owner, source)
                    try:
                        with self._lock:
                            self._stats["incrementalChecks"] += 1
                        messages = worker.client.check(source, deadline)
                        status = int(any(item.get("severity") == "error" for item in messages))
                        outcome = parse_diagnostics(source, messages, status)
                    except LeanLspTimeout:
                        self._release(worker, broken=True)
                        outcome = CheckOutcome((False, LEAN_TIMEOUT, ""))
                    except (LeanLspError, OSError) as exc:
                        self._release(worker, broken=True)
                        with self._lock:
                            self._stats["fallbacks"] += 1
                            self._last_fallback_error = str(exc)[:500]
                        outcome = self._run_cold(owner, source, deadline)
                    finally:
                        self._release(worker)
                if owner.closed:
                    return CheckOutcome((False, LEAN_STOPPED, ""))
                self.assert_current(token)
                return outcome
        except TimeoutError:
            return CheckOutcome((False, LEAN_TIMEOUT, ""))
        except InterruptedError:
            return CheckOutcome((False, LEAN_STOPPED, ""))

    def cancel(self, owner):
        with self._lock:
            for worker in self._workers[:]:
                if worker.owner is owner:
                    self._workers.remove(worker)
                    worker.client.close()
            for proc, borrower in self._cold.items():
                if borrower is owner:
                    _kill(proc)

    def snapshot(self):
        with self._lock:
            return dict(self._stats, mode=self.mode, workers=len(self._workers),
                        reuseAvailable=self.reuse_enabled,
                        lastFallbackError=self._last_fallback_error,
                        busyWorkers=sum(worker.owner is not None for worker in self._workers),
                        activeCold=self._cold_reservations, cache=self.cache.snapshot())

    def close(self):
        self._closed.set()
        with self._lock:
            for worker in self._workers:
                worker.client.close()
            self._workers.clear()
            for proc in self._cold:
                _kill(proc)
            if self._monitor is not None:
                self._monitor.close()
            self.cache.invalidate()

"""Bounded LSP transport for one isolated, persistent Lean file worker.

The caller supplies the complete sandbox command and serializes access to the
worker.  This module never constructs an unsandboxed fallback.  A successful
check requires diagnostics for the exact document version followed by Lean's
``textDocument/waitForDiagnostics`` barrier; absence of messages is not success.
"""
from collections import deque
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import threading
import time


class LeanLspError(RuntimeError):
    """The worker did not produce a trustworthy completed compiler response."""


class LeanLspTimeout(TimeoutError):
    """The absolute request deadline expired, including startup and pipe I/O."""


def _process_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1]), int(fields[19])  # parent PID and start-time ticks
    except (OSError, ValueError, IndexError):
        return None


def _kill_descendants(pid, identity):
    """Signal only verified descendants, using pidfds to prevent PID-reuse races.

    Lean's watchdog starts its file worker in a separate session. Production's
    Bubblewrap PID namespace also kills that tree; pidfds cover trusted direct
    compiler fixtures without relying on process-group membership.
    """
    if identity is None or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return
    pending, seen, handles = [(pid, identity)], set(), []
    try:
        while pending and len(seen) < 512:
            parent, expected = pending.pop()
            if parent in seen or _process_identity(parent) != expected:
                continue
            seen.add(parent)
            try:
                children = set()
                for task in Path(f"/proc/{parent}/task").iterdir():
                    try:
                        children.update(int(value) for value in (task / "children").read_text().split())
                    except (OSError, ValueError):
                        continue  # A sibling thread may have exited during enumeration.
            except (OSError, ValueError):
                continue
            for child in children:
                before = _process_identity(child)
                if before is None or before[0] != parent:
                    continue
                try:
                    fd = os.pidfd_open(child)
                except OSError:
                    continue
                if _process_identity(child) != before:
                    os.close(fd)
                    continue
                handles.append(fd)
                pending.append((child, before))
        for fd in reversed(handles):
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except OSError:
                pass
    finally:
        for fd in handles:
            os.close(fd)


def _position(text, offset):
    """Convert a Python character offset into an LSP UTF-16 position."""
    line = text.count("\n", 0, offset)
    start = text.rfind("\n", 0, offset) + 1
    return {"line": line, "character": len(text[start:offset].encode("utf-16-le")) // 2}


def text_change(previous, current):
    """One minimal contiguous edit, preserving the unchanged prefix and suffix."""
    shared = min(len(previous), len(current))
    start = 0
    while start < shared and previous[start] == current[start]:
        start += 1
    end_old, end_new = len(previous), len(current)
    while end_old > start and end_new > start and previous[end_old - 1] == current[end_new - 1]:
        end_old -= 1
        end_new -= 1
    return {"range": {"start": _position(previous, start), "end": _position(previous, end_old)},
            "text": current[start:end_new]}


def compiler_diagnostics(diagnostics):
    """Translate the pinned Lean LSP diagnostics into the CLI diagnostic shape."""
    severities = {1: "error", 2: "warning", 3: "information", 4: "hint"}
    result = []
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, dict) or not isinstance(diagnostic.get("message"), str):
            raise LeanLspError("Malformed Lean diagnostic")
        severity = diagnostic.get("severity")
        if type(severity) is not int or severity not in severities:
            raise LeanLspError("Missing Lean diagnostic severity")
        location = diagnostic.get("range")
        position = location.get("start") if isinstance(location, dict) else None
        if not isinstance(position, dict) or any(
                type(position.get(key)) is not int or position[key] < 0
                for key in ("line", "character")):
            raise LeanLspError("Missing Lean diagnostic position")
        tags = diagnostic.get("leanTags", [])
        if not isinstance(tags, list) or any(type(tag) is not int for tag in tags):
            raise LeanLspError("Malformed Lean diagnostic tags")
        item = {"severity": severities[severity], "data": diagnostic["message"],
                "pos": {"line": position["line"] + 1, "column": position["character"]}}
        # Lean.Data.Lsp.Diagnostics.LeanDiagnosticTag.unsolvedGoals = 1.
        # Never infer open goals from message text: ordinary errors can contain it.
        if 1 in tags and severity == 1:
            item["kind"] = "Tactic.unsolvedGoals"
        result.append(item)
    return result


class LeanLspWorker:
    """A single evolving document in a lazily started Lean language server.

    ``check`` returns CLI-shaped diagnostic dictionaries, not a proof verdict.
    The caller applies its existing error/sorry policy and audits final proofs
    independently.  All transport or lifecycle failures invalidate this worker.
    """

    def __init__(self, command, *, cwd="/", env=None,
                 uri="file:///tmp/AlphaMath.lean", max_message_bytes=4 * 1024 * 1024,
                 max_output_bytes=8 * 1024 * 1024):
        self.command = list(command)
        self.cwd = cwd
        self.env = {} if env is None else dict(env)
        self.uri = uri
        self.max_message_bytes = max_message_bytes
        self.max_output_bytes = max_output_bytes
        self.source = ""
        self.version = 0
        self.checks = 0
        self.bytes_sent = 0
        self.bytes_received = 0
        self.last_used = time.monotonic()
        self.process = None
        self._closed = threading.Event()
        self._call_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._selector = None
        self._outgoing = bytearray()
        self._incoming = bytearray()
        self._messages = deque()
        self._stderr = bytearray()
        self._request_id = 0
        self._request_bytes = 0
        self._diagnostics = None
        self._process_identity = None
        self._aborted = False

    @property
    def pid(self):
        return self.process.pid if self.process is not None else None

    @property
    def closed(self):
        return self._closed.is_set()

    def check(self, source, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._call_lock.acquire(timeout=remaining):
            raise LeanLspTimeout("Lean check timed out")
        try:
            self._ensure_time(deadline)
            if len(source.encode("utf-8")) > self.max_message_bytes // 2:
                raise LeanLspError("Lean source exceeds the worker input limit")
            self._request_bytes = 0
            if self.process is None:
                self._start(deadline)
            self.version += 1
            self._diagnostics = None
            if self.version == 1:
                self._notify("textDocument/didOpen", {"textDocument": {
                    "uri": self.uri, "languageId": "lean4", "version": self.version, "text": source}})
            else:
                self._notify("textDocument/didChange", {
                    "textDocument": {"uri": self.uri, "version": self.version},
                    "contentChanges": [text_change(self.source, source)]})
            self.source = source
            self._request("textDocument/waitForDiagnostics",
                          {"uri": self.uri, "version": self.version}, deadline)
            if self._diagnostics is None:
                raise LeanLspError("Lean completed without diagnostics for the requested version")
            self._ensure_time(deadline)
            if self.process.poll() is not None:
                raise LeanLspError("Lean worker exited before completing the check")
            diagnostics = compiler_diagnostics(self._diagnostics)
            self.checks += 1
            self.last_used = time.monotonic()
            return diagnostics
        except LeanLspTimeout:
            self._abort()
            raise
        except (LeanLspError, OSError, ValueError, UnicodeError) as exc:
            self._abort()
            if isinstance(exc, LeanLspError):
                raise
            raise LeanLspError(f"Lean worker I/O failed: {exc}") from exc
        finally:
            try:
                if self.closed:
                    self._dispose()
            finally:
                self._call_lock.release()

    def _ensure_time(self, deadline):
        if self.closed:
            raise LeanLspError("Lean worker stopped")
        if time.monotonic() >= deadline:
            raise LeanLspTimeout("Lean check timed out")

    def _start(self, deadline):
        with self._lifecycle_lock:
            self._ensure_time(deadline)
            self.process = subprocess.Popen(
                self.command, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                start_new_session=True)
            self._process_identity = _process_identity(self.process.pid)
            self._selector = selectors.DefaultSelector()
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                os.set_blocking(stream.fileno(), False)
            self._selector.register(self.process.stdout, selectors.EVENT_READ, "stdout")
            self._selector.register(self.process.stderr, selectors.EVENT_READ, "stderr")
        self._request("initialize", {"processId": None, "rootUri": "file:///tmp",
                                      "capabilities": {},
                                      "clientInfo": {"name": "AlphaMath"}}, deadline)
        self._notify("initialized", {})

    def _enqueue(self, message):
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > self.max_message_bytes:
            raise LeanLspError("Lean protocol message exceeds the size limit")
        self._outgoing.extend(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        self._outgoing.extend(body)
        if len(self._outgoing) > self.max_output_bytes:
            raise LeanLspError("Lean protocol request queue exceeds the size limit")

    def _notify(self, method, params):
        self._enqueue({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params, deadline):
        self._request_id += 1
        request_id = self._request_id
        self._enqueue({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            message = self._next_message(deadline)
            if "method" in message:
                if "id" in message:
                    self._reply_to_server(message)
                else:
                    self._notification(message)
                continue
            if message.get("id") != request_id:
                raise LeanLspError("Unexpected Lean response identifier")
            if "error" in message:
                raise LeanLspError(f"Lean request failed: {str(message['error'])[:500]}")
            if "result" not in message:
                raise LeanLspError("Missing Lean response result")
            return message["result"]

    def _reply_to_server(self, message):
        method = message["method"]
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method in {"client/registerCapability", "client/unregisterCapability",
                      "workspace/inlayHint/refresh", "workspace/semanticTokens/refresh",
                      "workspace/codeLens/refresh"}:
            response["result"] = None
        elif method == "workspace/configuration":
            params = message.get("params") or {}
            if not isinstance(params, dict) or not isinstance(params.get("items", []), list):
                raise LeanLspError("Malformed Lean configuration request")
            response["result"] = [None] * len(params.get("items", []))
        elif method == "workspace/workspaceFolders":
            response["result"] = []
        elif method == "workspace/applyEdit":
            response["result"] = {"applied": False}
        else:
            response["error"] = {"code": -32601, "message": "Unsupported client request"}
        self._enqueue(response)

    def _notification(self, message):
        method = message["method"]
        params = message.get("params")
        if method not in {"textDocument/publishDiagnostics", "$/lean/fileProgress"}:
            return
        if not isinstance(params, dict):
            raise LeanLspError("Malformed Lean notification")
        document = params.get("textDocument", {})
        if not isinstance(document, dict):
            raise LeanLspError("Malformed Lean document identifier")
        uri = params.get("uri") if method == "textDocument/publishDiagnostics" else document.get("uri")
        if uri != self.uri:
            return
        if method == "$/lean/fileProgress":
            processing = params.get("processing", [])
            if not isinstance(processing, list) or any(
                    isinstance(item, dict) and item.get("kind") == 2 for item in processing):
                raise LeanLspError("Lean reported a fatal worker error")
            return
        version = params.get("version")
        if type(version) is not int or version < self.version:
            return
        if version != self.version:
            raise LeanLspError("Lean reported an unexpected document version")
        diagnostics = params.get("diagnostics")
        if not isinstance(diagnostics, list):
            raise LeanLspError("Malformed Lean diagnostics")
        if params.get("isIncremental") is True:
            self._diagnostics = (self._diagnostics or []) + diagnostics
        else:
            self._diagnostics = diagnostics

    def _next_message(self, deadline):
        while True:
            self._ensure_time(deadline)
            if self._messages:
                return self._messages.popleft()
            self._pump(deadline)

    def _pump(self, deadline):
        self._ensure_time(deadline)
        stdin = self.process.stdin
        try:
            self._selector.get_key(stdin)
            registered = True
        except KeyError:
            registered = False
        if self._outgoing and not registered:
            self._selector.register(stdin, selectors.EVENT_WRITE, "stdin")
        elif not self._outgoing and registered:
            self._selector.unregister(stdin)
        events = self._selector.select(max(0, deadline - time.monotonic()))
        if not events:
            self._ensure_time(deadline)
            return
        for key, _ in events:
            self._ensure_time(deadline)
            if key.data == "stdin":
                try:
                    written = os.write(key.fd, self._outgoing[:65536])
                except BlockingIOError:
                    continue
                del self._outgoing[:written]
                self.bytes_sent += written
                continue
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                self._selector.unregister(key.fileobj)
                if key.data == "stdout":
                    # stdout and stderr can become readable in the same select
                    # result, with stdout EOF listed first. Preserve the actual
                    # startup/crash reason before disposing the descriptors.
                    self._drain_stderr()
                    detail = self._stderr.decode("utf-8", errors="replace")[-500:]
                    raise LeanLspError("Lean worker closed its output" + (f": {detail}" if detail else ""))
                continue
            self.bytes_received += len(chunk)
            self._request_bytes += len(chunk)
            if self._request_bytes > self.max_output_bytes:
                raise LeanLspError("Lean worker exceeded the output limit")
            if key.data == "stderr":
                self._stderr.extend(chunk)
                del self._stderr[:-2048]
            else:
                self._incoming.extend(chunk)
                self._parse_messages()

    def _drain_stderr(self):
        while self.process is not None:
            try:
                chunk = os.read(self.process.stderr.fileno(), 65536)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            self.bytes_received += len(chunk)
            self._request_bytes += len(chunk)
            self._stderr.extend(chunk)
            del self._stderr[:-2048]
            if self._request_bytes > self.max_output_bytes:
                raise LeanLspError("Lean worker exceeded the output limit")

    def _parse_messages(self):
        while True:
            separator = self._incoming.find(b"\r\n\r\n")
            if separator < 0:
                if len(self._incoming) > 4096:
                    raise LeanLspError("Malformed Lean protocol header")
                return
            if separator > 4096:
                raise LeanLspError("Lean protocol header exceeds the size limit")
            sizes = []
            for line in self._incoming[:separator].split(b"\r\n"):
                if b":" not in line:
                    raise LeanLspError("Malformed Lean protocol header")
                name, value = line.split(b":", 1)
                if name.strip().lower() == b"content-length":
                    value = value.strip()
                    if not value.isdigit():
                        raise LeanLspError("Invalid Lean protocol content length")
                    sizes.append(int(value))
            if len(sizes) != 1 or not 0 < sizes[0] <= self.max_message_bytes:
                raise LeanLspError("Invalid or oversized Lean protocol frame")
            end = separator + 4 + sizes[0]
            if len(self._incoming) < end:
                return
            message = json.loads(self._incoming[separator + 4:end])
            del self._incoming[:end]
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise LeanLspError("Malformed Lean protocol message")
            if "method" in message and not isinstance(message["method"], str):
                raise LeanLspError("Malformed Lean protocol method")
            self._messages.append(message)
            if len(self._messages) > 10000:
                raise LeanLspError("Lean protocol message queue exceeds the limit")

    def _abort(self):
        self._closed.set()
        with self._lifecycle_lock:
            if self._aborted:
                return
            self._aborted = True
            process = self.process
            # poll() may already have reaped an exited watchdog. Its numeric
            # PID/group can then be reused, so never signal it after reaping.
            if process is not None and process.returncode is None:
                _kill_descendants(process.pid, self._process_identity)
                try:
                    # This group includes the namespace supervisor in production;
                    # Lean's separately-sessioned worker was handled above.
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def _dispose(self):
        with self._lifecycle_lock:
            if self._selector is not None:
                self._selector.close()
                self._selector = None
            if self.process is not None:
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    try:
                        self.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        # A kernel-blocked process can take longer to reap even
                        # after SIGKILL; never hold up the request indefinitely.
                        pass
                for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                    stream.close()

    def close(self):
        """Interrupt a check from another thread, or dispose an idle worker."""
        self._abort()
        if self._call_lock.acquire(blocking=False):
            try:
                self._dispose()
            finally:
                self._call_lock.release()

    abort = close

import json
import queue
import threading
import subprocess
import uuid
from pathlib import Path
from subprocess import Popen, PIPE, DEVNULL
from typing import Any, Dict, List, Tuple

LSP_HEADERS_END = b"\r\n\r\n"


class LeanServerProcess:
    """Maintain a long-lived `lake env lean --server` process and expose simple APIs
    for updating document text, reading diagnostics, and querying the goal state."""

    def __init__(self, lean_root: Path):
        self.lean_root = Path(lean_root).resolve()
        self.proc = Popen(
            ["lake", "env", "lean", "--server"],
            cwd=self.lean_root,
            stdin=PIPE,
            stdout=PIPE,
            stderr=DEVNULL,
        )
        self._lock = threading.Lock()
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._pending: Dict[int, queue.Queue] = {}
        self._diagnostics_queue: "queue.Queue[Tuple[int, List[Dict[str, Any]]]]" = queue.Queue()
        self._next_request_id = 0
        self._doc_uri = (self.lean_root / f"Search_{uuid.uuid4().hex}.lean").as_uri()
        self._version = 0
        self._running = True
        self._reader_thread.start()
        self._initialize()

    def _initialize(self) -> None:
        params = {
            "processId": None,
            "rootPath": str(self.lean_root),
            "rootUri": self.lean_root.as_uri(),
            "capabilities": {},
        }
        self._send_request("initialize", params)
        self._send_notification("initialized", {})
        self._send_notification(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": self._doc_uri,
                    "languageId": "lean4",
                    "version": self._version,
                    "text": "",
                }
            },
        )

    def update_text(self, text: str) -> None:
        with self._lock:
            self._version += 1
            params = {
                "textDocument": {"uri": self._doc_uri, "version": self._version},
                "contentChanges": [{"text": text}],
            }
            self._send_notification("textDocument/didChange", params)

    def _clear_diagnostics_queue(self):
        """Drain any stale diagnostics to prevent race conditions."""
        try:
            while True:
                self._diagnostics_queue.get_nowait()
        except queue.Empty:
            pass

    def verify(self, text: str, timeout: float = 5.0) -> Tuple[bool, str, str]:
        self._clear_diagnostics_queue()
        self.update_text(text)
        try:
            self._send_request(
                "textDocument/waitForDiagnostics",
                {"uri": self._doc_uri, "version": self._version},
                timeout=timeout,
            )
        except queue.Empty:
            return False, "Lean diagnostics timed out.", ""

        diagnostics = None
        while True:
            try:
                version, batch = self._diagnostics_queue.get_nowait()
            except queue.Empty:
                break
            if version == self._version:
                diagnostics = batch

        goals = []
        for diagnostic in diagnostics or []:
            message = diagnostic.get("message", "")
            if diagnostic.get("severity") == 1:
                if message.startswith("unsolved goals"):
                    goals.append(message)
                else:
                    return False, message, ""
            if "uses 'sorry'" in message:
                return False, message, ""
        if goals:
            return True, "Step valid, goals remain.", "\n\n".join(goals)

        # LSP can publish incremental diagnostics. Replay the exact source before
        # accepting a closed proof, independently of notification timing.
        try:
            result = subprocess.run(
                ["lake", "env", "lean", "--stdin", "--json"], cwd=self.lean_root,
                input=text, capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return False, "Final Lean check timed out.", ""
        goals = []
        for line in result.stdout.splitlines():
            try:
                diagnostic = json.loads(line)
            except ValueError:
                return False, line, ""
            message = diagnostic.get("data", "")
            if diagnostic.get("kind") == "Tactic.unsolvedGoals":
                goals.append(message)
            elif diagnostic.get("severity") == "error" or "uses 'sorry'" in message:
                return False, message, ""
        if goals and not result.stderr:
            return True, "Step valid, goals remain.", "\n\n".join(goals)
        if result.returncode:
            return False, result.stderr or result.stdout or "Lean exited with an error.", ""
        return True, "Proof complete.", ""

    def shutdown(self) -> None:
        if not self._running:
            return
        try:
            self._send_request("shutdown", {})
            self._send_notification("exit", {})
        except Exception:
            pass
        self._running = False
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self._reader_thread.join(timeout=1)
            self.proc.stdin.close()
            self.proc.stdout.close()

    def _send_request(self, method: str, params: Dict[str, Any], timeout: float = 10) -> Any:
        request_id = self._next_request_id
        self._next_request_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        response_queue: "queue.Queue[Any]" = queue.Queue()
        self._pending[request_id] = response_queue
        self._write_message(payload)
        try:
            response = response_queue.get(timeout=timeout)
            if "error" in response:
                raise RuntimeError(response["error"].get("message", "Lean request failed"))
            return response.get("result")
        finally:
            self._pending.pop(request_id, None)

    def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        payload = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        self._write_message(payload)

    def _write_message(self, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        if not self.proc.stdin:
            return
        self.proc.stdin.write(header)
        self.proc.stdin.write(body)
        self.proc.stdin.flush()

    def _reader_loop(self) -> None:
        buffer = b""
        stdout = self.proc.stdout
        if not stdout:
            return
        while self._running:
            chunk = stdout.read(1)
            if not chunk:
                break
            buffer += chunk
            if LSP_HEADERS_END in buffer:
                header, rest = buffer.split(LSP_HEADERS_END, 1)
                headers = header.decode("ascii").split("\r\n")
                content_length = 0
                for line in headers:
                    if line.lower().startswith("content-length"):
                        content_length = int(line.split(":")[1].strip())
                        break
                if len(rest) < content_length:
                    rest += stdout.read(content_length - len(rest))
                body = rest[:content_length]
                buffer = rest[content_length:]
                message = json.loads(body.decode("utf-8"))
                self._handle_message(message)

    def _handle_message(self, message: Dict[str, Any]) -> None:
        if "id" in message:
            request_id = message["id"]
            response_queue = self._pending.get(request_id)
            if response_queue is not None:
                response_queue.put(message)
        else:
            method = message.get("method")
            if method == "textDocument/publishDiagnostics":
                params = message.get("params") or {}
                msg_uri = params.get("uri")
                if msg_uri == self._doc_uri:
                    diagnostics = params.get("diagnostics") or []
                    self._diagnostics_queue.put((params.get("version"), diagnostics))

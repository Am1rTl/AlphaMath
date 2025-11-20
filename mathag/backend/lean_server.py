import json
import queue
import threading
import time
from pathlib import Path
from subprocess import Popen, PIPE
from typing import Any, Dict, List, Optional, Tuple

LSP_HEADERS_END = b"\r\n\r\n"


class LeanServerProcess:
    """Maintain a long-lived `lake env lean --server` process and expose simple APIs
    for updating document text, reading diagnostics, and querying the goal state."""

    def __init__(self, lean_root: Path):
        self.lean_root = Path(lean_root)
        self.proc = Popen(
            ["bash", "-lc", f"cd {self.lean_root} && lake env lean --server"],
            stdin=PIPE,
            stdout=PIPE,
            stderr=PIPE,
        )
        self._lock = threading.Lock()
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._pending: Dict[int, queue.Queue] = {}
        self._diagnostics_queue: "queue.Queue[List[Dict[str, Any]]]" = queue.Queue()
        self._next_request_id = 0
        self._doc_uri = f"file://{(self.lean_root / 'tmp_proofs' / 'session.lean').resolve()}"
        self._version = 0
        (self.lean_root / "tmp_proofs").mkdir(parents=True, exist_ok=True)
        # Create the file on disk to ensure Lean respects it
        with open(self.lean_root / 'tmp_proofs' / 'session.lean', 'w') as f:
            f.write("")
        self._running = True
        self._reader_thread.start()
        self._initialize()

    def _initialize(self) -> None:
        params = {
            "processId": None,
            "rootPath": str(self.lean_root),
            "rootUri": f"file://{self.lean_root}",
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
        # [FIX 1] Race Condition: Clear queue from old messages
        # (e.g., from didOpen or previous checks) before starting new verification.
        self._clear_diagnostics_queue()

        # 1. Verify original code
        self.update_text(text)
        diagnostics = self._collect_diagnostics(timeout=timeout)
        
        # Check for errors in original code
        # [FIX 2] Logic Error: Filter out "unsolved goals" error
        errors = []
        for d in diagnostics:
            if d.get('severity', 0) == 1:  # 1 is Error
                msg = d.get('message', '').lower()
                # Lean 4 reports an error if there are unsolved goals.
                # For us this is not a fatal error, just a "pending" status.
                if "unsolved goals" not in msg:
                    errors.append(d)

        if errors:
            message = "\n".join(f"{d.get('message')}" for d in errors)
            return False, message, ""

        # 2. Completeness Probe with Marker
        marker = "PROBE_MARKER"
        probe_text = text + f'\n\n#check "{marker}"'
        
        # Clear queue before sending probe to avoid catching "echo" from step 1
        self._clear_diagnostics_queue()
        self.update_text(probe_text)
        
        # Wait for diagnostics that contain the marker
        probe_diagnostics = []
        start_time = time.time()
        found_marker = False
        while time.time() - start_time < timeout:
            try:
                batch = self._diagnostics_queue.get(timeout=0.5)
                
                has_marker = any(marker in d.get('message', '') for d in batch)
                if has_marker:
                    probe_diagnostics = batch
                    found_marker = True
                    # Drain remaining
                    self._clear_diagnostics_queue()
                    break
            except queue.Empty:
                continue
        
        # Revert text to original
        self.update_text(text)
        self._collect_diagnostics(timeout=1.0)  # Drain

        if not found_marker:
            # If marker not found, possibly timed out or Lean failed
            return False, "Server timed out or failed to process probe.", ""

        # Analyze probe results
        # Here "unsolved goals" will be present if the proof is not finished,
        # and this will correctly set is_complete to False.
        probe_errors = [d for d in probe_diagnostics if d.get('severity', 0) == 1]
        
        is_complete = len(probe_errors) == 0
        
        if is_complete:
            return True, "Proof complete.", ""
        else:
            # Here too there's protection from race condition inside _request_goal_state_stable
            goal_state = self._request_goal_state_stable(text)
            return True, "Step valid, goals remain.", goal_state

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

    def _request_goal_state_stable(self, text: str, retries: int = 10, delay: float = 0.5) -> str:
        """Attempts to fetch goal state, retrying if empty to avoid race conditions
        where Lean hasn't finished elaborating the new tactic yet."""
        for i in range(retries):
            gs = self._request_goal_state(text)
            if gs.strip():
                return gs
            # If empty, wait a bit and retry, just in case it's a race condition.
            # Only if it's truly solved will it remain empty consistently.
            if i < retries - 1:
                time.sleep(delay)
        return ""

    def _request_goal_state(self, text: str) -> str:
        lines = text.splitlines()
        line = max(len(lines) - 1, 0)
        character = len(lines[-1]) if lines else 0
        params = {
            "textDocument": {"uri": self._doc_uri},
            "position": {"line": line, "character": character},
        }
        response = self._send_request("$/lean/plainGoal", params)
        goals = response.get("goals") or []
        if not goals:
            return ""
        goal_texts = []
        for goal in goals:
            if isinstance(goal, str):
                goal_texts.append(goal)
                continue
            rendered = goal.get("rendered")
            if rendered:
                goal_texts.append(rendered)
            else:
                goal_texts.append(goal.get("goal", ""))
        return "\n\n".join(filter(None, goal_texts)).strip()

    def _collect_diagnostics(self, timeout: float) -> List[Dict[str, Any]]:
        diagnostics: List[Dict[str, Any]] = []
        try:
            # Wait for the first diagnostic message
            diag = self._diagnostics_queue.get(timeout=timeout)
            diagnostics = diag
            
            # If empty, it might be a "clear" message. Wait a bit for the real one.
            if not diagnostics:
                try:
                    diag = self._diagnostics_queue.get(timeout=0.5)
                    diagnostics = diag
                except queue.Empty:
                    pass

            # Drain any immediate follow-up diagnostics
            while True:
                diag = self._diagnostics_queue.get_nowait()
                diagnostics = diag
        except queue.Empty:
            pass
        return diagnostics

    def _send_request(self, method: str, params: Dict[str, Any]) -> Any:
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
            return response_queue.get(timeout=10)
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
                response_queue.put(message.get("result") or message.get("error") or {})
        else:
            method = message.get("method")
            if method == "textDocument/publishDiagnostics":
                params = message.get("params") or {}
                msg_uri = params.get("uri")
                if msg_uri == self._doc_uri:
                    diagnostics = params.get("diagnostics") or []
                    self._diagnostics_queue.put(diagnostics)

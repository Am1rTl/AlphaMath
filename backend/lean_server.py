"""Session handles for incremental search and independent final Lean audits."""
import re
import threading
import time
import uuid
from pathlib import Path

from lean_cache import LEAN_TIMEOUT, LEAN_STOPPED
from lean_limits import DEFAULT_LEAN_CHECK_SECONDS, MAX_LEAN_CHECK_SECONDS
from lean_service import LeanCheckService
from lean_statement import parse_lean_statement, StatementValidationError


class LeanServerProcess:
    def __init__(self, lean_root: Path, *, service=None, flight_scope=None):
        self.service = service if service is not None else LeanCheckService(lean_root)
        self._owns_service = service is None
        self.flight_scope = flight_scope if flight_scope is not None else uuid.uuid4().hex
        self.closed = False
        self.output = threading.local()
        self.service.prepare(time.monotonic() + 10)

    def _verify(self, text, timeout, fresh):
        deadline = time.monotonic() + max(0, min(timeout, MAX_LEAN_CHECK_SECONDS))
        self.output.axioms = ""
        if self.closed:
            return False, LEAN_STOPPED, ""
        if time.monotonic() >= deadline:
            return False, LEAN_TIMEOUT, ""
        token = self.service.prepare(deadline)
        action = lambda: self.service.execute(self, text, deadline, token, fresh=fresh)
        if fresh or not self.service.reuse_enabled:
            outcome = action()
        else:
            outcome = self.service.cache.get_or_run(
                token, text, action, deadline=deadline,
                cancelled=lambda: self.closed, flight_scope=self.flight_scope)
        if self.closed:
            return False, LEAN_STOPPED, ""
        self.service.assert_current(token)
        self.output.axioms = outcome.axioms
        return outcome.result

    def verify(self, text: str, timeout: float = DEFAULT_LEAN_CHECK_SECONDS):
        return self._verify(text, timeout, fresh=False)

    def verify_fresh(self, text: str, timeout: float = DEFAULT_LEAN_CHECK_SECONDS):
        """Bypass both result cache and warm workers for independent replay."""
        return self._verify(text, timeout, fresh=True)

    def audit(self, source, header, timeout):
        try:
            statement = parse_lean_statement(header)
        except StatementValidationError as exc:
            return False, f"Invalid selected statement: {exc}"
        # The replay must extend the exact reviewed header, never just a matching
        # declaration name or an earlier theorem in a multi-declaration file.
        if not source.startswith(statement.source + "\n"):
            return False, "Proof does not extend the selected statement"
        if statement.kind == "example":
            name = "AlphaMathAuditedExample_" + uuid.uuid4().hex
            source = (source[:statement.declaration_start] + "theorem " + name
                      + source[statement.declaration_end:])
            reference = name
        else:
            name = statement.name
            reference = statement.reference
        ok, message, goals = self.verify_fresh(source + f"\n#print axioms {reference}", timeout)
        if not ok or goals:
            return False, message
        report = self.output.axioms.strip()
        if report == f"'{name}' does not depend on any axioms":
            return True, report
        match = re.fullmatch(re.escape(f"'{name}' depends on axioms: ") + r"\[([^\]]*)\]", report)
        if match and set(map(str.strip, match[1].split(","))) <= {"propext", "Classical.choice", "Quot.sound"}:
            return True, report
        return False, report or "Missing axiom report"

    def shutdown(self):
        self.closed = True
        self.service.cancel(self)
        if self._owns_service:
            self.service.close()

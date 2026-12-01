"""Run each candidate in a fresh Linux namespace with a read-only Lean installation."""
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from lean_limits import lean_slots
from lean_statement import parse_lean_statement, StatementValidationError


LEAN_TIMEOUT = "Lean check timed out"


class LeanServerProcess:
    def __init__(self, lean_root: Path):
        project = Path(lean_root).resolve()
        bwrap = shutil.which("bwrap")
        prlimit = shutil.which("prlimit")
        if not bwrap or not prlimit:
            raise RuntimeError("Lean requires Linux bubblewrap and prlimit")
        toolchain = Path(subprocess.check_output(
            ["lean", "--print-prefix"], cwd=project, text=True, timeout=10
        ).strip()).resolve()
        args = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
                "--new-session", "--cap-drop", "ALL", "--clearenv", "--dev", "/dev",
                "--proc", "/proc", "--size", "67108864", "--tmpfs", "/tmp",
                "--chdir", "/tmp", "--setenv", "HOME", "/tmp",
                "--ro-bind", str(toolchain), "/lean"]
        for directory in ("/usr/lib", "/usr/lib64", "/lib", "/lib64"):
            if Path(directory).exists():
                args.extend(["--ro-bind", directory, directory])
        libraries = []
        builds = [project / ".lake/build/lib/lean",
                  *sorted(project.glob(".lake/packages/*/.lake/build/lib/lean"))]
        for build in builds:
            if build.is_dir():
                mount = f"/packages/{len(libraries)}"
                args.extend(["--ro-bind", str(build), mount])
                libraries.append(mount)
        args.extend(["--setenv", "LEAN_PATH", ":".join(libraries + ["/lean/lib/lean"])])
        self.command = [*args, "--ro-bind", prlimit, "/limit", "/limit", "--as=17179869184", "--cpu=90", "--fsize=4194304",
                        "--nofile=32768", "--nproc=256", "--",
                        "/lean/bin/lean", "-j2", "-M2048", "--stdin", "--json"]
        self.lock = threading.Lock()
        self.processes = set()
        self.closed = False
        self.output = threading.local()

    def verify(self, text: str, timeout: float = 60):
        deadline = time.monotonic() + min(timeout, 90)
        self.output.axioms = ""
        try:
            with lean_slots.slot(timeout=min(timeout, 90)):
                if time.monotonic() >= deadline:
                    return False, LEAN_TIMEOUT, ""
                return self._run(text, deadline)
        except TimeoutError:
            return False, LEAN_TIMEOUT, ""

    def _run(self, text, deadline):
        with tempfile.TemporaryFile() as output:
            with self.lock:
                if self.closed:
                    return False, "Lean session stopped", ""
                proc = subprocess.Popen(self.command, cwd="/", env={},
                                        stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT)
                self.processes.add(proc)
            try:
                proc.communicate(text.encode(), timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return False, LEAN_TIMEOUT, ""
            finally:
                with self.lock:
                    self.processes.discard(proc)
            output.seek(0)
            raw = output.read().decode(errors="replace")
        goals = []
        for line in raw.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                return False, line[:500], ""
            if not isinstance(item, dict):
                return False, "Unexpected compiler output", ""
            msg = str(item.get("data", ""))
            if item.get("kind") == "Tactic.unsolvedGoals":
                goals.append(msg)
            elif item.get("severity") == "error" or "uses 'sorry'" in msg:
                position = item.get("pos") or {}
                line_no = position.get("line")
                lines = text.splitlines()
                if isinstance(line_no, int) and 1 <= line_no <= len(lines):
                    column = position.get("column", 0) + 1
                    snippet = lines[line_no - 1][:240].replace("\u200b", "⟨U+200B⟩")
                    msg = f"{msg} (line {line_no}, column {column})\n{snippet}"
                return False, msg, ""
            elif item.get("severity") == "information" and item.get("pos", {}).get("line") == len(text.splitlines()):
                self.output.axioms = msg
        if proc.returncode == 1 and goals:
            return True, "Open goals", "\n\n".join(goals)
        if proc.returncode or goals:
            return False, f"Lean exited with status {proc.returncode}", ""
        return True, "Proof complete", ""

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
        ok, message, goals = self.verify(source + f"\n#print axioms {reference}", timeout)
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
        with self.lock:
            self.closed = True
            for proc in self.processes:
                proc.kill()

import subprocess
import uuid
from pathlib import Path
from typing import Tuple


class LeanRepl:
    """Lightweight manager for verifying Lean snippets.

    This implementation writes snippets to temporary files and invokes
    `lake env lean` to emulate an interactive REPL. It exposes the same API
    that a future JSON-RPC lean --server integration would provide.
    """

    def __init__(self, lean_root: Path):
        self.lean_root = Path(lean_root)
        self.tmp_dir = self.lean_root / "tmp_proofs"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def run(self, code: str) -> Tuple[bool, str, str]:
        file_path = self.tmp_dir / f"proof_{uuid.uuid4().hex}.lean"
        file_path.write_text(code, encoding="utf-8")
        rel_path = file_path.relative_to(self.lean_root)
        cmd = f"cd {self.lean_root} && lake env lean {rel_path}"
        try:
            result = subprocess.run(
                ["bash", "-lc", cmd],
                capture_output=True,
                text=True,
                timeout=180,
            )
            diagnostics = (result.stdout + "\n" + result.stderr).strip()
            goal_state = _extract_goal_state(diagnostics)
            if result.returncode == 0:
                return True, diagnostics or "Lean verification succeeded.", goal_state
            return False, diagnostics or "Lean verification failed.", goal_state
        except FileNotFoundError:
            return False, "Lean executable not found. Ensure Lean/Lake is installed.", ""
        except subprocess.TimeoutExpired:
            return False, "Lean verification timed out.", ""
        finally:
            try:
                file_path.unlink()
            except OSError:
                pass


def _extract_goal_state(diagnostics: str) -> str:
    if not diagnostics:
        return ""
    goal_lines = []
    capture = False
    for line in diagnostics.splitlines():
        stripped = line.strip()
        if "⊢" in stripped:
            goal_lines.append(stripped)
            capture = True
            continue
        if capture and stripped and not stripped.startswith("at ") and "error:" not in stripped.lower():
            goal_lines.append(stripped)
        if capture and not stripped:
            break
    return "\n".join(goal_lines).strip()

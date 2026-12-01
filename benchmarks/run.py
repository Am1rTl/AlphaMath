"""Run the pinned SAT and arithmetic lemmas with the production search manager."""
import argparse
from contextlib import redirect_stdout
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import search_manager
from research import SearchBudget

CASES = {
    "cnf_append": """import Std
theorem cnf_append {L : Type} (v : L → Bool) (f g : List (List L)) :
    (f ++ g).all (fun c => c.any v) =
    (f.all (fun c => c.any v) && g.all (fun c => c.any v)) := by""",
    "empty_clause": """import Std
theorem empty_clause {L : Type} (v : L → Bool) (f : List (List L)) :
    (([] : List L) :: f).all (fun c => c.any v) = false := by""",
    "prime_lower_bound": """import Mathlib
theorem prime_lower_bound (p : ℕ) (h : Nat.Prime p) : 1 < p := by""",
    "parity_step": """import Mathlib
theorem parity_step (a b : ℕ) (h : a = 2 * b) : a % 2 = 0 := by""",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", action="store_true", help="Allow configured OpenRouter calls")
    args = parser.parse_args()
    if args.model:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    if args.model and not os.getenv("OPENROUTER_API_KEY"):
        parser.error("--model requires OPENROUTER_API_KEY")
    results = []
    with tempfile.TemporaryDirectory() as tmp, redirect_stdout(sys.stderr):
        search_manager.DB_PATH = Path(tmp) / "bench.db"
        manager = search_manager.SearchManager(ROOT / "Lean")
        for name, statement in CASES.items():
            session = manager.create_session(statement, budget=SearchBudget(max_calls=24 if args.model else 0))
            session.thread.join()
            results.append(dict(case=name, status=session.status, nodes=len(session.nodes),
                                **session.report))
    lean = subprocess.check_output(["lean", "--version"], cwd=ROOT / "Lean", text=True).strip()
    manifest = json.loads((ROOT / "Lean/lake-manifest.json").read_text())
    rev = next(p["rev"] for p in manifest["packages"] if p["name"] == "mathlib")
    print(json.dumps(dict(lean=lean, mathlib=rev, mode="model" if args.model else "local",
                          model=os.getenv("OPENROUTER_MODEL", "google/gemini-2.5-flash-lite-preview-09-2025") if args.model else None,
                          proved=sum(r["status"] == "completed" for r in results),
                          total=len(results), results=results), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

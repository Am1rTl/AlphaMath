import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
from dotenv import load_dotenv

from openrouter_client import OpenRouterClient, OpenRouterError

load_dotenv()

app = Flask(__name__, static_folder="../static", template_folder="../templates")
CORS(app, resources={r"/api/*": {"origins": "*"}})

NODE_STATUS_PENDING = "PENDING"
NODE_STATUS_SEARCHING = "SEARCHING"
NODE_STATUS_VERIFIED = "VERIFIED"
NODE_STATUS_FAILED = "FAILED"

BASE_DIR = Path(__file__).resolve().parents[1]
LEAN_ROOT = BASE_DIR / "Lean"
LEAN_TMP_DIR = LEAN_ROOT / "tmp_proofs"
LEAN_TMP_DIR.mkdir(parents=True, exist_ok=True)
MATHLIB_INDEX_PATH = Path(__file__).with_name("mathlib_index.json")
if MATHLIB_INDEX_PATH.exists():
    with open(MATHLIB_INDEX_PATH, "r", encoding="utf-8") as fh:
        MATHLIB_HINTS = json.load(fh)
else:
    MATHLIB_HINTS: List[Dict[str, str]] = []


def _client() -> OpenRouterClient:
    try:
        return OpenRouterClient()
    except OpenRouterError as exc:
        raise


def _error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _make_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _sanitize_probability(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.5
    return max(0.0, min(1.0, num))


def _retrieve_mathlib_hints(query: str, limit: int = 3) -> List[Dict[str, str]]:
    if not MATHLIB_HINTS or not query:
        return []

    tokens = {tok for tok in re.split(r"\W+", query.lower()) if tok}

    def score(entry: Dict[str, str]) -> int:
        text = f"{entry.get('name', '')} {entry.get('statement', '')}".lower()
        return sum(1 for tok in tokens if tok and tok in text)

    ranked = sorted(MATHLIB_HINTS, key=score, reverse=True)
    return [entry for entry in ranked if score(entry) > 0][:limit]


def _format_hints_text(query: str) -> str:
    hints = _retrieve_mathlib_hints(query)
    if not hints:
        return ""
    lines = [f"- {hint.get('name')}: {hint.get('statement')}" for hint in hints]
    return "\n".join(lines)


def _run_lean_verification(code: str) -> Tuple[bool, str]:
    LEAN_TMP_DIR.mkdir(parents=True, exist_ok=True)
    file_path = LEAN_TMP_DIR / f"proof_{uuid.uuid4().hex}.lean"
    file_path.write_text(code, encoding="utf-8")
    rel_path = file_path.relative_to(LEAN_ROOT)
    cmd = f"cd {LEAN_ROOT} && lake env lean {rel_path}"
    try:
        result = subprocess.run(
            ["bash", "-lc", cmd],
            capture_output=True,
            text=True,
            timeout=180,
        )
        diagnostics = (result.stdout + "\n" + result.stderr).strip()
        if result.returncode == 0:
            return True, diagnostics or "Lean verification succeeded."
        return False, diagnostics or "Lean verification failed."
    except FileNotFoundError:
        return False, "Lean executable not found. Ensure Lean/Lake is installed."
    except subprocess.TimeoutExpired:
        return False, "Lean verification timed out."
    finally:
        try:
            file_path.unlink()
        except OSError:
            pass


@app.route("/api/health", methods=["GET"])
def health() -> Any:
    api_key_configured = bool(os.getenv("OPENROUTER_API_KEY"))
    return jsonify({"status": "ok", "openrouter": api_key_configured})


@app.route("/", methods=["GET"])
def index() -> Any:
    return render_template("index.html")


@app.route("/api/strategies", methods=["POST"])
def generate_strategies():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    if not problem:
        return _error("'problem' is required", 422)

    system_prompt = (
        "You are AlphaProof, an automated theorem proving planner that works with formal Lean proofs."
    )
    user_prompt = f"""
    Problem: {problem}

    Propose between 3 and 5 high-level proof strategies for how to solve this theorem in Lean 4.
    Each strategy needs:
      - name: short descriptive title
      - description: 1-2 sentences describing the reasoning steps
      - probability: number between 0 and 1 representing the likelihood of success
    Respond ONLY with valid JSON using the schema:
    {{
      "strategies": [
        {{"name": "...", "description": "...", "probability": 0.0 }}
      ]
    }}
    """

    try:
        payload = _client().chat_json(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=800,
        )
    except OpenRouterError as exc:
        return _error(str(exc), 502)

    raw_strategies: List[Dict[str, Any]] = payload.get("strategies") or []
    formatted = [
        {
            "id": _make_id("strategy"),
            "name": item.get("name", "Unnamed Strategy"),
            "details": item.get("description", ""),
            "status": NODE_STATUS_PENDING,
            "probability": _sanitize_probability(item.get("probability")),
            "children": [],
        }
        for item in raw_strategies
    ]

    return jsonify({"strategies": formatted})


@app.route("/api/refinements", methods=["POST"])
def generate_refinements():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    strategy = (data.get("strategy") or "").strip()
    context = (data.get("context") or "").strip()
    if not problem or not strategy:
        return _error("'problem' and 'strategy' are required", 422)

    hints_text = _format_hints_text(f"{problem}\n{strategy}\n{context}")
    context_note = f"\nExisting Lean context:\n{context}\n" if context else ""
    hints_note = f"\nRelevant mathlib lemmas:\n{hints_text}\n" if hints_text else ""
    user_prompt = f"""
    You are AlphaProof's planner. The theorem is: {problem}
    The current strategy is: {strategy}
    {context_note}
    {hints_note}

    Break this strategy into exactly 3 concrete Lean sub-goals or tactics.
    Each sub-goal must include:
      - name: short descriptive title
      - details: precise Lean-level task to complete
      - probability: number between 0 and 1 estimating how promising it is
    Respond with JSON {{"refinements": [{{"name": "...", "details": "...", "probability": 0.0}}]}}.
    """

    try:
        payload = _client().chat_json(
            [
                {
                    "role": "system",
                    "content": "You translate strategies into concrete Lean proof tasks.",
                },
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=700,
        )
    except OpenRouterError as exc:
        return _error(str(exc), 502)

    items: List[Dict[str, Any]] = payload.get("refinements") or []
    refinements = [
        {
            "id": _make_id("tactic"),
            "name": item.get("name", "Sub-goal"),
            "details": item.get("details", ""),
            "status": NODE_STATUS_PENDING,
            "probability": _sanitize_probability(item.get("probability")),
            "children": [],
        }
        for item in items
    ]

    return jsonify({"refinements": refinements})


@app.route("/api/formalize", methods=["POST"])
def formalize_step():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    tactic = (data.get("tactic") or "").strip()
    context = (data.get("context") or "").strip()
    if not problem or not tactic:
        return _error("'problem' and 'tactic' are required", 422)

    hints_text = _format_hints_text(f"{problem}\n{tactic}\n{context}")
    context_note = f"\nExisting Lean context:\n{context}\n" if context else ""
    hints_note = f"\nRelevant mathlib lemmas:\n{hints_text}\n" if hints_text else ""
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {context_note}
    {hints_note}

    Write Lean 4 code that proves the stated sub-goal.
    Respond with JSON {{"code": "<Lean snippet>", "comment": "optional explanation"}}.
    Restrict the response to Lean syntax only in the code field.
    """

    try:
        payload = _client().chat_json(
            [
                {
                    "role": "system",
                    "content": "You translate sub-goals into Lean 4 proofs.",
                },
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=900,
        )
    except OpenRouterError as exc:
        return _error(str(exc), 502)

    code = payload.get("code", "-- no code generated --")
    comment = payload.get("comment", "")
    return jsonify({"code": code, "comment": comment})


@app.route("/api/repair", methods=["POST"])
def repair_step():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    tactic = (data.get("tactic") or "").strip()
    previous_code = (data.get("code") or "").strip()
    error_message = (data.get("error") or "").strip()
    context = (data.get("context") or "").strip()
    if not problem or not tactic or not previous_code or not error_message:
        return _error("'problem', 'tactic', 'code', and 'error' are required", 422)

    hints_text = _format_hints_text(
        f"{problem}\n{tactic}\n{context}\n{error_message}\n{previous_code}"
    )
    hints_note = f"\nRelevant mathlib lemmas:\n{hints_text}\n" if hints_text else ""
    context_note = f"\nExisting Lean context:\n{context}\n" if context else ""
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {context_note}

    The previous Lean code failed to compile:
    ```
    {previous_code}
    ```

    Lean reported the following error:
    ```
    {error_message}
    ```
    {hints_note}

    Provide a corrected Lean 4 snippet that fixes the issue.
    Respond with JSON {{"code": "<Lean snippet>", "comment": "optional explanation"}}.
    """

    try:
        payload = _client().chat_json(
            [
                {
                    "role": "system",
                    "content": "You are a Lean 4 programming assistant focused on repairing proofs.",
                },
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=900,
        )
    except OpenRouterError as exc:
        return _error(str(exc), 502)

    code = payload.get("code", "-- no code generated --")
    comment = payload.get("comment", "")
    return jsonify({"code": code, "comment": comment})


@app.route("/api/verify", methods=["POST"])
def verify_step():
    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip()
    problem = (data.get("problem") or "").strip()
    tactic = (data.get("tactic") or "").strip()
    if not code:
        return _error("'code' is required", 422)

    success, diagnostics = _run_lean_verification(code)
    if success:
        final_answer = ""
        summary_prompt = None
        if problem:
            summary_prompt = f"""
            Problem: {problem}
            Sub-goal: {tactic}
            Lean snippet:
            ```
            {code}
            ```

            Summarize the mathematical conclusion proved above in one concise sentence or value.
            """
        if summary_prompt:
            try:
                payload = _client().chat_json(
                    [
                        {
                            "role": "system",
                            "content": "You summarize Lean proofs into final mathematical answers.",
                        },
                        {"role": "user", "content": summary_prompt},
                    ],
                    max_tokens=200,
                )
                final_answer = payload.get("answer") or payload.get("summary") or payload.get("raw_response", "")
            except OpenRouterError:
                final_answer = ""
        return jsonify(
            {
                "valid": True,
                "message": diagnostics,
                "finalAnswer": final_answer.strip(),
            }
        )

    return jsonify({"valid": False, "message": diagnostics, "finalAnswer": ""})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)

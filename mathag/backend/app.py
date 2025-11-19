import os
import uuid
from typing import Any, Dict, List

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
    if not problem or not strategy:
        return _error("'problem' and 'strategy' are required", 422)

    user_prompt = f"""
    You are AlphaProof's planner. The theorem is: {problem}
    The current strategy is: {strategy}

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
    if not problem or not tactic:
        return _error("'problem' and 'tactic' are required", 422)

    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}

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


@app.route("/api/verify", methods=["POST"])
def verify_step():
    data = request.get_json(force=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return _error("'code' is required", 422)

    user_prompt = f"""
    Review the following Lean 4 code:
    ```
    {code}
    ```
    Determine whether it is likely to compile and contribute correctly to the proof.
    Respond with JSON {{"valid": true/false, "message": "short explanation", "final_answer": "concise numeric or textual result"}}.
    """

    try:
        payload = _client().chat_json(
            [
                {
                    "role": "system",
                    "content": "You are AlphaProof's verifier that critiques Lean code.",
                },
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=400,
        )
    except OpenRouterError as exc:
        return _error(str(exc), 502)

    raw_response = payload.get("raw_response")
    valid = bool(payload.get("valid")) if "valid" in payload else False
    message = payload.get("message") or (
        raw_response and f"LLM returned non-JSON response: {raw_response}"
    ) or ""
    final_answer = (
        payload.get("final_answer")
        or payload.get("finalAnswer")
        or (raw_response if valid else "")
    )
    return jsonify({"valid": valid, "message": message, "finalAnswer": final_answer})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)

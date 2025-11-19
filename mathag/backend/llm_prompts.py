import json
from typing import Any, Dict, List, Optional

from openrouter_client import OpenRouterClient, OpenRouterError


def _client() -> OpenRouterClient:
    return OpenRouterClient()


def generate_strategies_llm(problem: str) -> List[Dict[str, Any]]:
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

    response = _client().chat_json(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=800,
    )
    return response.get("strategies") or []


def generate_refinements_llm(
    problem: str,
    strategy: str,
    context: str = "",
    hints: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    hints = hints or []
    if hints:
        hints_text = "Use these Mathlib theorems if helpful:\n" + "\n".join(
            [f"- {hint.get('name')}: {hint.get('statement')}" for hint in hints]
        )
    else:
        hints_text = ""

    user_prompt = f"""
    You are AlphaProof's planner. The theorem is: {problem}
    The current strategy is: {strategy}
    {f"Existing Lean context:\n{context}\n" if context else ""}

    {hints_text}

    Break this strategy into exactly 3 concrete Lean sub-goals or tactics.
    Each sub-goal must include:
      - name: short descriptive title
      - details: precise Lean-level task to complete
      - probability: number between 0 and 1 estimating how promising it is
    Respond with JSON {{"refinements": [{{"name": "...", "details": "...", "probability": 0.0}}]}}.
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You translate strategies into concrete Lean proof tasks.",
            },
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=700,
    )
    return response.get("refinements") or []


def formalize_llm(problem: str, tactic: str, context: str = "") -> Dict[str, str]:
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {f"Existing Lean context:\n{context}\n" if context else ""}

    Write Lean 4 code that proves the stated sub-goal.
    Respond with JSON {{"code": "<Lean snippet>", "comment": "optional explanation"}}.
    Restrict the response to Lean syntax only in the code field.
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You translate sub-goals into Lean 4 proofs.",
            },
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=900,
    )
    return {
        "code": response.get("code", ""),
        "comment": response.get("comment", ""),
    }


def repair_llm(
    problem: str,
    tactic: str,
    code: str,
    error: str,
    context: str = "",
    goal_state: str = "",
) -> Dict[str, str]:
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {f"Current Lean goal state:\n{goal_state}\n" if goal_state else ""}
    {f"Existing Lean context:\n{context}\n" if context else ""}

    The previous Lean code failed to compile:
    ```
    {code}
    ```

    Lean reported the following error:
    ```
    {error}
    ```

    Provide a corrected Lean 4 snippet that fixes the issue.
    Respond with JSON {{"code": "<Lean snippet>", "comment": "optional explanation"}}.
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You are a Lean 4 programming assistant focused on repairing proofs.",
            },
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=900,
    )
    return {
        "code": response.get("code", ""),
        "comment": response.get("comment", ""),
    }


def summarize_llm(problem: str, tactic: str, code: str) -> str:
    summary_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    Lean snippet:
    ```
    {code}
    ```

    Summarize the mathematical conclusion proved above in one concise sentence or value.
    """
    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You summarize Lean proofs into final mathematical answers.",
            },
            {"role": "user", "content": summary_prompt},
        ],
        max_tokens=200,
    )
    return response.get("answer") or response.get("summary") or response.get("raw_response", "")


def score_tactic_llm(problem: str, goal_state: str, tactic: str) -> float:
    user_prompt = f"""
    You are a critic that evaluates Lean tactics.

    Goal state:
    ```
    {goal_state}
    ```

    Proposed tactic:
    ```
    {tactic}
    ```

    Return JSON {{"score": number between 0 and 1}} indicating how helpful this tactic is in reaching the goal.
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You score Lean tactics on how helpful they are in reaching the goal.",
            },
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=150,
    )
    try:
        return float(response.get("score", 0.5))
    except (TypeError, ValueError):
        return 0.5


def evaluate_goal_llm(problem: str, goal_state: str) -> float:
    if not goal_state:
        return 1.0
    prompt = f"""
    You are a Lean critic evaluating proof progress.

    Problem:
    {problem}

    Current goal state:
    ```
    {goal_state}
    ```

    Estimate the probability (0.0 to 1.0) that this goal can be proven easily from here.
    Respond with JSON {{"score": number}}.
    """
    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You judge how close a Lean goal is to completion.",
            },
            {"role": "user", "content": prompt},
        ],
        max_tokens=120,
    )
    try:
        return float(response.get("score", 0.5))
    except (TypeError, ValueError):
        return 0.5

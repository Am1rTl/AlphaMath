import json
from typing import Any, Dict, List, Optional

from openrouter_client import OpenRouterClient, OpenRouterError


def _client() -> OpenRouterClient:
    return OpenRouterClient()


def generate_proof_plan(problem: str, theorem_code: str) -> str:
    """
    Generates a high-level informal proof sketch to guide the formalization.
    """
    user_prompt = f"""
    You are a mathematician drafting a proof plan before formalizing it in Lean 4.
    
    Problem (Natural Language):
    {problem}

    Formal Statement (Lean 4):
    {theorem_code}

    Task:
    Write a concise, step-by-step informal proof sketch. 
    Do NOT write Lean code yet. Write in English/Math.
    Focus on the logic: "First, we use induction on n...", "Then we apply lemma X...", "Finally, we show contradiction...".
    
    Respond ONLY with the plan text.
    """

    response = _client().chat(
        [
            {"role": "system", "content": "You are a strategic mathematical planner."},
            {"role": "user", "content": user_prompt},
        ]
    )
    return response or "Proceed by logical deduction."


def generate_next_tactic(
    goal_state: str, 
    history: str, 
    hints: Optional[List[Dict[str, str]]] = None,
    plan: str = ""
) -> List[str]:
    # Формируем текст подсказок
    hints_text = ""
    if hints:
        hints_list = "\n".join([f"- {h.get('name')}: {h.get('statement')}" for h in hints])
        hints_text = f"\n\nREFERENCED THEOREMS (Use these exact names if applicable):\n{hints_list}"

    user_prompt = f"""
    We are proving a theorem in Lean 4 (Mathlib4).
    
    HIGH-LEVEL PROOF PLAN (Follow this guide):
    {plan if plan else "Standard logical derivation."}
    
    IMPORTANT RULES & SYNTAX:
    1. **Lean 4 Only**: Do NOT use Lean 3 syntax (e.g., avoid 'begin...end', use 'by').
    2. Use 'Int' for Integers, 'Nat' for Natural numbers.
    3. **Parity**: Use 'Even n' and 'Odd n'. NEVER use 'n.even', 'n even', or 'n.is_even'.
    4. **Modular arithmetic**: Use 'n % 2 = 0' or 'n % 2 = 1' if Even/Odd predicates are not enough.
    5. Check the Goal State carefully.
    6. If referenced theorems are provided, use their EXACT names.
    7. **Never output '...' or placeholders**. Write complete, valid Lean code.
    
    STRATEGY TIPS:
    - PRIORITY 1: CHECK RAG HINTS.
      * If the hint is an equivalence (↔), use "rw [HintName] at h" or "rw [HintName]".
      * If the hint is an implication (→), use "apply HintName".
      * Example: To use 'Int.even_pow' (which is n^k is even ↔ n is even), WRITE: "rw [Int.even_pow] at h".
    - Avoid "cases n" on Integers unless absolutely necessary. It creates complex subgoals ('ofNat', 'negSucc') that are hard to manage.
    - If you use "contrapose!", check the new goal carefully. Variables might move into the goal statement.
    - For simple arithmetic or algebra equality, try tactics: "ring", "linarith", or "simp".
    - For Integers (Int): Induction works differently than Nat. Avoid "induction n" unless you handle 'ofNat' and 'negSucc'. Use "intro" mostly.
    - Do NOT guess theorem names (like Int.pow_two). Instead, unfold definitions: "unfold Even at *", or use "simp [Even]".
    - Avoid "split" tactic unless the goal has if/else or match expressions.
    - **Variable renaming**: When using cases or induction, be careful with variable names. Look at the Goal State to see generated names (like n✝). You may need to rename them using "rename_i".
    - **Check goal type**: If the goal is "Even n" (not an implication), do NOT use "intro". Only use "intro" when the goal is an implication (→) or universal quantifier (∀).
    {hints_text}

    Previous code:
    {history}

    Current Goal State:
    {goal_state}

    Generate 3 options for the NEXT tactic (only one line of code) that will advance the proof.
    Do not try to close the entire proof immediately if it is difficult.
    Examples of tactics: "intro h", "unfold Even at *", "cases n", "ring", "simp [Even]".
    Respond ONLY with valid JSON using the schema:
    {{
      "tactics": [
        "tactic 1",
        "tactic 2",
        "tactic 3"
      ]
    }}
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You are a Lean 4 (Mathlib4) expert and tactic generator. You MUST write strictly in Lean 4 syntax. Do NOT use Lean 3 syntax or theorems. You output only valid JSON.",
            },
            {"role": "user", "content": user_prompt},
        ]
    )
    return response.get("tactics") or []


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
        ]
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
        ]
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
                "content": "You are a Lean 4 expert. You translate sub-goals into strict Lean 4 proofs (Mathlib4). Do NOT use Lean 3 syntax.",
            },
            {"role": "user", "content": user_prompt},
        ]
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
                "content": "You are a Lean 4 programming assistant focused on repairing proofs. You write only valid Lean 4 code. Do NOT use Lean 3 syntax.",
            },
            {"role": "user", "content": user_prompt},
        ]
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

    Summarize the mathematical conclusion in JSON format.
    Respond ONLY with JSON: {{"answer": "<your concise summary>"}}
    """
    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You summarize Lean proofs into final mathematical answers.",
            },
            {"role": "user", "content": summary_prompt},
        ],
        response_format={"type": "json_object"},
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
        ]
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
        ]
    )
    try:
        return float(response.get("score", 0.5))
    except (TypeError, ValueError):
        return 0.5


def formalize_problem_statement(problem: str) -> List[str]:
    """
    Converts a natural language problem into a Lean 4 theorem header.
    Example: "Prove 1+1=2" -> ["theorem simple_math : 1 + 1 = 2 := by"]
    """
    user_prompt = f"""
    You are a Lean 4 expert.
    Translate the following natural language mathematical problem into a formal Lean 4 theorem statement.
    
    Problem:
    {problem}

    Output 3 options for the theorem header.
    
    IMPORTANT SYNTAX CHEATSHEET:
    1. For "n is even", use the predicate: Even n
       (DO NOT use: n.even, n.is_even, or n even)
    2. For "n is odd", use the predicate: Odd n
    3. For integers use type ℤ (entered as \\Z) or Int.
    4. For natural numbers use type ℕ (entered as \\N) or Nat.
    5. Example: "if n^2 is even then n is even" -> "theorem solve_this (n : Int) (h : Even (n^2)) : Even n := by"

    Crucial rules:
    1. Start with 'theorem' or 'example'.
    2. End exactly with ':= by'.
    3. Do NOT write the proof body.
    4. Respond ONLY with valid JSON:
    {{
      "theorems": [
        "theorem solve_this ... := by",
        "example ... := by"
      ]
    }}
    """

    response = _client().chat_json(
        [
            {
                "role": "system",
                "content": "You translate math problems into Lean 4 (Mathlib4) theorem headers. STRICTLY Lean 4 syntax. Do NOT use Lean 3.",
            },
            {"role": "user", "content": user_prompt},
        ]
    )
    return response.get("theorems") or []


def explain_proof_to_human(problem: str, lean_code: str) -> str:
    """
    Генерирует человекочитаемое объяснение найденного доказательства.
    """
    user_prompt = f"""
You are a helpful math tutor. We have successfully proved a theorem in Lean 4.

Original Problem:
{problem}

Final Lean 4 Code:
{lean_code}

Please provide a response in the following format:
1. **Explanation**: A brief, clear English summary of the proof strategy (2-3 sentences). Explain *why* this works (e.g. "We used proof by contradiction..." or "We applied the theorem Int.even_pow...").
2. **Code**: The provided Lean code inside a markdown block.

Do NOT output JSON. Output valid Markdown text.
"""

    # Используем обычный chat (не chat_json), так как нам нужен текст
    response = _client().chat(
        [
            {
                "role": "system",
                "content": "You explain mathematical proofs clearly.",
            },
            {"role": "user", "content": user_prompt},
        ]
    )
    return response


def select_premises_llm(problem: str, goal_state: str, candidates: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    Smart Premise Selection: Asks LLM to pick the most relevant theorems from a retrieved list.
    """
    # Формируем список кандидатов для промпта
    candidates_text = ""
    for i, c in enumerate(candidates):
        candidates_text += f"[{i}] {c.get('name')}: {c.get('statement')}\n"

    user_prompt = f"""
    We are trying to prove the following theorem in Lean 4:
    Problem: {problem}
    Current Goal: {goal_state}

    We have retrieved the following potential lemmas from Mathlib (using vector search):
    {candidates_text}

    Identify which of these lemmas (if any) are CRITICAL for the next step of the proof.
    Select up to 5 most relevant lemmas. If a lemma seems irrelevant, ignore it.
    
    Respond with a JSON list of indices: {{"selected_indices": [0, 4, 12]}}
    """

    response = _client().chat_json(
        [
            {"role": "system", "content": "You are a senior mathematician helping to select lemmas for a proof."},
            {"role": "user", "content": user_prompt},
        ]
    )
    
    selected_indices = response.get("selected_indices", [])
    # Возвращаем отфильтрованный список
    valid_results = []
    for idx in selected_indices:
        if isinstance(idx, int) and 0 <= idx < len(candidates):
            valid_results.append(candidates[idx])
            
    return valid_results

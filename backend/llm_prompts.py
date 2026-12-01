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


def proof_excerpt(code: str, limit: int = 16000) -> str:
    """Bound the growing proof history in prompts. Lean always receives the original."""
    if len(code) <= limit:
        return code
    marker = "\n-- [middle of proof omitted from model input]\n"
    prefix = limit // 3
    return code[:prefix] + marker + code[-(limit - prefix - len(marker)):]


def generate_next_tactic(
    goal_state: str, 
    history: str, 
    hints: Optional[List[Dict[str, str]]] = None,
    plan: str = ""
) -> List[str]:
    # 1. АВТОМАТИЧЕСКАЯ ДЕТЕКЦИЯ ТИПА (Python Logic)
    # Мы сами проверяем, есть ли в цели символы целых или натуральных чисел
    type_context_instruction = ""
    is_integer = "ℤ" in goal_state or "Int" in goal_state
    is_natural = "ℕ" in goal_state or "Nat" in goal_state

    if is_integer and not is_natural:
        type_context_instruction = "STRICT MODE: The goal uses Integers (ℤ). ALL lemmas MUST be prefixed with 'Int.' (e.g., use 'Int.even_add', NOT 'Nat.even_add')."
    elif is_natural and not is_integer:
        type_context_instruction = "STRICT MODE: The goal uses Natural numbers (ℕ). ALL lemmas MUST be prefixed with 'Nat.' (e.g., use 'Nat.prime_iff', NOT 'Int.prime_iff')."
    elif is_integer and is_natural:
        type_context_instruction = "MIXED MODE: The goal contains both ℤ and ℕ. Check variable types carefully before applying theorems."

    # Формируем текст подсказок
    hints_text = ""
    if hints:
        # Добавляем инструкцию к подсказкам
        hints_list = []
        for h in hints:
            name = h.get('name')
            stmt = h.get('statement')
            # Если мы точно знаем тип, мы можем даже попытаться "подсказать" префикс прямо здесь
            if is_integer and not "Int." in name and not "Nat." in name:
                hints_list.append(f"- {name} (Likely 'Int.{name}'): {stmt}")
            elif is_natural and not "Int." in name and not "Nat." in name:
                hints_list.append(f"- {name} (Likely 'Nat.{name}'): {stmt}")
            else:
                hints_list.append(f"- {name}: {stmt}")
        
        hints_str = "\n".join(hints_list)
        hints_text = f"\n\nREFERENCED THEOREMS (Use these exact names if applicable):\n{hints_str}"

    user_prompt = f"""
    We are proving a theorem in Lean 4 (Mathlib4).
    
    HIGH-LEVEL PROOF PLAN:
    {plan if plan else "Standard logical derivation."}
    
    === TYPE SYSTEM CONTEXT (DETECTED AUTOMATICALLY) ===
    {type_context_instruction}
    ====================================================

    IMPORTANT RULES:
    1. **Lean 4 Syntax Only**: Do NOT use Lean 3 syntax (e.g., avoid 'begin...end', use 'by').
    2. **Parity**: Use 'Even n' and 'Odd n'. NEVER use 'n.even', 'n even', or 'n.is_even'.
    3. **Namespace Safety**: If the hint is 'even_or_odd' and mode is Integers, you MUST write 'Int.even_or_odd'.
    4. **Never output '...' or placeholders**. Write complete, valid Lean code.
    5. **NO CHEATING**: NEVER use the tactic 'sorry' or 'admit'. If you are stuck, try a simpler step like 'unfold', 'intro', or 'simp'.

    CRITICAL TACTIC RULES (Fixes for common errors):
    1. **Proof by Contradiction**: 
       - IF goal is `A → B` -> use `contrapose` or `contrapose!`.
       - IF goal is atomic (`Even n`, `False`, etc.) -> use `by_contra h_neg`.
    2. **Calculations (`calc`)**:
       - **NEVER** use a raw `calc` block if the current goal is `False` or a logical proposition. `calc` proves equalities.
       - **CORRECT:** `have h_calc : LHS = RHS := calc ...` (Assign the result to a hypothesis).
       - **INCORRECT:** `calc ...` (Will fail with "type mismatch").
    3. **Introductions**:
       - DO NOT use `intro` if the goal has no arrow `→` or `∀`. (Error: "no additional binders").

    GENERAL PROOF STRATEGIES:
    1. **Closing Arithmetic Goals (The "Hammer" Tactics)**:
       - Do not try to prove arithmetic properties manually step-by-step.
       - Use `omega` (Best for Integers/Naturals, handles inequalities, parity, mod, divisibility).
       - Use `ring` (For polynomial equalities like `(a+b)^2 = a^2 + 2ab + b^2`).
       - Use `linarith` (For linear inequalities).
    2. **Handling Existence (`∃`, `Even`, `Odd`, `dvd`)**:
       - If `simp` or `aesop` fails to prove `Even x` or `∃ k, ...`, you must provide the witness explicitly.
       - Example: To prove `Odd (2*k + 1)`, use tactic `use k` followed by `ring` or `omega`.
       - Do not rely on `unfold` alone; give the value!
    3. **Cases on Integers**:
       - Instead of `cases n`, often it is better to use `rw [Int.even_iff_not_odd]` or apply `Int.even_or_odd`.
       - `cases` on Int creates complex subgoals ('ofNat', 'negSucc') that are hard to manage.

    STRATEGY TIPS:
    - PRIORITY 1: CHECK RAG HINTS with correct namespaces (see TYPE SYSTEM CONTEXT above).
    - PRIORITY 2: Try automation first: `omega`, `ring`, `linarith`, `simp`, `aesop`.
    - For Integers (Int): Avoid "induction n" unless you handle 'ofNat' and 'negSucc'.
    - Do NOT guess theorem names. Unfold definitions: "unfold Even at *", or use "simp [Even]".
    {hints_text}

    Previous code:
    {proof_excerpt(history)}

    Current Goal State:
    {goal_state}

    Generate 3 options for the NEXT tactic (only one line of code) that will advance the proof.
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
                "content": "You are a Lean 4 expert. You strictly follow namespace instructions and tactic safety rules.",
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

    context_text = f"Existing Lean context:\n{context}\n" if context else ""
    user_prompt = f"""
    You are AlphaProof's planner. The theorem is: {problem}
    The current strategy is: {strategy}
    {context_text}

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
    context_text = f"Existing Lean context:\n{context}\n" if context else ""
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {context_text}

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
    context_text = f"Existing Lean context:\n{context}\n" if context else ""
    goal_text = f"Current Lean goal state:\n{goal_state}\n" if goal_state else ""
    user_prompt = f"""
    Problem: {problem}
    Sub-goal: {tactic}
    {goal_text}
    {context_text}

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
    3. For integers use type Int (preferred) or ℤ.
    4. For natural numbers use type Nat (preferred) or ℕ.
    5. Example: "Problem about prime numbers" -> "theorem solve_this (p : Nat) (h : Nat.Prime p) : ... := by"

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

Verified Lean proof (long proofs are excerpted):
{proof_excerpt(lean_code)}

In two or three sentences, explain the strategy supported by the visible proof.
If a middle section is omitted, describe only what the visible steps establish.
Return only the explanation. The application attaches the exact checked code.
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
    return f"{response.strip()}\n\n```lean\n{lean_code}\n```"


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

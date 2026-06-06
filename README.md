# 🧠 AlphaMath (MathAG)

<div align="center">
  <img src="https://img.shields.io/badge/python-3.10+-blue.svg" alt="Python Version">
  <img src="https://img.shields.io/badge/Lean-4-purple.svg" alt="Lean 4">
  <img src="https://img.shields.io/badge/AI-Neuro--Symbolic-red.svg" alt="Neuro-Symbolic AI">
</div>

<br/>

> 🇷🇺 **Русская версия:** Подробное описание проекта на русском языке доступно в [README.ru.md](README.ru.md).

AlphaMath (also known as MathAG) is an open-source implementation of a **Neuro-Symbolic AI agent**, architecturally inspired by Google DeepMind's **AlphaProof**.

It is designed to solve complex mathematical problems by combining the "intuition" of Large Language Models (LLMs) with the strict, absolute mathematical rigor of formal verifiers (**Lean 4**).

Unlike standard chatbots that hallucinate or guess answers, AlphaMath operates on the principle of **provability over probability**. Not a single line of the answer is shown to the user until it is formally proven to be true.

## 🚀 Key Features

*   **Monte Carlo Tree Search (MCTS):** Uses best-first search strategies to explore different proof tactics, balancing exploration and exploitation just like a chess engine.
*   **Formal Verification:** Every LLM-generated tactic is compiled and verified in the background by Lean 4.
*   **Self-Correction (Reflexion):** When Lean throws an error, the system feeds the error message back to the LLM to analyze the mistake and propose a fix.
*   **RAG over Mathlib:** Utilizes Vector Embeddings (`sentence-transformers`) to retrieve relevant lemmas from Mathlib (tens of thousands of theorems) based on the context of the current goal.
*   **Web Interface:** A responsive Flask/JS/D3 frontend to visually monitor the search tree and the agent's thought process in real-time.

---

## 🏗 Architecture & Reasoning Loop

The system is built as an autonomous, self-correcting agent.

```mermaid
graph TD
    User[User] -->|1. Problem Statement| API[Flask API Interface]
    API -->|2. Session Init| SM[Search Manager / MCTS]

    subgraph "The Reasoning Loop"
        direction TB
        SM -->|3. Request Strategy| Tree[Search Tree]

        %% Intuitive Block
        Tree -.->|Context/Goal| RAG[RAG: Mathlib Memory]
        RAG -->|Relevant Theorems| LLM_G["LLM: Tactic Generator"]
        LLM_G -->|Tactic Hypothesis| Executor

        %% Logical Block
        Executor[Executor] -->|Tactic Code| Lean[Lean 4: Verifier]
        Lean -->|Result| Verdict{Check}

        %% Branching
        Verdict -->|✅ Success| Update[Update Tree: New Goal]
        Verdict -->|❌ Error| Reflexion["LLM: Self-Correction"]

        Reflexion -->|Analyze Error| LLM_G
        Update -->|Return Control| SM
    end

    SM -->|4. Finalization| DB[(Session Database)]
    DB -->|5. Visualization| UI[Web Interface]
```

---

## 📂 Repository Structure

*   `backend/` - Flask API, OpenRouter client wrapper, MCTS search manager, and RAG/LLM logic.
*   `Lean/` - Configuration and environment for the Lean 4 formal verifier.
*   `static/` & `templates/` - Vanilla JS, CSS, and HTML for the frontend web interface and D3 tree visualization.
*   `docs/` - Detailed documentation, setup instructions, and changelogs.
*   `tests/` - Python unit tests.

---

## ⚙️ Prerequisites & Setup

1.  **Python 3.10+**
2.  **Lean 4:** Check `docs/LEAN_SETUP.md` for proper installation of Lean 4 and Elan.
3.  **OpenRouter API Key:** Required for LLM access (reasoning models recommended).

### Installation

```bash
# Clone the repository
git clone <your-repo-url>
cd <repo-name>

# Setup Python virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Setup environment variables
cp .env.example .env
# Edit .env and add your OPENROUTER_API_KEY
```

### Running the Application

```bash
# Start the Flask backend (serves both UI and API)
python backend/app.py
```

The application will be available at `http://localhost:5000`.

---

## 📚 Documentation

For more in-depth details, check the `docs/` folder:
*   [LEAN_SETUP.md](docs/LEAN_SETUP.md) - Instructions to correctly configure Lean 4.
*   [SYNTAX_FIX_INSTRUCTIONS.md](docs/SYNTAX_FIX_INSTRUCTIONS.md) - Guidelines for Lean syntax resolutions.
*   [CHANGELOG.md](docs/CHANGELOG.md) - Project history and updates.

---

## 🤝 Workflow Example

1. Open `http://localhost:5000` to load the AlphaMath interface.
2. Enter a theorem (e.g., *Prove that if n is even, then n+2 is also even*) and press **PROVE**.
3. The UI sends a `POST /api/session` request, and the backend begins a best-first (beam-like) search loop.
4. The RAG system identifies the mathematical definition of "even".
5. The agent formulates a hypothesis, generates Lean tactics, and verifies them step-by-step.
6. The D3 tree dynamically visualizes the success, failures, and reflexions until the `Goals accomplished` state is reached.

---

<div align="center">
  <i>"Replacing probabilistic guessing with mathematically proven truth."</i>
</div>

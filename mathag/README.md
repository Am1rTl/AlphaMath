# MathAG (AlphaProof-inspired Agent)

`mathag/` now hosts a single Flask application that serves both the OpenProof-inspired UI and the AlphaProof-style API. The UI (Jinja2 template + vanilla JS + D3) is a thin client that creates sessions via `/api/session` and merely renders the tree/logs reported by the backend search engine. All reasoning (LLM prompts, Lean verification, repair loop) lives on the server via the official `openai` Python SDK (configured with `base_url=https://openrouter.ai/api/v1` as in the snippet from the prompt).

## Structure

- `backend/`: Flask routes for `/api/*` plus the OpenRouter client wrapper.
- `templates/`, `static/`: the frontend (HTML, CSS, JS, D3 tree visualization) rendered directly by Flask.
- `web/`: legacy Vite/React prototype kept for reference if you want to compare implementations.
- `requirements.txt`, `.env.example`: Python dependencies and environment template.

## Prerequisites

- Python 3.10+
- OpenRouter API key with access to a reasoning model (default env uses `openai/gpt-4.1-mini`, update to `deepseek/deepseek-r1-0528-qwen3-8b` or anything else supported).

## Run Everything

```bash
cd mathag
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # edit OPENROUTER_API_KEY, optional model/site metadata
python backend/app.py  # serves both UI and API on http://localhost:5000
```

Environment variables (see `.env.example`):

- `OPENROUTER_API_KEY` **required** – secret from https://openrouter.ai .
- `OPENROUTER_MODEL` – change to `deepseek/deepseek-r1-0528-qwen3-8b`, `anthropic/claude-3.5-sonnet`, etc.
- `OPENROUTER_SITE_URL`, `OPENROUTER_APP_NAME` – forwarded as `HTTP-Referer`/`X-Title` headers for leaderboard attribution.
- `PORT` – override Flask port (defaults to `5000`).

## Endpoints

- `GET /` – AlphaProof dashboard (textarea + logs + D3 tree).
- `GET /api/health` – readiness check (confirms API key + Lean install).
- `POST /api/session` – start a backend proof session (returns `sessionId`).
- `GET /api/session/<id>` – fetch the current tree/logs/final answer for a session.
- `POST /api/session/<id>/control` – send commands such as `{"command":"stop"}`.
- (Legacy) `/api/strategies` and `/api/refinements` remain available for quick prompt inspection, but are not used by the UI.

## Workflow

1. Start the Flask app (step above).
2. Open http://localhost:5000 to load the interface.
3. Enter a theorem and press **PROVE**. The UI sends `POST /api/session`, then polls `/api/session/<id>` every few seconds to render the live tree/logs/final answer reported by the backend.

### Key Improvements

- **Backend-managed search** – the Python service runs a best-first (beam-like) search loop, interacts with OpenRouter, and verifies Lean code, while the UI is purely presentational.
- **Ground-truth verification** – every snippet is compiled via `lake env lean <file>`, and the exact diagnostics (including extracted goal states) flow back into the search.
- **Reflexion loop** – when Lean rejects a tactic, the error + goal state are fed into the LLM repair prompt before marking the branch failed.
- **Context-aware prompts** – strategy/refinement/formalization requests include current Lean context, the latest goal state, and mathlib hints retrieved via TF‑IDF vector search over `backend/mathlib_index.json`.

If you still want the React build, `mathag/web/` contains the previous Vite project, but it’s no longer required for day-to-day usage because the Flask app now bundles both layers.

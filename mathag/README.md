# MathAG (AlphaProof-inspired Agent)

`mathag/` now hosts a single Flask application that serves both the OpenProof-inspired UI and the AlphaProof-style API. The UI (Jinja2 template + vanilla JS + D3) consumes the local `/api/*` endpoints, while the backend streams every reasoning step through OpenRouter using the official `openai` Python SDK (configured with `base_url=https://openrouter.ai/api/v1` as in the snippet from the prompt).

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

- `GET /` – AlphaProof dashboard (textarea + logs + D3 beam-tree).
- `GET /api/health` – readiness check (confirms API key loaded).
- `POST /api/strategies` – LLM policy head (returns ProofNode strategies with probabilities).
- `POST /api/refinements` – tactic expansion for a chosen strategy.
- `POST /api/formalize` – Lean 4 code generation for a specific sub-goal.
- `POST /api/verify` – critique/validation of generated Lean code.

## Workflow

1. Start the Flask app (step above).
2. Open http://localhost:5000 to load the interface.
3. Enter a theorem and press **PROVE**. The UI streams logs, updates the Lean code inspector, and renders the beam-search tree in place—all powered by the `/api/*` routes backed by OpenRouter.

If you still want the React build, `mathag/web/` contains the previous Vite project, but it’s no longer required for day-to-day usage because the Flask app now bundles both layers.

# AlphaMath (MathAG)

> [Документация на русском](README.ru.md)

AlphaMath is an experimental Lean 4 proof-search assistant. A language model proposes statements and tactics, the search manager explores alternatives, and Lean checks the accumulated source. The web interface exposes open goals, rejected steps, resource use, and any audited proof it finds.

The project explores combining language models with a formal verifier. It does not reproduce AlphaProof's training system or establish comparable performance. The included benchmark contains four fixed lemmas, so it is a smoke test rather than evidence of general research capability.

## What a result means

The result panel separates two outputs:

- **Verified Lean proof:** the exact Lean source that passed independent replay and an axiom audit for the selected statement. Copy the source or use **Download .lean**.
- **Model explanation:** generated prose that is not checked by Lean. It can contain mistakes even when the formal proof is correct.

Verification applies to the exact formal statement, definitions, types, and assumptions. Proving `P → P` does not prove `P`. When starting with natural language, review the proposed formal statement before starting the search; checking that it expresses the intended problem remains a separate task.

The final audit permits only `propext`, `Classical.choice`, and `Quot.sound`. Proof holes and additional axioms are rejected. **Verification details** shows the axiom report, project Lean toolchain, pinned Mathlib revision, and source SHA-256. These environment values record project configuration, not an attestation of the installed binaries. The proof is saved and made available before optional explanation generation finishes. Explanation failures do not discard the proof.

Audit evidence records the checks performed by this application. A source hash detects a mismatch with the saved source; it is not itself a proof certificate. Verification trusts Lean, imported libraries, and the handling of compiler diagnostics. The process sandbox limits system access; it does not independently establish soundness for arbitrary adversarial Lean metaprograms.

Older records without the new audit evidence remain visible as **Saved result**. A historical `completed` status or generated explanation alone is not presented as an audited downloadable proof. The Koblitz statement in the repository is a research target; a formal statement or a long search is not evidence that the conjecture has been proved. Exhausting a search budget does not disprove a statement.

## Implementation

| Component | Current behavior |
| --- | --- |
| Search | A tactic tree with UCT branch selection, visit counts, and local goal-progress scoring |
| Verification | Bounded sandboxed LSP workers reuse proof prefixes; exact checks are cached; completed proofs receive fresh independent replay and axiom checking |
| Mathlib retrieval | Local name/statement index; semantic retrieval when a cached embedding model is available, with text retrieval as fallback |
| Scheduling | Shared model and Lean concurrency limits, per-attempt budgets, pause/resume/stop, and persisted retries |
| Persistence | SQLite sessions, tree nodes, logs, settings, and proof audit evidence |
| Frontend | Vanilla JavaScript, virtualized tree rows, and a Canvas graph |

Search paths store complete Lean source for reproduction. During search, a shared worker pool updates persistent documents and lets Lean reuse unchanged prefixes. Exact completed checks are cached across search rounds; final audits always use a fresh compiler. See [Lean performance](docs/lean-performance.md) for resource limits, invalidation, measurements, and the cold-replay switch, and [how it works](docs/how-it-works.md) for the search architecture.

## Setup

Requirements:

- Python 3.10+ and the packages in `requirements.txt`.
- The Lean toolchain pinned in `Lean/lean-toolchain` and Mathlib dependencies pinned in `Lean/lake-manifest.json`.
- Linux with Bubblewrap (`bwrap`), util-linux (`prlimit`), and enabled user namespaces. Candidate execution requires this isolation environment.
- A configured model provider for formalization, new tactic generation, and explanations. Local tactics can solve some inputs without a model call.

```bash
git clone https://github.com/Am1rTl/AlphaMath.git
cd AlphaMath
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Configure `OPENROUTER_API_KEY` and `OPENROUTER_MODEL` in `.env`. Prepare Lean/Mathlib using [the setup instructions](docs/LEAN_SETUP.md), then start the application:

```bash
python backend/app.py
```

Open `http://localhost:5000`. For a shared service, use the authentication and deployment settings in [deploy/README.md](deploy/README.md). Run one application worker with multiple HTTP threads so queues and concurrency controls share one process.

## Use the proof explorer

1. Enter a natural-language problem, or a single Lean theorem/lemma/example header ending in `:= by` with optional imports.
2. For natural language, inspect the proposed formal statement, edit assumptions or quantifiers as needed, and select **Prove reviewed statement**.
3. Inspect the tree and graph. **Open** means Lean accepted a partial step with goals remaining; **Rejected** contains the diagnostic for a rejected candidate. **Timed out** and **Exhausted** do not imply the theorem is false.
4. Use **Pause**, **Resume**, or **Stop task** to control the search. Settings govern shared parallelism and budgets for new searches. A maximum-attempt count of zero allows continued attempts and continued provider usage.
5. When a proof passes audit, read or download its exact source in **Proof result**. The optional model explanation appears separately.

The graph API returns a nullable `proof` object containing `nodeId`, `statement`, `leanCode`, `axioms`, source digest, and environment metadata when recorded evidence matches the saved source. `GET /api/session/<id>/proof` downloads that source. `finalAnswer` remains available for existing clients as the generated explanation or legacy fallback; it is not a verification flag.

## Reproducible checks

```bash
python -m unittest discover -s tests -v
node --test tests/test_proof_result.mjs
python benchmarks/run.py
python benchmarks/lean_checks.py --output /tmp/lean-checks.json
```

The Python suite includes tests that require a working Lean sandbox; inspect reported skips. The JavaScript tests use Node's built-in test runner and add no frontend dependencies. The benchmark runs four fixed SAT/arithmetic lemmas through the production manager in a temporary database. Add `--model` to permit configured provider calls. It reports proof count, versions, runtime, calls, and available usage data; it is not a comprehensive solver evaluation.

To replay a downloaded proof independently, use the same repository revision and pinned Lean/Mathlib environment, then run `lake env lean /absolute/path/to/proof.lean` from `Lean/`. Compare the file's SHA-256 and recorded axiom report with the result panel.

## Repository map

- `backend/`: Flask API, search, model client, scheduling, and Lean integration.
- `Lean/`: pinned proof environment and project definitions.
- `static/`, `templates/`: proof explorer UI.
- `tests/`, `benchmarks/`: regression tests and fixed benchmark cases.
- `research/`: research statements and supporting work.
- `docs/`: architecture, setup, and change history.

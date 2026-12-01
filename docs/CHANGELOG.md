# MathAG Changelog

## 2026-12-01 — Lean verification and proof search

- Accept an explicit Lean theorem header ending in `:= by` through the existing problem field. Preserve its imports or prepend `import Mathlib` when none are supplied. Natural-language input still uses model-assisted formalization.
- Give each Lean session a separate document URI. Wait for diagnostics for the current version and replay a potentially complete proof through the Lean compiler. Keep unsolved goals available for the next step and reject compiler errors and reported uses of `sorry`.
- Try closing a newly stated goal with local Lean tactics before requesting tactics from the model. Deduplicate candidates within an expansion, apply the requested beam width and stop selecting exhausted subtrees.
- Validate the beam width at the API boundary and check the package build path for the Mathlib artifact during startup.
- Read OpenRouter credentials from configuration and honor the selected model. Operators with the previously embedded key should revoke it at the provider.
- Add a reproducible CNF evaluation lemma to the Russian README. The integration test submits it to the search manager, runs Lean with `Std`, and reloads the completed proof from a temporary SQLite database.

Run `python -m unittest discover -s tests -v` from the repository root. The five tests cover consecutive Lean document versions, open and closed goals, invalid tactics and placeholders, exact input, candidate limits, exhausted branches and the persisted CNF proof.

### Remaining research and operational risks

A proof applies to its formal statement and assumptions. Review generated definitions and quantifiers, and record the theorem's axiom dependencies when evaluating research results. Beam width bounds a single expansion. Session-wide limits on nodes, elapsed time and model usage would bound the cost of unsuccessful searches. Before accepting untrusted input on a shared service, isolate Lean workers and restrict their access to files, credentials, the network and compute resources.

The CNF example checks evaluation under a fixed assignment. For performance claims, benchmark a fixed collection of intermediate lemmas using the same Lean, Mathlib and model versions and report proof rate, runtime and model usage. The tests above exercise Lean with its standard library. The full Mathlib and live-provider workflow still needs a separate integration run.

## 2025-11-22 - Session History & Improved RAG

### ✨ New Features

#### 1. **Persistent Session Storage with SQLite**
- All proof sessions are now automatically saved to `mathag.db`
- Sessions persist across server restarts
- Auto-save every 2 seconds during proof search
- Sessions can be restored and viewed later

#### 2. **Session History Sidebar**
- New sidebar UI (☰ menu button) showing all past sessions
- Click any session to load its proof tree, logs, and final answer
- Sessions show status (completed/failed/running/interrupted) and creation date
- Active session is highlighted in the sidebar

#### 3. **Improved RAG with Smart Filtering**
- Increased candidate retrieval from 3 to 20 for better coverage
- Intelligent keyword-based reranking filters out irrelevant theorems
- Special handling for mathematical operations:
  - Power operations (`^`) → filters for 'pow'
  - Multiplication (`*`) → filters for 'mul'
  - Addition (`+`) → filters for 'add'
- Returns top 5 most relevant hints instead of 3

### 🔧 Technical Changes

#### Backend (`search_manager.py`)
- Added `sqlite3` database integration
- New methods:
  - `_init_db()` - Initialize sessions table
  - `_save_session_to_db()` - Persist session state
  - `_load_session_from_db()` - Restore session from DB
  - `get_all_sessions_summary()` - Get session list for sidebar
- Enhanced `_retrieve_hints()` with reranking algorithm
- Added `created_at` timestamp to `SearchSession` dataclass

#### API (`app.py`)
- New endpoint: `GET /api/history` - Returns list of all sessions
- Modified session retrieval to check DB if not in memory
- Added `use_reloader=False` to prevent Flask double-startup

#### Frontend
- **HTML**: Added sidebar structure with history list
- **CSS**: 
  - Sidebar slide-in animation (320px width)
  - History item cards with hover effects
  - Status color coding
  - Menu button styling
- **JavaScript**:
  - `loadHistory()` - Fetch and display session history
  - `loadSession(sessionId)` - Switch to viewing a past session
  - Sidebar open/close event handlers
  - Active session highlighting

### 📊 Database Schema

```sql
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    problem TEXT,
    status TEXT,
    final_answer TEXT,
    tree_data TEXT,  -- JSON serialized proof tree
    logs TEXT,       -- JSON serialized logs
    created_at REAL  -- Unix timestamp
)
```

### 🎯 Benefits

1. **No Lost Work**: All proof attempts are saved automatically
2. **Better Debugging**: Review past sessions to understand failures
3. **More Accurate RAG**: Keyword filtering prevents irrelevant theorem suggestions
4. **Improved Success Rate**: Better hints → better proof strategies

### 🐛 Bug Fixes

- Fixed RAG returning irrelevant theorems (e.g., `Even.sub_odd` for power problems)
- Prevented "Unknown constant" errors from hallucinated theorem names
- Fixed session state loss on server restart

### 📝 Usage

1. **Start a new proof**: Enter problem and click "PROVE"
2. **View history**: Click ☰ menu button (top-left)
3. **Load past session**: Click any item in the history sidebar
4. **Sessions auto-save**: No manual action needed

### 🔮 Future Improvements

- Session search/filter functionality
- Export sessions to JSON
- Session comparison view
- Proof replay/step-through mode

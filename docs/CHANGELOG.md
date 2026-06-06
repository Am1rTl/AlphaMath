# MathAG Changelog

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

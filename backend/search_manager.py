import os
from collections import deque
from contextlib import closing
import threading
import time
import tempfile
import uuid
import sqlite3
import json
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
import math
import hashlib
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("ALPHAMATH_DB", BASE_DIR / "mathag.db"))

from openrouter_client import OpenRouterError, PermanentProviderError, TransientProviderError, default_model
from research import BudgetExceeded, ModelCallLimitExceeded, SearchBudget, active_budget
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context

from premise_index import PremiseIndex
from generation_limits import NoSpareSlot, provider_slots, spare_proposal
from search_queue import MAX_PROVIDER_CONCURRENCY, SearchQueue, SearchSettings
from lean_server import LEAN_TIMEOUT, LeanServerProcess
from lean_service import LeanCheckService
from lean_statement import StatementValidationError, looks_like_lean_statement, parse_lean_statement
from lean_limits import DEFAULT_LEAN_CHECK_SECONDS, LEAN_AUDIT_SECONDS, lean_slots
from llm_prompts import (
    formalize_llm,
    generate_refinements_llm,
    generate_strategies_llm,
    generate_next_tactic,
    formalize_problem_statement,
    score_tactic_llm,
    repair_llm,
    summarize_llm,
    explain_proof_to_human,
)

GRAPH_PAGE_SIZE = 8
OVERVIEW_PAGE_SIZE = 128
MAX_REPAIR_ATTEMPTS = 2
DECLARATION_NAME = re.compile(r"^\s*(?:theorem|lemma)\s+([^\s(:{\[]+)", re.MULTILINE)
ALTERNATIVE_TACTIC_PROMPTS = (
    "Explore a structural argument, introducing or splitting hypotheses when useful.",
    "Explore rewriting or applying a relevant library lemma.",
    "Look for a short tactic using automation, simplification or a witness.",
)



class LeanRetryDeferred(BudgetExceeded):
    """A timed-out candidate needs a new attempt for its retry."""

    def __init__(self):
        super().__init__("Deferring Lean retry to the next attempt")


def _node_id() -> str:
    return uuid.uuid4().hex


def _log_entry(message: str, entry_type: str = "info") -> Dict[str, str]:
    return {
        "id": uuid.uuid4().hex,
        "timestamp": time.strftime("%H:%M:%S"),
        "message": message,
        "type": entry_type,
    }


def _goal_progress(previous: str, current: str) -> float:
    """Break search ties using Lean's open goals; equal scores retain proposal order."""
    if not current.strip():
        return 1.0
    if " ".join(previous.split()) == " ".join(current.split()):
        return 0.25
    # Splitting a theorem into subgoals can be worthwhile. Give ordinary changed
    # states the same prior and a modest bonus for discharging an obligation.
    previous_goals = len(re.findall(r"^\s*⊢", previous, re.MULTILINE))
    current_goals = len(re.findall(r"^\s*⊢", current, re.MULTILINE))
    return 0.75 if 0 < current_goals < previous_goals else 0.5


def _inspector_step(name, code, parent_code):
    """Recover one exact tactic from cumulative sources, including old 40-character labels."""
    step = ""
    if code and parent_code and code.startswith(parent_code + "\n"):
        added = code[len(parent_code) + 1:]
        step = "\n".join(line.removeprefix("  ") for line in added.split("\n"))
    label_prefix = name.removesuffix("...").removesuffix("…")
    shortened = name != label_prefix or len(name) == 100
    if step and (step == name or (shortened and label_prefix and step.startswith(label_prefix))):
        description = ""
    elif parent_code == "" and code and label_prefix and code.startswith(label_prefix):
        description = "Formal statement"
    else:
        description = name
    return {"description": description, "stepCode": step}


@dataclass
class SearchNode:
    id: str
    parent_id: Optional[str]
    depth: int
    name: str
    details: str
    status: str
    probability: float
    children: List[str] = field(default_factory=list)
    lean_code: str = ""
    goal_state: str = ""
    visits: int = 0
    value: float = 0.0
    state_value: float = 0.0
    sketch: str = ""
    tried: List[str] = field(default_factory=list)
    proposals: list = field(default_factory=list)


@dataclass
class SearchSession:
    id: str
    problem: str
    status: str
    logs: List[Dict[str, str]] = field(default_factory=list)
    nodes: Dict[str, SearchNode] = field(default_factory=dict)
    root_id: str = ""
    overview_ids: list = field(default_factory=list, init=False, repr=False)
    activity: Optional[dict] = field(default=None, init=False, repr=False)
    final_answer: str = ""
    lean: Optional[LeanServerProcess] = None
    lean_check_seconds: int = field(default=DEFAULT_LEAN_CHECK_SECONDS, init=False)
    beam_width: Optional[int] = None
    control_lock: threading.RLock = field(default_factory=threading.RLock)
    budget: SearchBudget = field(default_factory=SearchBudget)
    report: dict = field(default_factory=dict)
    pause_requested: threading.Event = field(default_factory=threading.Event)
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None
    deleted: bool = False
    created_at: float = field(default_factory=time.time)


class SearchManager:
    def __init__(self, lean_root: Path, logger: Optional[Any] = None):
        self.sessions: Dict[str, SearchSession] = {}
        self.lean_root = lean_root
        self.lean_service = LeanCheckService(lean_root)
        self.logger = logger
        self.index_path = BASE_DIR / "backend" / "mathlib_index.json"
        self.mathlib_docs: List[Dict[str, str]] = []
        self.premise_index = None
        self.embedding_model = None
        self.embedding_matrix: Optional[np.ndarray] = None
        
        self._sessions_lock = threading.RLock()
        self._init_db()
        self.settings = self._read_settings()
        self.queue = SearchQueue(self.settings.maxConcurrent, self._run_queued)
        provider_slots.resize(self.settings.maxConcurrent)
        lean_slots.resize(self.settings.maxConcurrentLean)
        self._index_lock = threading.Lock()
        self._index_ready = False

    def _init_db(self):
        """Initialize SQLite database for session persistence"""
        with closing(sqlite3.connect(DB_PATH)) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    problem TEXT,
                    status TEXT,
                    final_answer TEXT,
                    tree_data TEXT,
                    logs TEXT,
                    created_at REAL
                )
            """)
            if "metadata" not in {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN metadata TEXT")
            if "graph_logs" not in {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions ADD COLUMN graph_logs TEXT")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS graph_nodes (
                    session_id TEXT, id TEXT, parent TEXT, position INTEGER,
                    name TEXT, status TEXT, probability REAL, childCount INTEGER,
                    details TEXT, leanCode TEXT, PRIMARY KEY(session_id, id)
                )
            """)
            conn.execute("""CREATE INDEX IF NOT EXISTS graph_children
                            ON graph_nodes(session_id, parent, position)""")
            conn.execute("CREATE INDEX IF NOT EXISTS graph_session_order ON graph_nodes(session_id)")
            conn.execute("CREATE TABLE IF NOT EXISTS search_settings (id INTEGER PRIMARY KEY, config TEXT NOT NULL)")
            conn.commit()

    def _read_settings(self):
        with closing(sqlite3.connect(DB_PATH)) as conn:
            row = conn.execute("SELECT config FROM search_settings WHERE id=1").fetchone()
        defaults = SearchSettings(maxOutputTokens=int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "8192")))
        changes = json.loads(row[0]) if row else {}
        # A saved setting can outlive a change in the host or cgroup resources.
        if isinstance(changes, dict):
            saved_limit = changes.get("maxConcurrentLean")
            if type(saved_limit) is int and saved_limit > lean_slots.capacity:
                changes["maxConcurrentLean"] = lean_slots.capacity
        return SearchSettings.updated(defaults, changes, lean_capacity=lean_slots.capacity)

    def update_settings(self, changes):
        with self._sessions_lock:
            updated = SearchSettings.updated(self.settings, changes, lean_capacity=lean_slots.capacity)
            with closing(sqlite3.connect(DB_PATH)) as conn:
                conn.execute("INSERT OR REPLACE INTO search_settings VALUES(1,?)", (json.dumps(asdict(updated)),))
                conn.commit()
            self.settings = updated
            for session in self.sessions.values():
                session.lean_check_seconds = updated.leanCheckSeconds
            provider_slots.resize(updated.maxConcurrent)
            lean_slots.resize(updated.maxConcurrentLean)
            self.queue.resize(updated.maxConcurrent)
        return asdict(updated)

    def recover(self):
        if os.getenv("ALPHAMATH_RESULTS_DIR"):
            with closing(sqlite3.connect(DB_PATH)) as conn:
                proofs = conn.execute("""SELECT id, metadata FROM sessions
                    WHERE status='completed' AND json_type(metadata, '$.proof')='object'""").fetchall()
            for session_id, metadata in proofs:
                proof = self._proof_from_report(json.loads(metadata))
                if proof:
                    self._export_proof(session_id, proof["leanCode"])
        with closing(sqlite3.connect(DB_PATH)) as conn:
            rows = conn.execute("""SELECT id,status FROM sessions
                WHERE status IN ('queued','running','pausing') AND json_extract(metadata,'$.scheduled')=1
                ORDER BY created_at,id""").fetchall()
        for key, old_status in rows:
            session = self.get_session(key)
            with session.control_lock:
                session.status = "paused" if old_status == "pausing" else "queued"
                session.logs.append(_log_entry("Recovered saved search checkpoint.", "system"))
                self._save_session_to_db(session)
                if session.status == "queued":
                    self._start_worker(session)

    def _save_session_to_db(self, session: SearchSession):
        with session.control_lock:
            if session.deleted:
                return
            self._write_session(session)

    def _write_session(self, session):
        """Write a checkpoint and its accounting in the same SQLite transaction."""
        if session.status in {"running", "pausing"}:
            session.report["usage"] = session.budget.snapshot()
            session.report.update(costReports=session.budget.cost_reports, reportedCost=session.budget.cost_usd)
        session.report["totalNodes"] = len(session.nodes)
        # Serialize nodes as flat dictionary for reliable restoration
        nodes_dump = {nid: asdict(n) for nid, n in session.nodes.items()}
        
        with closing(sqlite3.connect(DB_PATH)) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO sessions (id, problem, status, final_answer, tree_data, logs, created_at, metadata, graph_logs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                session.id, 
                session.problem, 
                session.status, 
                session.final_answer,
                json.dumps(nodes_dump),
                json.dumps(session.logs),
                session.created_at, json.dumps(session.report), json.dumps(session.logs[-40:])
            ))
            if session.status != "running":
                positions = {child: i for n in nodes_dump.values()
                             for i, child in enumerate(n["children"])}
                conn.execute("DELETE FROM graph_nodes WHERE session_id=?", (session.id,))
                conn.executemany("INSERT INTO graph_nodes VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    (session.id, n["id"], n["parent_id"], positions.get(n["id"], 0),
                     n["name"], n["status"], n["probability"], len(n["children"]),
                     n["details"], n["lean_code"]) for n in nodes_dump.values()
                ))
            conn.commit()

    def _load_session_from_db(self, session_id: str) -> Optional[SearchSession]:
        """Load session from database"""
        with closing(sqlite3.connect(DB_PATH)) as conn:
            cursor = conn.execute(
                "SELECT id, problem, status, final_answer, tree_data, logs, created_at, metadata FROM sessions WHERE id = ?",
                (session_id,)
            )
            row = cursor.fetchone()
            
        if not row:
            return None
            
        # Restore nodes from serialized data
        nodes_raw = json.loads(row[4])
        nodes = {nid: SearchNode(**data) for nid, data in nodes_raw.items()}
        
        # Find root node (has parent_id = None)
        root_id = next((nid for nid, n in nodes.items() if n.parent_id is None), "")
        
        session = SearchSession(
            id=row[0],
            problem=row[1],
            status=row[2],
            final_answer=row[3],
            logs=json.loads(row[5]),
            nodes=nodes,
            root_id=root_id,
            report=json.loads(row[7] or "{}"),
            created_at=row[6]
        )
        self._recover_explanation(session.report)
        
        if session.status in {"running", "queued", "pausing", "paused"}:
            self._recover_inconclusive_checks(session)
        if session.status == "completed" and "proofNode" not in session.report:
            for candidate in reversed(nodes.values()):
                if candidate.status == "verified":
                    session.report["proofNode"] = candidate.id
                    break

        # If session was running when server restarted, mark as interrupted
        if session.status in {"running", "pausing"}:
            session.status = "interrupted"
             
        self.sessions[session.id] = session
        return session

    def current_search(self):
        """Offer a direct link when exactly one loaded task is active."""
        with self._sessions_lock:
            active = [s for s in self.sessions.values() if s.status in {"running", "queued", "pausing"}]
            if len(active) != 1:
                return None
            session = active[0]
            match = DECLARATION_NAME.search(session.problem)
            return {"id": session.id, "title": match[1] if match else session.problem.partition("\n")[0][:80]}

    def get_all_sessions_summary(self, offset=None) -> List[Dict[str, Any]]:
        """Get list of all sessions for sidebar history"""
        with closing(sqlite3.connect(DB_PATH)) as conn:
            cursor = conn.execute(
                "SELECT id, substr(problem,1,1024), status, created_at FROM sessions ORDER BY created_at DESC, id LIMIT ? OFFSET ?",
                (-1 if offset is None else 30, offset or 0)
            )
            items = []
            for session_id, problem, status, created_at in cursor:
                summary = problem[:50] + "..." if len(problem) > 50 else problem
                declaration = DECLARATION_NAME.search(problem)
                items.append({
                    "id": session_id,
                    "problem": summary,
                    "title": declaration.group(1) if declaration else summary,
                    "status": status,
                    "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(created_at)),
                })
            return items

    def delete_session(self, session_id: str) -> bool:
        """Delete a session from DB and memory"""
        with self._sessions_lock:
            session = self.sessions.pop(session_id, None)
            if session is not None:
                with session.control_lock:
                    session.deleted = True
                    session.status = "stopped"
                    session.stop_event.set()
                    self.queue.cancel(session.id)
                    if session.lean:
                        session.lean.shutdown()

        # 2. Удаляем из базы данных
        try:
            with closing(sqlite3.connect(DB_PATH)) as conn:
                conn.execute("DELETE FROM graph_nodes WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                conn.commit()
            return True
        except Exception as e:
            if self.logger:
                self.logger.error(f"Failed to delete session {session_id}: {e}")
            return False

    def _load_search_index(self):
        try:
            if self.index_path.exists():
                with open(self.index_path, "r", encoding="utf-8") as fh:
                    self.mathlib_docs = json.load(fh)
                
                corpus = [
                    f"{doc.get('name', '')} {doc.get('statement', '')}".strip()
                    for doc in self.mathlib_docs
                ]

                if not corpus:
                    return

                try:
                    from sentence_transformers import SentenceTransformer
                except ImportError:
                    SentenceTransformer = None
                if SentenceTransformer:
                    # Путь к кэшу рядом с индексом
                    cache_file = self.index_path.with_suffix('.npy') 
                    
                    # Загружаем саму модель (это быстро, если она скачана)
                    self.embedding_model = SentenceTransformer(
                        "sentence-transformers/all-mpnet-base-v2", local_files_only=True
                    )

                    # ПРОВЕРКА КЭША
                    if cache_file.exists():
                        print(f"[RAG] Loading cached embeddings from {cache_file.name}...")
                        self.embedding_matrix = np.load(cache_file)
                        
                        # Проверка на рассинхрон (если вы обновили mathlib_index.json, а кэш старый)
                        if self.embedding_matrix.shape[0] != len(corpus):
                            print(f"[RAG] Cache mismatch ({self.embedding_matrix.shape[0]} vs {len(corpus)}). Recomputing...")
                            self.embedding_matrix = None # Сбрасываем, чтобы пересчитать
                    
                    # Если кэша нет или он сброшен — считаем и сохраняем
                    if self.embedding_matrix is None:
                        print(f"[RAG] Computing embeddings for {len(corpus)} items (this may take a while)...")
                        # show_progress_bar=True покажет прогресс в консоли
                        embeddings = self.embedding_model.encode(
                            corpus, 
                            convert_to_numpy=True, 
                            normalize_embeddings=True,
                            show_progress_bar=True 
                        )
                        self.embedding_matrix = embeddings
                        np.save(cache_file, embeddings)
                        print(f"[RAG] Embeddings saved to {cache_file.name}")
                    
                    print(f"[RAG] Ready. Loaded {len(corpus)} entries.")
                
                elif not SentenceTransformer:
                    print("[RAG] sentence-transformers not installed; skipping semantic index.")
            else:
                print("[RAG] mathlib_index.json not found.")
        except Exception as exc:
            print(f"[RAG] Initialization error: {exc}")

    def _retrieve_hints(self, query: str, top_k: int = 3) -> List[Dict[str, str]]:
        if not query:
            return []
        with self._index_lock:
            if not self._index_ready:
                self._load_search_index()
                self._index_ready = True
            
        # 1. ЭТАП RETRIEVAL (Векторный поиск)
        initial_candidates = []
        
        if self.embedding_model and self.embedding_matrix is not None:
            try:
                query_vec = self.embedding_model.encode(
                    [query], convert_to_numpy=True, normalize_embeddings=True
                )[0]
                scores = np.dot(self.embedding_matrix, query_vec)
                top_indices = np.argsort(scores)[::-1][:top_k]
                
                for idx in top_indices:
                    # Фильтруем совсем мусор
                    if scores[idx] > 0.15:
                        initial_candidates.append(self.mathlib_docs[idx])
            except Exception as exc:
                print(f"[RAG] Retrieval error: {exc}")
        
        # Если векторов нет, используем старый текстовый поиск как фоллбэк
        if not initial_candidates:
            with self._index_lock:
                if self.premise_index is None:
                    self.premise_index = PremiseIndex(self.mathlib_docs)
            initial_candidates = self.premise_index.search(query, top_k)

        return initial_candidates[:top_k]

    def create_session(self, problem: str, beam_width: Optional[int] = None, budget=None, max_attempts=1) -> SearchSession:
        # The API previews natural language first. Programmatic callers must also
        # select one immutable declaration before any search or provider request.
        problem = parse_lean_statement(problem).source
        session_id = uuid.uuid4().hex
        session = SearchSession(
            id=session_id,
            problem=problem,
            status="queued",
            beam_width=beam_width, budget=budget or SearchBudget(),
        )
        session.budget.model = session.budget.model or default_model()
        session.report.update(model=session.budget.model, beamWidth=beam_width,
                              reasoningEffort=session.budget.reasoning_effort, serviceTier=session.budget.service_tier)
        session.report.update(scheduled=True, attempt=1, maxAttempts=max_attempts,
                              usage=session.budget.snapshot(), roundStartNodes=0,
                              outputTokensLimit=session.budget.max_output_tokens)
        session.report["usage"]["elapsedSeconds"] = 0
        root = SearchNode(
            id=_node_id(),
            parent_id=None,
            depth=0,
            name="Problem Statement",
            details=problem,
            status="pending",
            probability=1.0,
        )
        session.nodes[root.id] = root
        session.root_id = root.id
        session.logs.append(_log_entry(f"Session {session_id} started.", "system"))
        if self.logger:
            self.logger.info("[%s] Session created: %s", session_id, problem[:80])
        self.sessions[session_id] = session
        
        # Save initial state to database
        self._save_session_to_db(session)

        self._start_worker(session)
        return session

    def _start_worker(self, session):
        delay = max(0, session.report.get("retryAt", 0) - time.time())
        self.queue.submit(session, delay)

    def _run_queued(self, session):
        with session.control_lock:
            if session.status != "queued" or session.deleted:
                return
            self._restore_budget(session)
            session.lean_check_seconds = self.settings.leanCheckSeconds
            session.lean = None
            session.report.pop("retryAt", None)
            session.status = "running"
        self._search_loop(session)

    def _restore_budget(self, session):
        usage = session.report["usage"]
        session.budget = SearchBudget(
            max_nodes=usage["nodesLimit"], max_calls=usage["callsLimit"],
            max_seconds=usage["secondsLimit"], calls=usage["calls"], tokens=usage["tokens"],
            cost_usd=session.report.get("reportedCost", 0), cost_reports=session.report.get("costReports", 0),
            max_output_tokens=session.report.get("outputTokensLimit"),
            reasoning_effort=session.report.get("reasoningEffort", ""),
            service_tier=session.report.get("serviceTier", ""),
            model=session.report["model"], started=time.monotonic() - usage["elapsedSeconds"],
        )
        session.beam_width = session.report.get("beamWidth")

    def get_session(self, session_id: str) -> Optional[SearchSession]:
        with self._sessions_lock:
            return self.sessions.get(session_id) or self._load_session_from_db(session_id)

    def update_call_limit(self, session, max_calls):
        with session.control_lock:
            if session.deleted or session.status not in {"queued", "running", "pausing", "paused"}:
                raise ValueError(f"Cannot change the model call limit for a session with status {session.status}")
            usage = session.report.get("usage")
            if not isinstance(usage, dict):
                raise ValueError("This session has no model call budget")
            # Save the limit immediately without inspecting the nodes that the
            # running search may be editing. Checkpoints take the same lock.
            with closing(sqlite3.connect(DB_PATH)) as conn, conn:
                conn.execute("UPDATE sessions SET metadata = json_set(metadata, '$.usage.callsLimit', ?) WHERE id = ?",
                             (max_calls, session.id))
            session.budget.set_max_calls(max_calls)
            session.report["usage"] = dict(usage, callsLimit=max_calls)
            return session.status

    def update_output_limit(self, session, max_output_tokens):
        with session.control_lock:
            if session.deleted or session.status not in {"queued", "running", "pausing", "paused"}:
                raise ValueError(f"Cannot change the output limit for a session with status {session.status}")
            if not isinstance(session.report.get("usage"), dict):
                raise ValueError("This session has no model budget")
            with closing(sqlite3.connect(DB_PATH)) as conn, conn:
                conn.execute("UPDATE sessions SET metadata = json_set(metadata, '$.outputTokensLimit', ?) WHERE id = ?",
                             (max_output_tokens, session.id))
            session.budget.max_output_tokens = max_output_tokens
            session.report["outputTokensLimit"] = max_output_tokens
            return session.status

    def update_search(self, session, command, model=None, reasoning_effort=None, service_tier=None):
        with session.control_lock:
            if command == "model" and session.status in {"running", "pausing", "paused", "queued"}:
                session.budget.model = model
                session.report["model"] = model
                if reasoning_effort is not None:
                    session.budget.reasoning_effort = reasoning_effort
                    session.report["reasoningEffort"] = reasoning_effort
                if service_tier is not None:
                    session.budget.service_tier = service_tier
                    session.report["serviceTier"] = service_tier
                if session.status in {"queued", "paused"}:
                    self._save_session_to_db(session)
            elif command == "adaptive" and session.status == "paused":
                was_limited = session.report.get("beamWidth") is not None
                session.beam_width = session.report["beamWidth"] = None
                root = session.nodes[session.root_id]
                if was_limited and root.children:
                    # Revisit the reviewed theorem once, keeping all existing branches.
                    session.nodes[root.children[0]].status = "pending"
                    root.status = "expanded"
                self._save_session_to_db(session)
            elif command == "pause" and session.status == "running":
                session.pause_requested.set()
                session.status = "pausing"
                session.logs.append(_log_entry("Finishing the current node before pausing.", "system"))
            elif command == "pause" and session.status == "queued":
                self.queue.cancel(session.id)
                session.status = "paused"
                session.logs.append(_log_entry("Queued search paused.", "system"))
                self._save_session_to_db(session)
            elif command == "resume" and session.status == "paused":
                session.pause_requested.clear()
                session.report.pop("reason", None)
                session.status = "queued"
                session.report.pop("retryAt", None)
                session.logs.append(_log_entry("Search resumed.", "system"))
                self._save_session_to_db(session)
                self._start_worker(session)
            else:
                raise ValueError(f"Cannot {command} a session with status {session.status}")
            return session.status

    def stop_session(self, session_id: str) -> bool:
        session = self.get_session(session_id)
        if not session:
            return False
        with session.control_lock:
            if session.status == "completed":
                return True
            if session.status not in {"queued", "running", "pausing", "paused"}:
                return False
            self.queue.cancel(session.id)
            session.stop_event.set()
            session.status = "stopped"
            session.logs.append(_log_entry("Session stopped by user.", "system"))
            if session.lean:
                session.lean.shutdown()
            self._save_session_to_db(session)
            return True

    def _retry_attempt(self, session, minimum_delay=0):
        report = session.report
        attempt = report.get("attempt", 1)
        limit = report.get("maxAttempts", 1)
        if (limit and attempt >= limit) or not session.budget.max_calls:
            return False
        goals = [n for n in session.nodes.values() if n.goal_state and n.status != "verified"]
        if not goals and session.nodes[session.root_id].proposals:
            goals = [session.nodes[session.root_id]]
        if not goals:
            # A header rejected by Lean cannot be fixed by retrying proof tactics.
            return False
        pending = [n for n in goals if n.status == "pending"]
        candidates = [n for n in pending if n.proposals] or pending or goals
        if pending:
            self._reopen_goals(session, candidates, 1)
        else:
            width = min(provider_slots.snapshot()["limit"], session.budget.max_calls)
            self._reopen_goals(session, candidates, width)
        previous = report["usage"]
        totals = report.setdefault("previousAttempts", {"calls": 0, "tokens": 0, "elapsedSeconds": 0})
        for key in totals:
            totals[key] += previous[key]
        made_progress = len(session.nodes) > max(2, report.get("roundStartNodes", 0))
        budget_limited = isinstance(report.get("reason"), str) and ("limit reached" in report["reason"] or "deferring model requests" in report["reason"])
        delay = 0 if made_progress or (budget_limited and previous["calls"]) else min(60, 2 ** min(attempt, 6))
        report.update(attempt=attempt + 1, roundStartNodes=len(session.nodes),
                      reportedCost=0, costReports=0, retryAt=time.time() + max(delay, minimum_delay))
        report["usage"] = dict(previous, elapsedSeconds=0, calls=0, tokens=0, costUSD=0)
        report["lastRetryReason"] = report.pop("reason", "No unchecked proof branches remain")
        session.logs.append(_log_entry(f"Queued attempt {attempt + 1} with the saved proof frontier.", "system"))
        # Keep UI/log checkpoint size bounded during unattended searches.
        session.logs[:] = session.logs[-500:]
        session.status = "queued"
        return True

    @staticmethod
    def _reopen_goals(session, candidates, limit):
        """Reopen independent goals when the previous frontier is exhausted."""
        selected = set()
        ancestors = set()
        for goal in sorted(candidates, key=lambda node: (node.visits, -node.depth, node.id)):
            if goal.id in ancestors:
                continue
            path = []
            node = goal
            while node.parent_id:
                node = session.nodes[node.parent_id]
                path.append(node)
            if any(parent.id in selected for parent in path):
                continue
            selected.add(goal.id)
            goal.status = "pending"
            for parent in path:
                parent.status = "expanded"
                ancestors.add(parent.id)
            if len(selected) >= limit:
                break

    def _search_loop(self, session: SearchSession) -> None:
        token = active_budget.set(session.budget)
        retryable = False
        minimum_delay = 0
        deferred = set()
        last_failure = None
        first_goal = True
        checkpointed = deque(node for node in session.nodes.values() if node.status == "pending" and node.proposals)
        try:
            if session.lean is None and not session.stop_event.is_set():
                session.lean = LeanServerProcess(self.lean_root, service=self.lean_service,
                                                 flight_scope=session.id)
            last_save_time = time.time()
            
            while not session.stop_event.is_set() and session.status == "running":
                # Periodic save every 2 seconds so UI sees progress
                if time.time() - last_save_time > 2.0:
                    self._save_session_to_db(session)
                    last_save_time = time.time()

                session.budget.remaining()
                if checkpointed:
                    node = checkpointed.popleft()
                    if node.status != "pending" or not node.proposals:
                        continue
                else:
                    previous_goal = session.report.get("lastProviderGoal") if first_goal else None
                    node = self._select_node(session, deferred | {previous_goal}) if previous_goal else None
                    node = node or self._select_node(session, deferred)
                    first_goal = False
                if not node:
                    if last_failure:
                        raise last_failure
                    retryable = True
                    break
                
                if node.status == "verified":
                    # Old checkpoints can contain a verified node produced by an
                    # earlier auditor. Recheck it before creating a new artifact.
                    ancestor = self._statement_node(session, node)
                    audit_seconds = max(LEAN_AUDIT_SECONDS, session.lean_check_seconds)
                    audited, report = session.lean.audit(
                        node.lean_code, ancestor.lean_code, min(audit_seconds, session.budget.remaining()))
                    if audited:
                        self._publish_proof(session, node, ancestor.lean_code, report)
                        break
                    node.status = "rejected"
                    node.details = report
                    session.logs.append(_log_entry(f"Saved proof failed re-audit: {report}", "warning"))
                    continue

                if node.status == "pending":
                    handled, last_failure = self._expand_frontier(session, node, deferred, last_failure)
                    if handled:
                        continue
                    try:
                        self._expand_node(session, node)
                    except TransientProviderError as exc:
                        session.report["lastProviderGoal"] = node.id
                        # Provider-mandated backoff applies across the search, not just this goal.
                        if exc.retry_after:
                            raise
                        session.logs.append(_log_entry(f"{exc}; trying another open goal if available.", "warning"))
                        deferred.add(node.id)
                        last_failure = exc
                        continue
                    self._reward_expansion(session, node)

        except BudgetExceeded as exc:
            retryable = True
            session.status = "stopped"
            session.report["reason"] = str(exc)
            session.logs.append(_log_entry(str(exc), "warning"))
        except (PermanentProviderError, TransientProviderError) as exc:
            retryable = isinstance(exc, TransientProviderError)
            minimum_delay = getattr(exc, "retry_after", 0) or 0
            session.report["reason"] = str(exc)
            session.logs.append(_log_entry(str(exc), "error"))
            session.status = "failed" if retryable else "paused"
        except Exception as exc:
            session.logs.append(_log_entry(f"Fatal error: {exc}", "error"))
            session.status = "failed"
            if self.logger:
                self.logger.exception("Fatal error in search loop")
        finally:
            with session.control_lock:
                if self._proof_from_report(session.report) and not session.deleted:
                    # A later explanation, provider or cleanup failure cannot
                    # erase an independently checked, already saved proof.
                    session.status = "completed"
                    session.stop_event.set()
                    session.pause_requested.clear()
                if session.status == "running":
                    session.status = "failed"
                if session.stop_event.is_set() and session.status != "completed":
                    session.status = "stopped"
                if session.lean:
                    session.lean.shutdown()
                active_budget.reset(token)
                session.report["usage"] = session.budget.snapshot()
                if session.pause_requested.is_set() and not session.stop_event.is_set():
                    session.status = "pausing"
                if session.status in {"pausing", "paused"}:
                    session.report.update(costReports=session.budget.cost_reports,
                                          reportedCost=session.budget.cost_usd)
                    session.logs.append(_log_entry("Search paused and saved.", "system"))
                    session.status = "paused"
                requeue = (retryable and not session.stop_event.is_set()
                           and session.status in {"stopped", "failed"} and self._retry_attempt(session, minimum_delay))
                self._save_session_to_db(session)
                if requeue:
                    self._start_worker(session)

    def _reward_expansion(self, session, node):
        value = max((session.nodes[c].value for c in node.children), default=0.0)
        self._backpropagate(session, node.id, value)

    @staticmethod
    def _needs_tactics(node):
        return (node is not None and node.status == "pending" and node.depth > 1
                and bool(node.lean_code.strip()) and not node.proposals)

    def _find_tactic_goal(self, session, excluded):
        excluded = set(excluded)
        node = self._select_node(session, excluded)
        while node and node.status == "pending" and not self._needs_tactics(node):
            excluded.add(node.id)
            node = self._select_node(session, excluded)
        return node if self._needs_tactics(node) else None

    def _expand_frontier(self, session, first, deferred, last_failure):
        """Schedule model calls and Lean checks independently, committing on one thread."""
        saved_first = bool(first.proposals)
        if not saved_first and not self._needs_tactics(first):
            return False, last_failure
        if not saved_first and session.budget.calls_left() < 2:
            return False, last_failure
        if self._node_capacity(session) <= 0:
            return False, last_failure
        spare = provider_slots.extra_capacity(reserve_primary=not saved_first)
        second = self._find_tactic_goal(session, deferred | {first.id}) if spare and not self.queue.has_ready_waiter() else None
        saved_nodes = [node for node in session.nodes.values()
                       if node.status == "pending" and node.proposals and node.lean_code]
        if saved_first and (not first.lean_code or (not second and len(saved_nodes) < 2)):
            return False, last_failure
        if not saved_first and not second:
            return False, last_failure
        saved = deque()
        if saved_first:
            saved_nodes.remove(first)
            saved_nodes.insert(0, first)
        for node in saved_nodes:
            node.proposals = self._prepare_proposals(
                node.proposals, set(node.tried), False, session.beam_width, session.logs)
            if node.proposals:
                saved.append(node)
            else:
                self._finish_frontier_node(session, node)

        models = {}
        checks = {}
        declined = set()
        blocked_model = None
        blocked_lean = None
        deferred_retry = None
        last_save = time.monotonic()
        try:
            with ThreadPoolExecutor(max_workers=MAX_PROVIDER_CONCURRENCY, thread_name_prefix="frontier") as provider_pool, \
                    ThreadPoolExecutor(max_workers=lean_slots.capacity, thread_name_prefix="verify") as lean_pool:
                def submit_model(node, spare):
                    future = provider_pool.submit(copy_context().run, self._request_tactics, session, node, 0, spare)
                    models[future] = node

                def refill_models():
                    nonlocal blocked_model
                    if isinstance(blocked_model, ModelCallLimitExceeded) and session.budget.calls_left() > 0:
                        blocked_model = None
                    if (blocked_model or deferred_retry or session.status != "running"
                            or self.queue.has_ready_waiter()):
                        return
                    if self._node_capacity(session) <= len(checks):
                        return
                    capacity = min(provider_slots.extra_capacity(reserve_primary=False),
                                   provider_slots.snapshot()["limit"] - len(models), session.budget.calls_left())
                    avoid = deferred | declined | {node.id for node in models.values()}
                    for _ in range(capacity):
                        node = self._find_tactic_goal(session, avoid)
                        if node is None:
                            break
                        submit_model(node, True)
                        avoid.add(node.id)

                if second:
                    if not saved_first:
                        submit_model(first, False)
                    submit_model(second, True)

                while models or checks or saved:
                    running = session.status == "running" and not session.stop_event.is_set()
                    if running and not blocked_lean:
                        try:
                            session.budget.remaining()
                        except BudgetExceeded as exc:
                            blocked_lean = exc
                    for future in [job for job in checks if job.done()]:
                        node = checks.pop(future)
                        if session.stop_event.is_set():
                            continue
                        try:
                            checked = future.result()
                            if self._requeue_lean_timeout(session, checked):
                                saved.append(node)
                                continue
                            self._commit_lean_check(session, node, *checked)
                        except LeanRetryDeferred as exc:
                            # Keep this proposal on its branch for the next attempt.
                            # Other branches can use the time left in this one.
                            deferred_retry = exc
                        except BudgetExceeded as exc:
                            blocked_lean = exc
                        else:
                            if node.proposals:
                                saved.append(node)
                            else:
                                self._finish_frontier_node(session, node)

                    for future in [job for job in models if job.done()]:
                        node = models.pop(future)
                        try:
                            candidates = future.result()
                        except NoSpareSlot:
                            declined.add(node.id)
                            continue
                        except TransientProviderError as exc:
                            session.report["lastProviderGoal"] = node.id
                            if exc.retry_after:
                                if not isinstance(blocked_model, PermanentProviderError) and exc.retry_after > getattr(blocked_model, "retry_after", 0):
                                    blocked_model = exc
                            else:
                                deferred.add(node.id)
                                last_failure = exc
                                session.logs.append(_log_entry(f"{exc}; trying another open goal if available.", "warning"))
                            continue
                        except PermanentProviderError as exc:
                            blocked_model = exc
                            continue
                        except BudgetExceeded as exc:
                            blocked_model = blocked_model or exc
                            continue
                        except OpenRouterError as exc:
                            session.logs.append(_log_entry(f"Candidate generation failed: {exc}", "error"))
                            candidates = []
                        if session.stop_event.is_set():
                            continue
                        node.proposals.extend(self._prepare_proposals(
                            candidates, set(node.tried), False, session.beam_width, session.logs))
                        if node.proposals:
                            saved.append(node)
                        elif session.status == "running":
                            self._finish_frontier_node(session, node)

                    node_capacity = self._node_capacity(session)
                    if session.status == "running" and not session.stop_event.is_set() and not blocked_lean:
                        refill_models()
                        available = min(lean_slots.limit, node_capacity) - len(checks)
                        for _ in range(min(len(saved), available)):
                            node = saved.popleft()
                            checks[lean_pool.submit(self._initial_lean_check, session, node, node.proposals[0])] = node
                    wait_reason = str(blocked_lean) if blocked_lean else ""
                    if node_capacity <= 0:
                        wait_reason = "Node limit reached"
                    self._record_search_activity(session, models, checks, saved, wait_reason, deferred_retry is not None)
                    if time.monotonic() - last_save >= 2:
                        self._save_session_to_db(session)
                        last_save = time.monotonic()
                    if not models and not checks:
                        break
                    wait((*models, *checks), timeout=1, return_when=FIRST_COMPLETED)
        finally:
            session.activity = None

        if not session.stop_event.is_set():
            if isinstance(blocked_model, PermanentProviderError) or getattr(blocked_model, "retry_after", 0):
                raise blocked_model
            if blocked_lean:
                raise blocked_lean
            if saved and self._node_capacity(session) <= 0:
                raise BudgetExceeded("Node limit reached")
            if deferred_retry:
                raise deferred_retry
            if blocked_model:
                raise blocked_model
        return True, last_failure

    @staticmethod
    def _requeue_lean_timeout(session, checked):
        proposal, _, _, (result, duration) = checked
        if result[0] or result[1] != LEAN_TIMEOUT or session.stop_event.is_set():
            return False
        return SearchManager._lean_retry_duration(
            session, proposal, "check", duration, session.lean_check_seconds) is not None

    @staticmethod
    def _lean_retry_duration(session, proposal, stage, duration, limit):
        max_attempts = session.report.get("maxAttempts", 1)
        another_attempt = not max_attempts or session.report.get("attempt", 1) < max_attempts
        # A check cut short by an attempt can still use its full retry later.
        # If the attempt itself is shorter than the configured check, use the
        # attempt as its budget so this proposal cannot be deferred forever.
        if another_attempt and duration < limit < session.budget.max_seconds:
            raise LeanRetryDeferred()
        retried = proposal.setdefault("_leanRetries", [])
        if stage in retried:
            return None
        retried.append(stage)
        session.logs.append(_log_entry(f"Lean {stage} timed out after {duration:.1f}s; retry scheduled.", "warning"))
        remaining = session.budget.remaining()
        if another_attempt and remaining < min(limit, session.budget.max_seconds):
            raise LeanRetryDeferred()
        return min(limit, remaining)

    @staticmethod
    def _node_capacity(session):
        return session.budget.max_nodes - (len(session.nodes) - session.report.get("roundStartNodes", 0))

    def _finish_frontier_node(self, session, node):
        if session.stop_event.is_set() or session.pause_requested.is_set():
            return
        node.status = "expanded" if any(session.nodes[key].status not in {"failed", "rejected", "timed_out"}
                                        for key in node.children) else "failed"
        self._reward_expansion(session, node)

    @staticmethod
    def _record_search_activity(session, models, checks, saved, lean_wait_reason, lean_retry_deferred):
        queued = sum(len(node.proposals) for node in saved)
        queued += sum(max(0, len(node.proposals) - 1) for node in checks.values())
        session.activity = {"modelInFlight": len(models), "checksInFlight": len(checks), "readyLean": queued,
                            "leanWaitReason": lean_wait_reason, "leanRetryDeferred": lean_retry_deferred}

    def _tactic_request_context(self, session, node):
        # [FIX] RAG: Ищем подсказки на основе текущей цели (goal_state)
        # Используем цель как поисковый запрос
        query = node.goal_state.replace('\n', ' ').strip() or node.details
        retrieved_hints = self._retrieve_hints(query, top_k=3)

        if retrieved_hints:
            hint_names = [h.get('name', 'unknown') for h in retrieved_hints]
            session.logs.append(_log_entry(f"   [RAG] Found hints: {hint_names}", "info"))

        # Наследуем план от родителя, если его нет у текущего узла
        current_plan = node.sketch
        if not current_plan and node.parent_id:
            parent = session.nodes.get(node.parent_id)
            if parent:
                current_plan = parent.sketch

        if node.tried:
            current_plan = (current_plan or "") + "\nEarlier approaches already tried here: " + "; ".join(node.tried[-12:]) + ". Suggest different tactics."
        return retrieved_hints, current_plan

    def _request_tactics(self, session, node, index, spare, request_context=None):
        if session.pause_requested.is_set() or session.stop_event.is_set():
            return []
        retrieved_hints, current_plan = request_context or self._tactic_request_context(session, node)
        plan = current_plan or ""
        if index:
            plan += f"\nIndependent proposal {index}: " + ALTERNATIVE_TACTIC_PROMPTS[index - 1]
        elif not current_plan:
            plan = "Outline a promising proof strategy internally, then propose its first concrete Lean steps."
        token = spare_proposal.set(spare)
        try:
            routing_id = f"alphamath-{session.id}-{session.report.get('attempt', 1)}-{node.id}-{index}"
            generated = generate_next_tactic(node.goal_state or node.details, node.lean_code,
                                             hints=retrieved_hints, plan=plan, routing_id=routing_id)
            # Retry bookkeeping belongs to the verifier, not the model response.
            return [{key: item[key] for key in ("idea", "tactic") if key in item}
                    if isinstance(item, dict) else item for item in generated]
        finally:
            spare_proposal.reset(token)

    def _generate_tactics(self, session: SearchSession, node: SearchNode):
        """Yield complete proposal batches as soon as the provider returns them."""
        request_context = self._tactic_request_context(session, node)

        def propose(index):
            return self._request_tactics(session, node, index, bool(index), request_context)

        # A single open goal can use the three distinct alternative prompts. Leave
        # the remaining call budget available for any new goals these tactics open.
        extra = min(len(ALTERNATIVE_TACTIC_PROMPTS), provider_slots.extra_capacity(), session.budget.calls_left() - 1)
        if session.beam_width is not None:
            extra = min(extra, session.beam_width - 1)
        if extra <= 0 or self.queue.has_ready_waiter():
            yield propose(0)
            return

        errors = []
        usable = False
        with ThreadPoolExecutor(max_workers=extra + 1, thread_name_prefix="tactic") as pool:
            in_flight = {pool.submit(copy_context().run, propose, index): index
                         for index in range(extra + 1)}
            while in_flight:
                ready, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                batch = []
                for future in sorted(ready, key=in_flight.get):
                    del in_flight[future]
                    try:
                        batch.extend(future.result())
                    except NoSpareSlot:
                        continue
                    except (OpenRouterError, BudgetExceeded) as exc:
                        errors.append(exc)
                if batch:
                    usable = True
                    yield batch
        if not usable and errors:
            permanent = next((error for error in errors if isinstance(error, PermanentProviderError)), None)
            if permanent:
                raise permanent
            # One request may receive a cooldown while its siblings time out.
            cooldown = max(errors, key=lambda error: getattr(error, "retry_after", 0))
            raise cooldown
        if errors:
            session.logs.append(_log_entry(f"{len(errors)} proposal request(s) failed; using available tactics.", "warning"))

    @staticmethod
    def _proposals(candidates):
        """Keep the original proposal and its explanation for each distinct Lean step."""
        result = {}
        for proposal in candidates:
            tactic = proposal.get("tactic") if isinstance(proposal, dict) else proposal
            if isinstance(tactic, str) and tactic.strip():
                result.setdefault(tactic.strip(), proposal)
        return result

    @staticmethod
    def _clean_tactic(tactic):
        # Remove accidental zero-width spaces splitting identifiers in plain tactic code.
        # Leave literals, quotations and comments verbatim.
        if "\u200b" not in tactic or any(token in tactic for token in ('"', "'", "`", "«", "--", "/-")):
            return tactic
        return re.sub(r"(?<=\w)\u200b+(?=\w)", "", tactic)

    def _recover_inconclusive_checks(self, session):
        for leaf in session.nodes.values():
            if leaf.status != "rejected" or not leaf.parent_id:
                continue
            parent = session.nodes[leaf.parent_id]
            prefix = parent.lean_code + "\n"
            if not leaf.lean_code.startswith(prefix):
                continue
            tactic = "\n".join(line.removeprefix("  ") for line in leaf.lean_code[len(prefix):].splitlines())
            proposal = {"idea": leaf.name, "tactic": tactic}
            if leaf.details == LEAN_TIMEOUT:
                leaf.status = "timed_out"
                proposal["_leanRetries"] = ["check"]
                if tactic in parent.tried:
                    parent.tried.remove(tactic)
            elif leaf.details == "expected token" and self._clean_tactic(tactic) != tactic:
                proposal["tactic"] = self._clean_tactic(tactic)
            else:
                continue
            if proposal["tactic"] in parent.tried or proposal["tactic"] in self._proposals(parent.proposals):
                continue
            parent.proposals.append(proposal)
            parent.status = "pending"
            ancestor = parent
            while ancestor.parent_id:
                ancestor = session.nodes[ancestor.parent_id]
                if ancestor.status == "failed":
                    ancestor.status = "expanded"
            session.logs.append(_log_entry(f"Recovered candidate for Lean recheck: {leaf.name}", "system"))

    def _check_with_retry(self, session, node, stage, limit, check, initial=None):
        if initial is None:
            duration = min(limit, session.budget.remaining())
            result = check(duration)
        else:
            result, duration = initial
        if result[0] or result[1] != LEAN_TIMEOUT or session.stop_event.is_set():
            return result
        proposal = node.proposals[0]
        if isinstance(proposal, str):
            proposal = node.proposals[0] = {"tactic": proposal}
        retry = self._lean_retry_duration(session, proposal, stage, duration, limit)
        return result if retry is None else check(retry)

    @staticmethod
    def _initial_lean_check(session, node, proposal, is_header=False, local_result=None):
        limit = max(LEAN_AUDIT_SECONDS, session.lean_check_seconds) if is_header else session.lean_check_seconds
        tactic = proposal["tactic"]
        if is_header:
            try:
                statement = parse_lean_statement(tactic)
            except StatementValidationError as exc:
                return proposal, tactic, tactic, ((False, str(exc), ""), 0)
            source = statement.source if statement.has_imports else f"import Mathlib\n\n{statement.source}"
            check_source = source + "\n  skip"
        else:
            indented = "\n".join("  " + line for line in tactic.splitlines())
            check_source = source = f"{node.lean_code}\n{indented}"
        duration = min(limit, session.budget.remaining())
        result = local_result or session.lean.verify(check_source, timeout=duration)
        return proposal, source, check_source, (result, duration)

    def _checked_proposals(self, session, node, is_header, local_result):
        """Refill free Lean slots while retaining proposal order for commits."""
        def verify(proposal):
            return self._initial_lean_check(session, node, proposal, is_header, local_result)

        while node.proposals and not (session.pause_requested.is_set() or session.stop_event.is_set()):
            used = len(session.nodes) - session.report.get("roundStartNodes", 0)
            available = session.budget.max_nodes - used
            if available <= 0:
                raise BudgetExceeded("Node limit reached")
            batch = node.proposals[:available]
            if len(batch) == 1 or lean_slots.limit == 1:
                yield verify(batch[0])
                continue
            with ThreadPoolExecutor(max_workers=min(lean_slots.capacity, len(batch))) as workers:
                in_flight = {}
                finished = {}
                submitted = committed = 0
                while True:
                    while (submitted < len(batch) and len(in_flight) < lean_slots.limit
                           and not session.pause_requested.is_set() and not session.stop_event.is_set()):
                        in_flight[workers.submit(verify, batch[submitted])] = submitted
                        submitted += 1
                    while committed in finished:
                        yield finished.pop(committed).result()
                        committed += 1
                    if not in_flight:
                        break
                    done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                    for future in done:
                        finished[in_flight.pop(future)] = future

    def _expand_node(self, session: SearchSession, node: SearchNode, *, model_batch=None) -> None:
        session.logs.append(_log_entry(f"Expanding node: {node.name}", "info"))
        
        context_code = node.lean_code

        if model_batch is None and len(session.nodes) - session.report.get("roundStartNodes", 0) >= session.budget.max_nodes:
            raise BudgetExceeded("Node limit reached")

        # 1. Генерация: Если кода нет, создаем заголовок теоремы. Иначе - тактики.
        is_root_formalization = not context_code.strip()
        local_tactic = "solve | rfl | assumption | simp | omega | decide"
        local_code = f"{context_code}\n  {local_tactic}"
        local_result = None
        if not node.proposals and not is_root_formalization and node.depth == 1:
            result = session.lean.verify(local_code, timeout=min(session.lean_check_seconds, session.budget.remaining()))
            if result[0] and not result[2].strip():
                local_result = result

        try:
            if model_batch is not None:
                batches = iter((model_batch,))
            elif node.proposals:
                batches = iter((node.proposals,))
            elif local_result:
                batches = iter(([local_tactic],))
            elif is_root_formalization:
                if looks_like_lean_statement(node.details):
                    batches = iter(([node.details],))
                else:
                    batches = iter((formalize_problem_statement(node.details),))
            elif session.budget.max_calls == 0:
                raise BudgetExceeded("Model call limit reached")
            else:
                batches = self._generate_tactics(session, node)
            created_children = self._consume_proposal_batches(session, node, batches, is_root_formalization, local_result)
        except (BudgetExceeded, PermanentProviderError, TransientProviderError):
            raise
        except OpenRouterError as exc:
            # One malformed generation should not terminate an unattended search.
            session.logs.append(_log_entry(f"Candidate generation failed: {exc}", "error"))
            created_children = any(session.nodes[c].status not in {"failed", "rejected", "timed_out"} for c in node.children)

        if node.proposals or session.stop_event.is_set() or session.pause_requested.is_set():
            return
        node.status = "expanded" if created_children else "failed"
        if not created_children and is_root_formalization:
            session.logs.append(_log_entry("Lean did not accept a formal statement. See the check diagnostics above.", "error"))

    def _prepare_proposals(self, candidates, seen, is_header, limit, logs):
        records = []
        for tactic, proposal in self._proposals(candidates).items():
            if limit is not None and len(records) >= limit:
                break
            candidate = tactic if is_header else self._clean_tactic(tactic)
            if candidate in seen:
                continue
            if re.search(r"\b(sorry|admit)\b", candidate):
                logs.append(_log_entry("Skipped candidate containing a proof placeholder.", "warning"))
                continue
            record = dict(proposal) if isinstance(proposal, dict) else {}
            record["tactic"] = candidate
            records.append(record)
            seen.add(candidate)
        return records

    def _consume_proposal_batches(self, session, node, batches, is_header, local_result):
        created_children = any(session.nodes[c].status not in {"failed", "rejected", "timed_out"} for c in node.children)
        seen = set() if is_header or local_result else set(node.tried)
        admitted = 0
        node.proposals = []
        limit_error = None
        try:
            for candidates in batches:
                if session.stop_event.is_set():
                    break
                remaining = None if session.beam_width is None else session.beam_width - admitted
                records = self._prepare_proposals(candidates, seen, is_header, remaining, session.logs)
                node.proposals.extend(records)
                admitted += len(records)
                if limit_error is None:
                    try:
                        created_children = self._verify_proposals(session, node, is_header, local_result) or created_children
                    except BudgetExceeded as exc:
                        # Keep later provider results for the next attempt as well.
                        limit_error = exc
                if session.stop_event.is_set():
                    break
        finally:
            # Do not let running providers outlive this attempt's cost accounting.
            if hasattr(batches, "close"):
                batches.close()
        if limit_error is not None:
            raise limit_error
        return created_children

    def _verify_proposals(self, session, node, is_root_formalization, local_result):
        created_children = False
        for proposal, storage_code, verification_code, initial in self._checked_proposals(
                session, node, is_root_formalization, local_result):
            created_children = self._commit_lean_check(
                session, node, proposal, storage_code, verification_code, initial,
                is_root_formalization, local_result) or created_children
            if session.stop_event.is_set():
                break
        return created_children

    @staticmethod
    def _statement_node(session, node):
        while node.parent_id and node.parent_id != session.root_id:
            node = session.nodes[node.parent_id]
        return node

    @staticmethod
    def _proof_from_report(report):
        """Legacy status labels alone are not evidence of the current audit."""
        proof = report.get("proof")
        if not isinstance(proof, dict) or proof.get("version") != 1:
            return None
        required = ("nodeId", "statement", "leanCode", "axioms", "sha256")
        if not all(isinstance(proof.get(key), str) and proof[key] for key in required):
            return None
        try:
            statement = parse_lean_statement(proof["statement"])
        except StatementValidationError:
            return None
        if statement.source != proof["statement"] or not proof["leanCode"].startswith(statement.source + "\n"):
            return None
        if hashlib.sha256(proof["leanCode"].encode("utf-8")).hexdigest() != proof["sha256"]:
            return None
        return proof

    @staticmethod
    def _recover_explanation(report):
        # Loading a checkpoint cannot restart an optional, in-flight model call.
        if report.get("explanationStatus") == "pending":
            report["explanationStatus"] = "unavailable"

    def _proof_environment(self):
        """Record the configured pins; these are not a runtime attestation."""
        root = getattr(self, "lean_root", BASE_DIR / "Lean")
        environment = {"leanToolchain": None, "mathlibRevision": None}
        try:
            environment["leanToolchain"] = (root / "lean-toolchain").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        try:
            manifest = json.loads((root / "lake-manifest.json").read_text(encoding="utf-8"))
            environment["mathlibRevision"] = next(
                (package.get("rev") for package in manifest.get("packages", [])
                 if package.get("name") == "mathlib"), None)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return environment

    def _export_proof(self, session_id, lean_code):
        directory = os.getenv("ALPHAMATH_RESULTS_DIR")
        if not directory or not re.fullmatch(r"[a-f0-9]{32}", session_id):
            return
        path = Path(directory) / f"{session_id}.lean"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as report:
                temporary = Path(report.name)
                report.write(lean_code.encode("utf-8"))
                report.flush()
                os.fsync(report.fileno())
            temporary.replace(path)
        except OSError as exc:
            if self.logger:
                self.logger.warning("Could not export verified proof %s: %s", session_id, exc)
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _publish_proof(self, session, node, statement, axioms):
        """Durably commit the checked artifact before optional explanation work."""
        proof = dict(version=1, nodeId=node.id, statement=statement,
                     leanCode=node.lean_code, axioms=axioms,
                     sha256=hashlib.sha256(node.lean_code.encode("utf-8")).hexdigest(),
                     environment=self._proof_environment())
        with session.control_lock:
            # An audit may finish after stop/delete killed its owning session.
            if session.deleted or session.stop_event.is_set():
                return False
            session.nodes[node.id] = node
            if node.parent_id:
                parent = session.nodes[node.parent_id]
                if node.id not in parent.children:
                    parent.children.append(node.id)
                parent.status = "expanded"
            session.report.update(proof=proof, proofNode=node.id, statement=statement,
                                  axioms=axioms, explanationStatus="pending",
                                  usage=session.budget.snapshot(),
                                  costReports=session.budget.cost_reports,
                                  reportedCost=session.budget.cost_usd)
            session.report.pop("reason", None)
            session.final_answer = ""
            session.status = "completed"
            session.pause_requested.clear()
            session.stop_event.set()
            session.logs.append(_log_entry("Verified Lean proof saved. Generating an optional explanation.", "success"))
            self._save_session_to_db(session)
            self._export_proof(session.id, node.lean_code)

        try:
            explanation = explain_proof_to_human(session.problem, node.lean_code)
            if not isinstance(explanation, str) or not explanation.strip():
                raise ValueError("The model returned an empty explanation")
        except Exception as exc:
            explanation = None
            if self.logger:
                self.logger.warning("Optional proof explanation failed: %s", exc)
        with session.control_lock:
            if session.deleted:
                return False
            session.final_answer = explanation.strip() if explanation else node.lean_code
            session.report["explanationStatus"] = "ready" if explanation else "failed"
            session.report.update(usage=session.budget.snapshot(),
                                  costReports=session.budget.cost_reports,
                                  reportedCost=session.budget.cost_usd)
            if not explanation:
                session.logs.append(_log_entry("Explanation unavailable; the verified Lean proof is saved.", "warning"))
            self._save_session_to_db(session)
        return True

    def proof_artifact(self, session_id):
        """Read just the artifact metadata without loading a historical tree."""
        session = self.sessions.get(session_id)
        if session is not None:
            with session.control_lock:
                return (not session.deleted), self._proof_from_report(session.report)
        with closing(sqlite3.connect(DB_PATH)) as conn:
            row = conn.execute("SELECT metadata FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return False, None
        return True, self._proof_from_report(json.loads(row[0] or "{}"))

    def _commit_lean_check(self, session, node, proposal, storage_code, verification_code, initial,
                           is_root_formalization=False, local_result=None):
        verify_timeout = (max(LEAN_AUDIT_SECONDS, session.lean_check_seconds)
                          if is_root_formalization else session.lean_check_seconds)
        if session.stop_event.is_set():
            return False
        candidate = proposal["tactic"]
        idea = proposal.get("idea")
        label = idea.strip() if isinstance(idea, str) and idea.strip() else candidate
        success, msg, new_goal_state = self._check_with_retry(
            session, node, "check", verify_timeout,
            lambda timeout: session.lean.verify(verification_code, timeout=timeout), initial)
        if session.stop_event.is_set():
            return False

        if success and is_root_formalization and not new_goal_state.strip():
            node.proposals.pop(0)
            session.logs.append(_log_entry("Header produced no open proof goal.", "warning"))
            return False

        if success:

            is_complete = not new_goal_state.strip()
            if is_complete:
                ancestor = self._statement_node(session, node)
                audit_seconds = max(LEAN_AUDIT_SECONDS, session.lean_check_seconds)
                audited, report = self._check_with_retry(session, node, "audit", audit_seconds,
                        lambda timeout: session.lean.audit(storage_code, ancestor.lean_code, timeout))
                if not audited:
                    node.proposals.pop(0)
                    node.tried.append(candidate)
                    if report == LEAN_TIMEOUT:
                        leaf = SearchNode(id=_node_id(), parent_id=node.id, depth=node.depth + 1,
                                          name=label, details="Proof audit timed out on retry.",
                                          status="timed_out", probability=0, lean_code=storage_code)
                        session.nodes[leaf.id] = leaf
                        node.children.append(leaf.id)
                    session.logs.append(_log_entry(f"Axiom audit: {report}", "warning"))
                    return False
            child_status = "verified" if is_complete else "pending"

            score = _goal_progress(node.goal_state, new_goal_state)

            display_name = "Formal statement" if is_root_formalization else label

            child = SearchNode(
                id=_node_id(),
                parent_id=node.id,
                depth=node.depth + 1,
                name=display_name,
                details=new_goal_state if not is_complete else "Q.E.D.",
                status=child_status,
                probability=node.probability * (0.95 if is_root_formalization else 0.9),
                lean_code=storage_code,  # Сохраняем код БЕЗ skip
                goal_state=new_goal_state,
                value=score,
                sketch=node.sketch
            )
            if is_complete:
                return self._publish_proof(session, child, ancestor.lean_code, report)

            session.nodes[child.id] = child
            node.children.append(child.id)

            step_type = "Formalization" if is_root_formalization else "Tactic"
            session.logs.append(_log_entry(f"   -> {step_type} OK: {display_name[:180]}", "info"))

        else:
            # [FIX] Логируем конкретную ошибку от Lean, чтобы видеть причину в UI
            if not is_root_formalization:
                rejected = SearchNode(id=_node_id(), parent_id=node.id, depth=node.depth + 1,
                                      name=label, details=msg, status="timed_out" if msg == LEAN_TIMEOUT else "rejected", probability=0,
                                      lean_code=storage_code)
                session.nodes[rejected.id] = rejected
                node.children.append(rejected.id)
            error_preview = msg.replace('\n', ' ')[:200]
            message = "Lean retry timed out" if msg == LEAN_TIMEOUT else f"Lean rejected step: {error_preview}"
            session.logs.append(_log_entry(f"{message} · {label[:80]}", "warning"))

        node.proposals.pop(0)
        if not is_root_formalization and not local_result:
            node.tried.append(candidate)
        return success


    def _select_node(self, session: SearchSession, avoided=()) -> Optional[SearchNode]:
        node = session.nodes.get(session.root_id)
        if not node:
            return None
        skipped = set(avoided)
        while node.status == "expanded":
            children = [session.nodes[key] for key in node.children
                        if session.nodes[key].status not in {"failed", "rejected", "timed_out"}]
            available = [child for child in children if child.id not in skipped]
            if available:
                node = max(available, key=lambda child: (self._uct_value(node, child), child.value))
                continue
            if children:
                skipped.add(node.id)
            else:
                node.status = "failed"
            if node.parent_id is None:
                return None
            node = session.nodes[node.parent_id]
        return node if node.id not in skipped and node.status in {"pending", "verified"} else None

    def _uct_value(self, parent: SearchNode, child: SearchNode, c: float = 1.4) -> float:
        if child.status in {"failed", "rejected", "timed_out"}:
            return float("-inf")
        if child.visits == 0:
            return float("inf")
        exploitation = child.value
        exploration = c * math.sqrt(math.log(parent.visits + 1) / (child.visits))
        return exploitation + exploration

    def _backpropagate(self, session: SearchSession, node_id: str, value: float) -> None:
        current = session.nodes.get(node_id)
        while current:
            current.visits += 1
            current.value += (value - current.value) / current.visits
            current = session.nodes.get(current.parent_id) if current.parent_id else None

    def graph_overview(self, session_id, offset):
        """Page the append-ordered topology without loading inspector data."""
        if not 0 <= offset < 2 ** 63:
            raise ValueError("Invalid overview offset")
        session = self.sessions.get(session_id)
        if session is not None:
            # Slicing a cached list avoids walking all preceding dictionary keys per page.
            ids = session.overview_ids
            if len(ids) != len(session.nodes):
                ids = list(session.nodes)
                session.overview_ids = ids
            nodes = []
            for key in ids[offset:offset + OVERVIEW_PAGE_SIZE]:
                node = session.nodes[key]
                nodes.append(dict(id=key, parent=node.parent_id, name=node.name[:180], status=node.status))
            more = offset + len(nodes) < len(ids)
        else:
            with closing(sqlite3.connect(DB_PATH)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                if not conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
                    return None
                if conn.execute("SELECT 1 FROM graph_nodes WHERE session_id=? LIMIT 1", (session_id,)).fetchone():
                    # Checkpoints insert graph_nodes in the original dictionary order.
                    query = """SELECT id, parent, substr(name,1,180) AS name, status FROM graph_nodes
                        WHERE session_id=? ORDER BY rowid LIMIT ? OFFSET ?"""
                else:
                    query = """SELECT j.key AS id, json_extract(j.value,'$.parent_id') AS parent,
                        substr(json_extract(j.value,'$.name'),1,180) AS name, json_extract(j.value,'$.status') AS status
                        FROM sessions s, json_each(s.tree_data) j WHERE s.id=? LIMIT ? OFFSET ?"""
                rows = conn.execute(query, (session_id, OVERVIEW_PAGE_SIZE + 1, offset)).fetchall()
                more = len(rows) > OVERVIEW_PAGE_SIZE
                nodes = [dict(row) for row in rows[:OVERVIEW_PAGE_SIZE]]
        return {"nodes": nodes, "nextOffset": offset + len(nodes) if more else None}

    def graph_page(self, session, node_id=None, offset=0, compact=False):
        node = session.nodes[node_id or session.root_id]
        size = GRAPH_PAGE_SIZE
        offset = self._graph_offset(offset, len(node.children))
        def summary(item):
            return {"id": item.id, "name": item.name[:180], "status": item.status,
                    "childCount": len(item.children), "probability": item.probability}
        page = dict(root=session.root_id, parent=node.parent_id, offset=offset, pageSize=size,
                    node=summary(node), children=[summary(session.nodes[key])
                    for key in node.children[offset:offset + size]])
        if not compact:
            if node.id == session.root_id:
                page["problem"] = session.problem
            parent_code = session.nodes[node.parent_id].lean_code if node.parent_id else None
            page["node"].update(details=node.details, leanCode=node.lean_code,
                                **_inspector_step(node.name, node.lean_code, parent_code))
            page.update(sessionId=session.id, status=session.status, logs=session.logs[-40:],
                        finalAnswer=session.final_answer, proof=self._proof_from_report(session.report),
                        report={**session.report, "totalNodes": len(session.nodes)})
        return page

    def saved_graph_page(self, session_id, node_id=None, offset=0, compact=False):
        """Read a branch without hydrating a historical SearchSession in Python."""
        with closing(sqlite3.connect(DB_PATH)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            metadata = "status" if compact else "status, final_answer, metadata, graph_logs"
            row = conn.execute(f"""SELECT {metadata} FROM sessions
                                  WHERE id=?""", (session_id,)).fetchone()
            if row is None:
                return None
            root = conn.execute("""SELECT id FROM graph_nodes
                                   WHERE session_id=? AND parent IS NULL""", (session_id,)).fetchone()
            if root is None:
                # Legacy snapshots have one JSON column. Project just the requested
                # records inside SQLite; browsing them never fills the session cache.
                return self._legacy_graph_page(conn, session_id, node_id, offset, row, compact)
            fields = "id, substr(name, 1, 180) AS name, status, probability, childCount"
            detail_fields = "" if compact else ", details, leanCode, name AS fullName"
            node = conn.execute(f"""SELECT {fields}{detail_fields}, parent FROM graph_nodes
                                    WHERE session_id=? AND id=?""",
                                (session_id, node_id or root[0])).fetchone()
            if node is None:
                raise KeyError(node_id)
            node = dict(node)
            if not compact:
                parent = conn.execute("SELECT leanCode FROM graph_nodes WHERE session_id=? AND id=?",
                                      (session_id, node["parent"])).fetchone() if node["parent"] else None
                node.update(_inspector_step(node.pop("fullName"), node["leanCode"], parent[0] if parent else None))
            offset = self._graph_offset(offset, node["childCount"])
            children = conn.execute(f"""SELECT {fields} FROM graph_nodes
                WHERE session_id=? AND parent=? AND position>=? ORDER BY position LIMIT ?""",
                (session_id, node["id"], offset, GRAPH_PAGE_SIZE))
            return self._saved_page(conn, session_id, row, root[0], dict(node),
                                    [dict(child) for child in children], offset, compact)

    @staticmethod
    def _graph_offset(offset, count):
        return min(max(0, offset), max(0, (count - 1) // GRAPH_PAGE_SIZE * GRAPH_PAGE_SIZE))

    def _legacy_graph_page(self, conn, session_id, node_id, offset, row, compact):
        root = conn.execute("""SELECT j.key FROM sessions s, json_each(s.tree_data) j
            WHERE s.id=? AND json_extract(j.value,'$.parent_id') IS NULL LIMIT 1""",
            (session_id,)).fetchone()
        if root is None:
            raise KeyError(node_id)
        def record(key, details=False):
            fields = """json_extract(n,'$.id') AS id, substr(json_extract(n,'$.name'), 1, 180) AS name,
                json_extract(n,'$.status') AS status, json_extract(n,'$.probability') AS probability,
                json_array_length(n,'$.children') AS childCount"""
            if details:
                fields += ", json_extract(n,'$.parent_id') AS parent"
                if not compact:
                    fields += """, json_extract(n,'$.details') AS details, json_extract(n,'$.lean_code') AS leanCode,
                                  json_extract(n,'$.name') AS fullName"""
            result = conn.execute(f"""WITH selected(n) AS MATERIALIZED
                (SELECT json_extract(tree_data, ?) FROM sessions WHERE id=?)
                SELECT {fields} FROM selected WHERE n IS NOT NULL""",
                ('$.' + json.dumps(key), session_id)).fetchone()
            if result is None:
                raise KeyError(key)
            return dict(result)
        key = node_id or root[0]
        node = record(key, details=True)
        if not compact:
            parent_code = None
            if node["parent"]:
                path = '$.' + json.dumps(node["parent"]) + '.lean_code'
                parent_code = conn.execute("SELECT json_extract(tree_data, ?) FROM sessions WHERE id=?",
                                           (path, session_id)).fetchone()[0]
            node.update(_inspector_step(node.pop("fullName"), node["leanCode"], parent_code))
        offset = self._graph_offset(offset, node["childCount"])
        keys = conn.execute("""SELECT j.value FROM sessions s, json_each(s.tree_data, ?) j
            WHERE s.id=? LIMIT ? OFFSET ?""",
            ('$.' + json.dumps(key) + '.children', session_id, GRAPH_PAGE_SIZE, offset))
        children = [record(child[0]) for child in keys]
        page = self._saved_page(conn, session_id, row, root[0], node, children, offset, compact)
        if not compact and row["status"] == "completed" and not page["report"].get("proofNode"):
            proof = conn.execute("""SELECT j.key FROM sessions s, json_each(s.tree_data) j
                WHERE s.id=? AND json_extract(j.value,'$.status')='verified' LIMIT 1""",
                (session_id,)).fetchone()
            if proof:
                page["report"]["proofNode"] = proof[0]
        return page

    def _saved_page(self, conn, session_id, row, root, node, children, offset, compact):
        if compact:
            return dict(root=root, parent=node.pop("parent"), offset=offset, pageSize=GRAPH_PAGE_SIZE,
                        node=node, children=children)
        if row["graph_logs"] is not None:
            logs = json.loads(row["graph_logs"])
        else:
            tail = conn.execute("""SELECT j.value FROM sessions s, json_each(s.logs) j
                WHERE s.id=? ORDER BY j.key DESC LIMIT 40""", (session_id,))
            logs = [json.loads(entry[0]) for entry in tail][::-1]
        page = dict(sessionId=session_id, status="interrupted" if row["status"] in {"running", "pausing"} else row["status"],
                    root=root, parent=node.pop("parent"), offset=offset, pageSize=GRAPH_PAGE_SIZE,
                    node=node, children=children, logs=logs,
                    finalAnswer=row["final_answer"], report=json.loads(row["metadata"] or "{}"))
        if session_id not in self.sessions:
            self._recover_explanation(page["report"])
        page["proof"] = self._proof_from_report(page["report"])
        if node["id"] == root:
            page["problem"] = conn.execute("SELECT problem FROM sessions WHERE id=?", (session_id,)).fetchone()[0]
        return page

    def serialize_session(self, session: SearchSession) -> Dict[str, Any]:
        tree = self._build_tree(session, session.root_id)
        return {
            "sessionId": session.id,
            "problem": session.problem,
            "status": session.status,
            "finalAnswer": session.final_answer,
            "proof": self._proof_from_report(session.report),
            "tree": tree,
            "report": session.report,
            "logs": session.logs,
        }

    def _build_tree(self, session: SearchSession, node_id: str) -> Dict[str, Any]:
        node = session.nodes[node_id]
        return {
            "id": node.id,
            "name": node.name,
            "details": node.details,
            "status": node.status,
            "probability": node.probability,
            "goalState": node.goal_state,
            "leanCode": node.lean_code,
            "children": [self._build_tree(session, child_id) for child_id in node.children],
        }

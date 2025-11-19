import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
import math
import json
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
try:
    from sentence_transformers import SentenceTransformer
except ImportError:  # graceful fallback
    SentenceTransformer = None

BASE_DIR = Path(__file__).resolve().parents[1]

from lean_server import LeanServerProcess
from llm_prompts import (
    formalize_llm,
    generate_refinements_llm,
    generate_strategies_llm,
    score_tactic_llm,
    evaluate_goal_llm,
    repair_llm,
    summarize_llm,
)

MAX_REPAIR_ATTEMPTS = 2


def _node_id() -> str:
    return uuid.uuid4().hex


def _log_entry(message: str, entry_type: str = "info") -> Dict[str, str]:
    return {
        "id": uuid.uuid4().hex,
        "timestamp": time.strftime("%H:%M:%S"),
        "message": message,
        "type": entry_type,
    }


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


@dataclass
class SearchSession:
    id: str
    problem: str
    status: str
    logs: List[Dict[str, str]] = field(default_factory=list)
    nodes: Dict[str, SearchNode] = field(default_factory=dict)
    root_id: str = ""
    final_answer: str = ""
    lean: Optional[LeanServerProcess] = None
    beam_width: int = 3
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None


class SearchManager:
    def __init__(self, lean_root: Path, logger: Optional[Any] = None):
        self.sessions: Dict[str, SearchSession] = {}
        self.lean_root = lean_root
        self.logger = logger
        self.index_path = BASE_DIR / "backend" / "mathlib_index.json"
        self.mathlib_docs: List[Dict[str, str]] = []
        self.embedding_model: Optional[SentenceTransformer] = None
        self.embedding_matrix: Optional[np.ndarray] = None
        self._load_search_index()

    def _load_search_index(self):
        try:
            if self.index_path.exists():
                with open(self.index_path, "r", encoding="utf-8") as fh:
                    self.mathlib_docs = json.load(fh)
                corpus = [
                    f"{doc.get('name', '')} {doc.get('statement', '')}".strip()
                    for doc in self.mathlib_docs
                ]
                if corpus and SentenceTransformer:
                    self.embedding_model = SentenceTransformer(
                        "sentence-transformers/paraphrase-MiniLM-L6-v2"
                    )
                    embeddings = self.embedding_model.encode(
                        corpus, convert_to_numpy=True, normalize_embeddings=True
                    )
                    self.embedding_matrix = embeddings
                    print(f"[RAG] Loaded {len(corpus)} mathlib entries.")
                elif not SentenceTransformer:
                    print("[RAG] sentence-transformers not installed; skipping semantic index.")
            else:
                print("[RAG] mathlib_index.json not found.")
        except Exception as exc:
            print(f"[RAG] Initialization error: {exc}")

    def _retrieve_hints(self, query: str, top_k: int = 3) -> List[Dict[str, str]]:
        if not query:
            return []
        if self.embedding_model and self.embedding_matrix is not None:
            try:
                query_vec = self.embedding_model.encode(
                    [query], convert_to_numpy=True, normalize_embeddings=True
                )[0]
                scores = np.dot(self.embedding_matrix, query_vec)
                top_indices = np.argsort(scores)[::-1][:top_k]
                hints = []
                for idx in top_indices:
                    if scores[idx] > 0.2:
                        hints.append(self.mathlib_docs[idx])
                return hints
            except Exception as exc:
                print(f"[RAG] Retrieval error: {exc}")
                return []
        elif self.mathlib_docs:
            # fallback simple keyword search
            tokens = query.lower().split()
            scored = []
            for doc in self.mathlib_docs:
                text = f"{doc.get('name', '')} {doc.get('statement', '')}".lower()
                score = sum(1 for tok in tokens if tok in text)
                scored.append((score, doc))
            scored.sort(key=lambda x: x[0], reverse=True)
            return [doc for score, doc in scored[:top_k] if score > 0]
        return []

    def create_session(self, problem: str, beam_width: int = 3) -> SearchSession:
        session_id = uuid.uuid4().hex
        session = SearchSession(
            id=session_id,
            problem=problem,
            status="running",
            beam_width=beam_width,
        )
        session.lean = LeanServerProcess(self.lean_root)
        root = SearchNode(
            id=_node_id(),
            parent_id=None,
            depth=0,
            name="Problem Statement",
            details=problem,
            status="searching",
            probability=1.0,
        )
        session.nodes[root.id] = root
        session.root_id = root.id
        session.logs.append(_log_entry(f"Session {session_id} started.", "system"))
        if self.logger:
            self.logger.info("[%s] Session created: %s", session_id, problem[:80])
        self.sessions[session_id] = session

        worker = threading.Thread(target=self._search_loop, args=(session,), daemon=True)
        session.thread = worker
        worker.start()
        return session

    def get_session(self, session_id: str) -> Optional[SearchSession]:
        return self.sessions.get(session_id)

    def stop_session(self, session_id: str) -> bool:
        session = self.sessions.get(session_id)
        if not session:
            return False
        session.stop_event.set()
        session.status = "stopped"
        session.logs.append(_log_entry("Session stopped by user.", "system"))
        if session.lean:
            session.lean.shutdown()
        return True

    def _search_loop(self, session: SearchSession) -> None:
        try:
            while not session.stop_event.is_set() and session.status == "running":
                node = self._select_node(session)
                if not node:
                    break
                if node.status in {"verified", "failed"}:
                    continue
                if node.depth == 0:
                    self._expand_strategies(session, node)
                    self._backpropagate(session, node.id, 0.0)
                elif node.depth == 1:
                    self._expand_refinements(session, node)
                    self._backpropagate(session, node.id, 0.0)
                else:
                    value, solved = self._formalize_and_verify(session, node)
                    self._backpropagate(session, node.id, value)
                    if solved:
                        break
        except Exception as exc:
            session.logs.append(_log_entry(f"Fatal error: {exc}", "error"))
            session.status = "failed"
        finally:
            if session.status == "running":
                session.status = "failed" if not session.final_answer else "completed"
            if session.lean:
                session.lean.shutdown()

    def _expand_strategies(self, session: SearchSession, node: SearchNode) -> None:
        session.logs.append(_log_entry("Phase 1: Generating strategies...", "system"))
        if self.logger:
            self.logger.info("[%s] Generating strategies", session.id)
        try:
            strategies = generate_strategies_llm(session.problem)
        except Exception as exc:
            session.logs.append(_log_entry(f"Strategy generation failed: {exc}", "error"))
            if self.logger:
                self.logger.error("[%s] Strategy generation failed: %s", session.id, exc)
            node.status = "failed"
            return

        if not strategies:
            node.status = "failed"
            session.logs.append(_log_entry("No strategies returned.", "error"))
            return

        sorted_strats = sorted(
            strategies, key=lambda s: float(s.get("probability", 0)), reverse=True
        )
        for strat in sorted_strats[: session.beam_width]:
            child = SearchNode(
                id=_node_id(),
                parent_id=node.id,
                depth=1,
                name=strat.get("strategyName") or strat.get("name") or "Strategy",
                details=strat.get("description", ""),
                status="pending",
                probability=float(strat.get("probability", 0)),
            )
            session.nodes[child.id] = child
            node.children.append(child.id)
        node.status = "partial"

    def _expand_refinements(self, session: SearchSession, node: SearchNode) -> None:
        session.logs.append(_log_entry(f"Expanding strategy: {node.name}", "info"))
        context = node.details
        hints = self._retrieve_hints(f"{session.problem} {node.details}")
        if hints:
            session.logs.append(
                _log_entry(
                    f"RAG hints: {', '.join(h['name'] for h in hints if h.get('name'))}", "system"
                )
            )
        try:
            refinements = generate_refinements_llm(
                session.problem,
                node.details,
                context=context,
                hints=hints,
            )
        except Exception as exc:
            session.logs.append(_log_entry(f"Refinement failed: {exc}", "error"))
            node.status = "failed"
            if self.logger:
                self.logger.error("[%s] Refinement failed: %s", session.id, exc)
            return

        if not refinements:
            node.status = "failed"
            session.logs.append(_log_entry("No refinements returned.", "error"))
            return

        sorted_refs = sorted(refinements, key=lambda r: float(r.get("probability", 0)), reverse=True)
        for ref in sorted_refs[: session.beam_width]:
            child = SearchNode(
                id=_node_id(),
                parent_id=node.id,
                depth=node.depth + 1,
                name=ref.get("name") or ref.get("stepName") or "Sub-goal",
                details=ref.get("details", ""),
                status="pending",
                probability=float(ref.get("probability", 0)),
            )
            session.nodes[child.id] = child
            node.children.append(child.id)
        node.status = "partial"

    def _formalize_and_verify(self, session: SearchSession, node: SearchNode) -> bool:
        session.logs.append(_log_entry(f"Formalizing tactic: {node.name}", "info"))
        if self.logger:
            self.logger.info("[%s] Formalizing %s", session.id, node.name)
        parent = session.nodes.get(node.parent_id) if node.parent_id else None
        context = "\n\n".join(
            filter(
                None,
                [
                    parent.details if parent else "",
                    parent.goal_state if parent else "",
                    parent.lean_code if parent else "",
                    node.details,
                ],
            )
        )
        try:
            formal = formalize_llm(session.problem, node.details or node.name, context=context)
        except Exception as exc:
            session.logs.append(_log_entry(f"Formalization failed: {exc}", "error"))
            node.status = "failed"
            return False

        lean_code = (formal.get("code") or "").strip()
        if not lean_code or "sorry" in lean_code.lower():
            node.status = "failed"
            session.logs.append(_log_entry(f"Formalization invalid for {node.name}.", "error"))
            return 0.0, False

        accumulated_code = "\n\n".join(filter(None, [parent.lean_code if parent else "", lean_code]))
        critic_score = score_tactic_llm(
            session.problem,
            parent.goal_state if parent else node.goal_state,
            lean_code or node.details or node.name,
        )
        node.probability = critic_score

        verification = self._verify_with_repairs(
            session, node, accumulated_code, lean_code, parent.goal_state if parent else ""
        )

        if verification:
            node.status = "verified"
            node.lean_code = accumulated_code
            node.goal_state = verification["goal_state"]
            session.final_answer = verification["final_answer"]
            session.logs.append(_log_entry("Proof successfully constructed!", "success"))
            session.status = "completed"
            node.state_value = 1.0
            combined = 0.3 * critic_score + 0.7 * node.state_value
            return combined, True
        else:
            node.status = "failed"
            node.state_value = evaluate_goal_llm(session.problem, node.goal_state)
            combined = 0.3 * critic_score + 0.7 * node.state_value
            return combined, False

    def _verify_with_repairs(
        self,
        session: SearchSession,
        node: SearchNode,
        accumulated_code: str,
        new_snippet: str,
        goal_state: str,
    ) -> Optional[Dict[str, str]]:
        lean = session.lean
        if not lean:
            session.logs.append(_log_entry("Lean server unavailable.", "error"))
            return None

        snippet = accumulated_code
        success, diagnostics, goal = lean.verify(snippet)
        node.goal_state = goal or goal_state
        if success:
            final_answer = summarize_llm(session.problem, node.details or node.name, snippet)
            return {"goal_state": node.goal_state, "final_answer": final_answer.strip()}

        session.logs.append(_log_entry(f"Lean error for {node.name}: {diagnostics}", "error"))
        repair_attempt = 0
        lean_context = node.details or node.name

        while repair_attempt < MAX_REPAIR_ATTEMPTS and not session.stop_event.is_set():
            repair_attempt += 1
            session.logs.append(
                _log_entry(f"Repair attempt {repair_attempt} for {node.name}", "system")
            )
            try:
                repaired = repair_llm(
                    session.problem,
                    node.details or node.name,
                    new_snippet,
                    diagnostics,
                    context=lean_context,
                    goal_state=node.goal_state,
                )
            except Exception as exc:
                session.logs.append(_log_entry(f"Repair request failed: {exc}", "error"))
                return None
            new_code = (repaired.get("code") or "").strip()
            if not new_code or "sorry" in new_code.lower():
                session.logs.append(_log_entry("Repair produced invalid code.", "error"))
                return None
            snippet = "\n\n".join(
                filter(None, [accumulated_code.replace(new_snippet, "").strip(), new_code])
            )
            new_snippet = new_code
            success, diagnostics, goal = lean.verify(snippet)
            node.goal_state = goal or node.goal_state
            if success:
                final_answer = summarize_llm(session.problem, node.details or node.name, snippet)
                return {"goal_state": node.goal_state, "final_answer": final_answer.strip()}
            session.logs.append(_log_entry(f"Lean error persists: {diagnostics}", "error"))
        return None

    def _select_node(self, session: SearchSession) -> Optional[SearchNode]:
        root = session.nodes.get(session.root_id)
        if not root:
            return None
        node = root
        while node.children:
            children = [session.nodes[cid] for cid in node.children]
            node = max(children, key=lambda child: self._uct_value(node, child))
            if node.visits == 0 or not node.children:
                break
        return node

    def _uct_value(self, parent: SearchNode, child: SearchNode, c: float = 1.4) -> float:
        if child.status == "failed":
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

    def serialize_session(self, session: SearchSession) -> Dict[str, Any]:
        tree = self._build_tree(session, session.root_id)
        return {
            "sessionId": session.id,
            "status": session.status,
            "finalAnswer": session.final_answer,
            "tree": tree,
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

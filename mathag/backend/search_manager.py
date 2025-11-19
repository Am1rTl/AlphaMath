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
    generate_next_tactic,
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
                
                if node.status == "verified":
                    # Already solved, maybe look for better proof or just stop?
                    # For now, if we found a solution, we might want to stop or keep searching.
                    # The user said "If verified -> Victory".
                    session.status = "completed"
                    session.final_answer = node.lean_code
                    session.logs.append(_log_entry("Proof successfully constructed!", "success"))
                    break
                
                if node.status == "failed":
                    # Should not happen often with UCT unless all children failed
                    continue

                if node.status == "pending":
                    self._expand_node(session, node)
                    # Backpropagate initial value (e.g. heuristic score of best child or average)
                    # For simplicity, let's backpropagate the max probability of children
                    if node.children:
                        best_child_val = max([session.nodes[c].probability for c in node.children], default=0.0)
                        self._backpropagate(session, node.id, best_child_val)
                    else:
                        self._backpropagate(session, node.id, 0.0)

        except Exception as exc:
            session.logs.append(_log_entry(f"Fatal error: {exc}", "error"))
            session.status = "failed"
            if self.logger:
                self.logger.exception("Fatal error in search loop")
        finally:
            if session.status == "running":
                session.status = "failed" if not session.final_answer else "completed"
            if session.lean:
                session.lean.shutdown()

    def _expand_node(self, session: SearchSession, node: SearchNode) -> None:
        session.logs.append(_log_entry(f"Expanding node: {node.name}", "info"))
        
        # 1. Get current goal state (if root, it's the problem)
        current_goal = node.goal_state
        if not current_goal and node.depth == 0:
             # Initial state: we need to get the goal from Lean for the problem statement?
             # Or just assume the problem statement IS the goal description?
             # Usually we need to 'start' the proof to get the goal.
             # Let's assume for root, we might need to just use the problem text or 
             # if we have a 'header' code.
             # For now, let's use the node details as the goal description if goal_state is empty.
             current_goal = node.details

        # 2. Generate tactics
        history = node.lean_code
        try:
            tactics = generate_next_tactic(current_goal, history)
        except Exception as exc:
            session.logs.append(_log_entry(f"Tactic generation failed: {exc}", "error"))
            node.status = "failed"
            return

        if not tactics:
            node.status = "failed"
            return

        # 3. Verify each tactic
        valid_children = 0
        for tactic in tactics:
            # Clean up tactic
            tactic = tactic.strip()
            if not tactic:
                continue
            
            new_code = f"{history}\n{tactic}".strip()
            success, msg, new_goal_state = session.lean.verify(new_code)
            
            if success:
                # Create child node
                child_status = "verified" if not new_goal_state.strip() else "pending"
                
                # Score the tactic/state
                # We can use score_tactic_llm or evaluate_goal_llm
                # Let's use evaluate_goal_llm for the new state
                score = 0.5
                if child_status == "verified":
                    score = 1.0
                else:
                    score = evaluate_goal_llm(session.problem, new_goal_state)

                child = SearchNode(
                    id=_node_id(),
                    parent_id=node.id,
                    depth=node.depth + 1,
                    name=tactic[:20] + "...",
                    details=tactic,
                    status=child_status,
                    probability=score,
                    lean_code=new_code,
                    goal_state=new_goal_state,
                    value=score # Initial value
                )
                session.nodes[child.id] = child
                node.children.append(child.id)
                valid_children += 1
                
                if child_status == "verified":
                    session.logs.append(_log_entry(f"Verified step: {tactic}", "success"))
            else:
                # Tactic failed to apply
                pass
        
        if valid_children > 0:
            node.status = "expanded"
        else:
            node.status = "failed"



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

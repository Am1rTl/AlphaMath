import threading
import time
import uuid
import sqlite3
import json
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
import math
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

try:
    from sentence_transformers import SentenceTransformer
except ImportError:
    SentenceTransformer = None

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "mathag.db"

from lean_server import LeanServerProcess
from llm_prompts import (
    formalize_llm,
    generate_refinements_llm,
    generate_strategies_llm,
    generate_next_tactic,
    formalize_problem_statement,
    score_tactic_llm,
    evaluate_goal_llm,
    repair_llm,
    summarize_llm,
    explain_proof_to_human,
    generate_proof_plan,
    select_premises_llm,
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
    sketch: str = ""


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
    created_at: float = field(default_factory=time.time)


class SearchManager:
    def __init__(self, lean_root: Path, logger: Optional[Any] = None):
        self.sessions: Dict[str, SearchSession] = {}
        self.lean_root = lean_root
        self.logger = logger
        self.index_path = BASE_DIR / "backend" / "mathlib_index.json"
        self.mathlib_docs: List[Dict[str, str]] = []
        self.embedding_model: Optional[SentenceTransformer] = None
        self.embedding_matrix: Optional[np.ndarray] = None
        
        self._init_db()
        self._load_search_index()

    def _init_db(self):
        """Initialize SQLite database for session persistence"""
        with sqlite3.connect(DB_PATH) as conn:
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
            conn.commit()

    def _save_session_to_db(self, session: SearchSession):
        """Save session state to database"""
        # Serialize nodes as flat dictionary for reliable restoration
        nodes_dump = {nid: asdict(n) for nid, n in session.nodes.items()}
        
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO sessions (id, problem, status, final_answer, tree_data, logs, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                session.id, 
                session.problem, 
                session.status, 
                session.final_answer,
                json.dumps(nodes_dump),
                json.dumps(session.logs),
                session.created_at
            ))
            conn.commit()

    def _load_session_from_db(self, session_id: str) -> Optional[SearchSession]:
        """Load session from database"""
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                "SELECT id, problem, status, final_answer, tree_data, logs, created_at FROM sessions WHERE id = ?",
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
            created_at=row[6]
        )
        
        # If session was running when server restarted, mark as interrupted
        if session.status == "running":
            session.status = "interrupted"
             
        self.sessions[session.id] = session
        return session

    def get_all_sessions_summary(self) -> List[Dict[str, Any]]:
        """Get list of all sessions for sidebar history"""
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                "SELECT id, problem, status, created_at FROM sessions ORDER BY created_at DESC"
            )
            return [
                {
                    "id": r[0], 
                    "problem": r[1][:50] + "..." if len(r[1]) > 50 else r[1], 
                    "status": r[2],
                    "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(r[3]))
                } 
                for r in cursor.fetchall()
            ]

    def delete_session(self, session_id: str) -> bool:
        """Delete a session from DB and memory"""
        # 1. Удаляем из памяти, если она активна
        if session_id in self.sessions:
            # Если поток еще бежит, можно попробовать остановить (опционально)
            session = self.sessions[session_id]
            session.stop_event.set()
            del self.sessions[session_id]

        # 2. Удаляем из базы данных
        try:
            with sqlite3.connect(DB_PATH) as conn:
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

                if SentenceTransformer:
                    # Путь к кэшу рядом с индексом
                    cache_file = self.index_path.with_suffix('.npy') 
                    
                    # Загружаем саму модель (это быстро, если она скачана)
                    self.embedding_model = SentenceTransformer(
                        "sentence-transformers/all-mpnet-base-v2"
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

    def _retrieve_hints(self, query: str, goal_state: str = "", problem_context: str = "", top_k: int = 3) -> List[Dict[str, str]]:
        if not query:
            return []
            
        # 1. ЭТАП RETRIEVAL (Векторный поиск)
        # Ищем с запасом (например, топ-20), чтобы захватить неочевидные связи
        initial_candidates = []
        retrieve_k = 20 
        
        if self.embedding_model and self.embedding_matrix is not None:
            try:
                query_vec = self.embedding_model.encode(
                    [query], convert_to_numpy=True, normalize_embeddings=True
                )[0]
                scores = np.dot(self.embedding_matrix, query_vec)
                top_indices = np.argsort(scores)[::-1][:retrieve_k]
                
                for idx in top_indices:
                    # Фильтруем совсем мусор
                    if scores[idx] > 0.15:
                        initial_candidates.append(self.mathlib_docs[idx])
            except Exception as exc:
                print(f"[RAG] Retrieval error: {exc}")
        
        # Если векторов нет, используем старый текстовый поиск как фоллбэк
        if not initial_candidates:
            # Fallback: simple keyword search
            tokens = query.lower().split()
            scored = []
            for doc in self.mathlib_docs:
                text = f"{doc.get('name', '')} {doc.get('statement', '')}".lower()
                score = sum(1 for tok in tokens if tok in text)
                scored.append((score, doc))
            scored.sort(key=lambda x: x[0], reverse=True)
            initial_candidates = [doc for score, doc in scored[:20] if score > 0]

        # 2. ЭТАП PREMISE SELECTION (Умный отбор через LLM)
        # Если у нас есть кандидаты и контекст (цель), просим LLM выбрать лучших
        if initial_candidates and goal_state:
            try:
                # Передаем задачу и цель, чтобы модель поняла контекст
                final_hints = select_premises_llm(problem_context, goal_state, initial_candidates)
                # Если LLM ничего не выбрала (бывает), берем топ-3 по векторам
                return final_hints[:top_k] if final_hints else initial_candidates[:top_k]
            except Exception as e:
                print(f"[RAG] LLM Selection failed: {e}")
                return initial_candidates[:top_k]
        
        return initial_candidates[:top_k]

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

        worker = threading.Thread(target=self._search_loop, args=(session,), daemon=True)
        session.thread = worker
        worker.start()
        return session

    def get_session(self, session_id: str) -> Optional[SearchSession]:
        # Check active sessions in memory first
        if session_id in self.sessions:
            return self.sessions[session_id]
        
        # If not in memory, try loading from database
        return self._load_session_from_db(session_id)

    def stop_session(self, session_id: str) -> bool:
        session = self.sessions.get(session_id)
        if not session:
            return False
        session.stop_event.set()
        session.status = "stopped"
        session.logs.append(_log_entry("Session stopped by user.", "system"))
        if session.lean:
            session.lean.shutdown()
        
        self._save_session_to_db(session)
        return True

    def _search_loop(self, session: SearchSession) -> None:
        try:
            last_save_time = time.time()
            
            while not session.stop_event.is_set() and session.status == "running":
                # Periodic save every 2 seconds so UI sees progress
                if time.time() - last_save_time > 2.0:
                    self._save_session_to_db(session)
                    last_save_time = time.time()

                node = self._select_node(session)
                if not node:
                    break
                
                if node.status == "verified":
                    # [MODIFIED] Проверка на "чистоту" победы
                    # Если доказательство содержит sorry/admit, мы НЕ считаем это успехом.
                    # Мы просто оставляем этот узел в дереве (как тупик) и ищем дальше.
                    if "sorry" in node.lean_code or "admit" in node.lean_code:
                        session.logs.append(_log_entry("Found proof with 'sorry' - treating as partial/failed path.", "warning"))
                        # Не прерываем цикл (break), пусть ищет честное доказательство
                    else:
                        # Настоящая победа
                        session.status = "completed"
                        if not session.final_answer:
                            session.final_answer = node.lean_code
                        session.logs.append(_log_entry("Proof successfully constructed!", "success"))
                        # Save before breaking
                        self._save_session_to_db(session)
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
            
            # Final save on completion
            self._save_session_to_db(session)

    def _expand_node(self, session: SearchSession, node: SearchNode) -> None:
        session.logs.append(_log_entry(f"Expanding node: {node.name}", "info"))
        
        context_code = node.lean_code
        is_root_formalization = False

        # 1. Генерация: Если кода нет, создаем заголовок теоремы. Иначе - тактики.
        if not context_code.strip():
            is_root_formalization = True
            try:
                candidates = formalize_problem_statement(node.details)
            except Exception as exc:
                session.logs.append(_log_entry(f"Formalization failed: {exc}", "error"))
                node.status = "failed"
                return
        else:
            try:
                # [FIX] RAG: Ищем подсказки на основе текущей цели (goal_state)
                # Используем цель как поисковый запрос
                query = node.goal_state.replace('\n', ' ').strip() or node.details
                retrieved_hints = self._retrieve_hints(
                    query, 
                    goal_state=node.goal_state, 
                    problem_context=session.problem,
                    top_k=3
                )
                
                if retrieved_hints:
                    hint_names = [h.get('name', 'unknown') for h in retrieved_hints]
                    session.logs.append(_log_entry(f"   [RAG] Found hints: {hint_names}", "info"))

                # Наследуем план от родителя, если его нет у текущего узла
                current_plan = node.sketch
                if not current_plan and node.parent_id:
                    parent = session.nodes.get(node.parent_id)
                    if parent:
                        current_plan = parent.sketch

                # Если плана всё еще нет (это значит, мы только что формализовали теорему и это первый шаг доказательства),
                # давайте сгенерируем его сейчас!
                if not current_plan:
                    session.logs.append(_log_entry("Generating high-level proof sketch...", "system"))
                    try:
                        current_plan = generate_proof_plan(session.problem, context_code)
                        node.sketch = current_plan # Сохраняем в текущий узел
                        session.logs.append(_log_entry(f"Proof Sketch: {current_plan[:100]}...", "info"))
                    except Exception as e:
                        session.logs.append(_log_entry(f"Sketch generation failed: {e}", "warning"))

                # Передаем найденные подсказки в LLM
                candidates = generate_next_tactic(
                    node.goal_state or node.details, 
                    context_code,
                    hints=retrieved_hints,
                    plan=current_plan
                )
            except Exception as exc:
                session.logs.append(_log_entry(f"Tactic generation failed: {exc}", "error"))
                node.status = "failed"
                return

        if not candidates:
            session.logs.append(_log_entry("No candidates generated by LLM.", "warning"))
            node.status = "failed"
            return

        # 2. Проверка кандидатов
        created_children = False
        for candidate in candidates:
            candidate = candidate.strip()
            if not candidate:
                continue
            
            # Определяем, является ли тактика "читерской"
            is_cheating = "sorry" in candidate or "admit" in candidate
            
            # [FIX] Добавляем 'skip', чтобы Lean не падал с ошибкой "unexpected end of input"
            # если код заканчивается на ':= by'.
            if is_root_formalization:
                # Код для проверки (с фиктивной тактикой)
                verification_code = f"import Mathlib\n\n{candidate}\n  skip"
                # Код для сохранения (чистый, чтобы дальше продолжать доказательство)
                storage_code = f"import Mathlib\n\n{candidate}"
            else:
                verification_code = f"{context_code}\n{candidate}".strip()
                storage_code = verification_code

            # [FIX] Увеличиваем таймаут до 60 секунд для импорта Mathlib
            verify_timeout = 90.0 if is_root_formalization else 60.0
            
            # Проверяем verification_code, но сохраняем storage_code
            success, msg, new_goal_state = session.lean.verify(verification_code, timeout=verify_timeout)
            
            if success:
                created_children = True
                
                # Если мы использовали 'skip', цель не закрыта, даже если Lean так не считает
                # (хотя skip не закрывает цели, но на всякий случай)
                is_complete = not new_goal_state.strip()
                
                # Если это начало доказательства, оно точно не закончено
                if is_root_formalization:
                    is_complete = False

                child_status = "verified" if is_complete else "pending"
                
                score = 1.0 if is_root_formalization else evaluate_goal_llm(session.problem, new_goal_state)
                if is_complete: 
                    score = 1.0
                
                # [NEW] ШТРАФ ЗА SORRY
                # Если доказано через sorry, ставим почти ноль.
                # Это сигнал для MCTS: "Сюда не ходи, тут плохо".
                if is_cheating:
                    score = 0.01
                    # Технически Lean доволен, но мы помечаем это как предупреждение
                    session.logs.append(_log_entry(f"   -> Tactic uses 'sorry/admit' - applying penalty score", "warning"))

                # Обрезаем длинные названия для UI
                display_name = candidate[:40] + "..." if len(candidate) > 40 else candidate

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
                session.nodes[child.id] = child
                node.children.append(child.id)
                
                step_type = "Formalization" if is_root_formalization else "Tactic"
                session.logs.append(_log_entry(f"   -> {step_type} OK: {display_name}", "info"))
                
                # [FIX] Не останавливаемся, если это "читерская" победа
                if is_complete and not is_cheating:
                    session.logs.append(_log_entry(f"Verified proof path found!", "success"))
                    session.logs.append(_log_entry(f"Generating human-readable explanation...", "system"))
                    
                    # [NEW] Генерируем красивый ответ с объяснением
                    try:
                        # Передаем исходную задачу (session.problem) и код (child.lean_code)
                        final_text = explain_proof_to_human(session.problem, child.lean_code)
                        session.final_answer = final_text
                    except Exception as e:
                        # Если вдруг сломалось, отдаем хотя бы код
                        if self.logger:
                            self.logger.error(f"Explanation failed: {e}")
                        session.final_answer = child.lean_code
                    
                    # Мгновенная остановка
                    session.status = "completed"
                    session.stop_event.set()
                    return
            else:
                # [FIX] Логируем конкретную ошибку от Lean, чтобы видеть причину в UI
                error_preview = msg.replace('\n', ' ')[:200]
                session.logs.append(_log_entry(f"   -> Compile fail: {error_preview}", "warning"))

        # 3. Обновляем статус родителя
        if created_children:
            node.status = "expanded"
        else:
            node.status = "failed"
            if is_root_formalization:
                session.logs.append(_log_entry("All formalization attempts failed. Check 'Compile fail' logs above.", "error"))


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
            "problem": session.problem,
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

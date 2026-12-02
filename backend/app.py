from dataclasses import asdict
import httpx
import argparse
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request
from dotenv import load_dotenv
from web_security import configure_web_access

from llm_prompts import generate_refinements_llm, generate_strategies_llm
from openrouter_client import (
    REASONING_EFFORTS, SERVICE_TIERS, PermanentProviderError, TransientProviderError,
    available_models, default_model,
)
from generation_limits import provider_slots
from lean_limits import lean_slots
from research import BudgetExceeded, SearchBudget, active_budget
from llm_prompts import formalize_problem_statement
from search_manager import SearchManager
from search_queue import MAX_MODEL_CALLS_PER_ATTEMPT, MAX_OUTPUT_TOKENS_PER_REQUEST
from lean_statement import StatementValidationError, looks_like_lean_statement, parse_lean_statement

load_dotenv()

parser = argparse.ArgumentParser()
parser.add_argument(
    "-d",
    "--debug-log",
    action="store_true",
    help="Enable detailed agent logging.",
)
parser.add_argument(
    "-p",
    "--print-output",
    action="store_true",
    help="Print all LLM input/output to stdout.",
)
parser.add_argument("--prepare-lean", action="store_true", help="Fetch and build Mathlib before serving")
args, _ = parser.parse_known_args()

if args.print_output:
    os.environ["PRINT_LLM_OUTPUT"] = "1"

logging.basicConfig(level=logging.INFO if args.debug_log else logging.WARNING)
logger = logging.getLogger("mathag.agent")
logger.setLevel(logging.INFO if args.debug_log else logging.WARNING)

BASE_DIR = Path(__file__).resolve().parents[1]
LEAN_ROOT = BASE_DIR / "Lean"
KOBLITZ_TARGET = (BASE_DIR / "research/koblitz/statement.lean.in").read_text(encoding="utf-8").strip()

# --- ЛОГИКА АВТОМАТИЧЕСКОЙ НАСТРОЙКИ LEAN (ИСПРАВЛЕНАЯ) ---
def ensure_lean_environment():
    """
    Гарантирует наличие проекта Lean и собранной Mathlib.
    """
    logger.info("Checking Lean environment...")
    
    def run_cmd(cmd, cwd, desc):
        try:
            logger.info(f"Running: {' '.join(cmd)}")
            subprocess.run(cmd, check=True, cwd=cwd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            logger.info(f"SUCCESS: {desc}")
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to {desc}: {e}")
            error_msg = e.stderr.decode('utf-8', errors='ignore') if e.stderr else str(e)
            print(f"WARNING: Lean setup failed ({desc}).\nCommand: {' '.join(cmd)}\nError: {error_msg}")
        except FileNotFoundError:
            logger.error("Lake/Lean not found in PATH.")
            print("WARNING: 'lake' executable not found. Is Lean 4 installed?")

    # 1. Создаем проект, если папки нет или она пуста
    # Используем 'math_project' как имя пакета, чтобы избежать ошибки 'reserved package name'
    if not LEAN_ROOT.exists():
        logger.info("Lean folder not found. Initializing new project 'math_project' in Lean folder...")
        LEAN_ROOT.mkdir(parents=True, exist_ok=True)
        run_cmd(["lake", "init", "math_project", "math"], cwd=LEAN_ROOT, desc="init lean project")
    
    # Если папка есть, но нет файла конфигурации (возможно, прошлая инициализация упала)
    if LEAN_ROOT.exists() and not (LEAN_ROOT / "lakefile.lean").exists() and not (LEAN_ROOT / "lakefile.toml").exists():
         logger.info("Lean folder exists but is empty/broken. Re-initializing...")
         run_cmd(["lake", "init", "math_project", "math"], cwd=LEAN_ROOT, desc="init lean project")

    # Проверяем, создался ли файл конфигурации
    if not (LEAN_ROOT / "lakefile.lean").exists() and not (LEAN_ROOT / "lakefile.toml").exists():
        logger.warning("Lean setup apparently failed (no lakefile found). Skipping build step.")
        return

    # 2. Проверяем Mathlib
    # Проверяем наличие СБОРКИ (Mathlib.olean).
    mathlib_build_marker = LEAN_ROOT / ".lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean"
    mathlib_pkg_dir = LEAN_ROOT / ".lake" / "packages" / "mathlib"

    if not mathlib_build_marker.exists():
        logger.info("Mathlib build artifacts not found. Starting setup process...")
        
        # Скачиваем кэш (это быстрее, чем компилировать Mathlib с нуля)
        # Lake создаст папку packages автоматически при вызове cache get
        logger.info("Fetching Mathlib cache...")
        run_cmd(["lake", "exe", "cache", "get"], cwd=LEAN_ROOT, desc="fetch mathlib cache")
        
        # Собираем проект
        logger.info("Building project (this ensures library paths are generated)...")
        run_cmd(["lake", "build"], cwd=LEAN_ROOT, desc="build project")
        
    else:
        logger.info("Lean environment appears ready (Mathlib built).")

# Запуск проверки при старте
# --------------------------------------------

app = Flask(__name__, static_folder="../static", template_folder="../templates")
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
configure_web_access(app)

search_manager = SearchManager(LEAN_ROOT, logger=logger)


search_manager.recover()


@app.get("/settings")
def settings_page():
    session_id = request.args.get("session", "")
    return render_template("settings.html", session_id=session_id if re.fullmatch(r"[a-f0-9]{32}", session_id) else None,
                           settings=asdict(search_manager.settings),
                           counts=search_manager.queue.counts(), lean=lean_slots.snapshot(),
                           provider=provider_slots.snapshot(), lean_execution=search_manager.lean_service.snapshot())


@app.route("/api/settings", methods=["GET", "PUT"])
def settings_api():
    if request.method == "PUT":
        try:
            search_manager.update_settings(request.get_json())
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 422
    return jsonify({"settings": asdict(search_manager.settings), "queue": search_manager.queue.counts(),
                    "lean": lean_slots.snapshot(), "provider": provider_slots.snapshot(),
                    "leanExecution": search_manager.lean_service.snapshot()})


@app.route("/api/health", methods=["GET"])
def health() -> Any:
    api_key_configured = bool(os.getenv("OPENROUTER_API_KEY"))
    lean_exists = LEAN_ROOT.exists()
    return jsonify({"status": "ok", "openrouter": api_key_configured, "lean": lean_exists})


@app.route("/", methods=["GET"])
def index() -> Any:
    return render_template("index.html", model=default_model(), reasoning_efforts=REASONING_EFFORTS,
                           service_tiers=SERVICE_TIERS, active_search=search_manager.current_search(),
                           max_concurrent=search_manager.settings.maxConcurrent)


@app.get("/api/models")
def models():
    try:
        return jsonify({"models": available_models()})
    except (ValueError, KeyError, httpx.HTTPError):
        return jsonify({"error": "Provider model list unavailable. Enter a model ID manually."}), 503


def valid_model(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and not any(c.isspace() for c in value) and value.isprintable()


def generation_options(data):
    options = {}
    for key, name, choices in [("reasoningEffort", "reasoning_effort", REASONING_EFFORTS),
                               ("serviceTier", "service_tier", SERVICE_TIERS)]:
        if key in data:
            value = data[key]
            if not isinstance(value, str) or (value and value not in choices):
                raise ValueError(f"Invalid {key}. Allowed values: {', '.join(choices)} or empty.")
            options[name] = value
    return options


@app.route("/api/session", methods=["POST"])
def create_session():
    data = request.get_json() or {}
    if not isinstance(data, dict) or not isinstance(data.get("problem"), str):
        return jsonify({"error": "A text problem is required"}), 422
    model = data.get("model", default_model())
    if not valid_model(model):
        return jsonify({"error": "Invalid model ID"}), 422
    try:
        options = generation_options(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    problem = data["problem"].strip()
    beam_width = data.get("beamWidth")
    if isinstance(beam_width, str) and beam_width.strip().isdecimal():
        beam_width = int(beam_width)
    if beam_width is not None and (type(beam_width) is not int or beam_width < 1):
        return jsonify({"error": "beamWidth must be a positive integer"}), 422
    if not problem:
        return jsonify({"error": "'problem' is required"}), 422
    try:
        statement = parse_lean_statement(problem)
    except StatementValidationError as exc:
        if looks_like_lean_statement(problem):
            return jsonify({"error": str(exc)}), 422
        statement = None
    if statement is None:
        preview_budget = SearchBudget(max_calls=3, max_seconds=45, model=model,
                                      max_output_tokens=search_manager.settings.maxOutputTokens, **options)
        token = active_budget.set(preview_budget)
        try:
            headers = formalize_problem_statement(problem)
        except PermanentProviderError as exc:
            return jsonify({"error": str(exc)}), 422
        except (BudgetExceeded, TransientProviderError) as exc:
            return jsonify({"error": str(exc)}), 503
        except Exception as exc:
            logger.exception("Statement preview failed")
            return jsonify({"error": "Statement preview failed; check the application logs."}), 502
        finally:
            active_budget.reset(token)
        validated = []
        for header in headers:
            try:
                parsed = parse_lean_statement(header)
            except StatementValidationError:
                continue
            if parsed.source not in validated:
                validated.append(parsed.source)
        headers = validated
        if not headers:
            return jsonify({"error": "No supported single Lean theorem header was generated"}), 422
        return jsonify({"status": "review", "statements": headers[:3], "usage": preview_budget.snapshot()})
    limits = search_manager.settings
    budget = SearchBudget(model=model, max_nodes=limits.maxNodes, max_calls=limits.maxCalls,
                          max_seconds=limits.maxSeconds, max_output_tokens=limits.maxOutputTokens, **options)
    for key, attr, low in [("maxNodes", "max_nodes", 1), ("maxSeconds", "max_seconds", 1),
                           ("maxCalls", "max_calls", 0)]:
        value = data.get(key, getattr(budget, attr))
        if type(value) is not int or not low <= value <= getattr(budget, attr):
            return jsonify({"error": f"Invalid {key}"}), 422
        setattr(budget, attr, value)
    # Existing callers that specify a budget retain a single bounded attempt.
    explicit_budget = any(key in data for key in ("maxNodes", "maxSeconds", "maxCalls"))
    max_attempts = data.get("maxAttempts", 1 if explicit_budget else limits.maxAttempts)
    if type(max_attempts) is not int or not 0 <= max_attempts <= (limits.maxAttempts or 100000):
        return jsonify({"error": "Invalid maxAttempts"}), 422
    if limits.maxAttempts and not max_attempts:
        return jsonify({"error": "maxAttempts exceeds the configured attempt limit"}), 422
    session = search_manager.create_session(problem, beam_width=beam_width, budget=budget,
                                            max_attempts=max_attempts)
    return jsonify({"sessionId": session.id})


@app.get("/api/session/<session_id>/proof")
def download_proof(session_id):
    exists, proof = search_manager.proof_artifact(session_id)
    if not exists:
        return jsonify({"error": "Session not found"}), 404
    if proof is None:
        return jsonify({"error": "No proof with the current statement and axiom audit is available"}), 409
    response = Response(proof["leanCode"], content_type="text/plain; charset=utf-8")
    response.headers["Content-Disposition"] = f'attachment; filename="alphamath-{proof["sha256"][:12]}.lean"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@app.route("/api/session/<session_id>", methods=["GET"])
def get_session(session_id: str):
    session = search_manager.get_session(session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404
    return jsonify(search_manager.serialize_session(session))


@app.get("/api/session/<session_id>/graph")
def graph_page(session_id):
    try:
        node = request.args.get("node")
        offset = int(request.args.get("offset", 0))
        compact = request.args.get("view") == "branch"
        session = search_manager.sessions.get(session_id)
        if request.args.get("view") == "overview":
            page = search_manager.graph_overview(session_id, offset)
        elif session is None:
            page = search_manager.saved_graph_page(session_id, node, offset, compact)
        else:
            page = search_manager.graph_page(session, node, offset, compact)
    except (ValueError, KeyError):
        return jsonify({"error": "Invalid graph node or offset"}), 400
    if page is None:
        return jsonify({"error": "Session not found"}), 404
    if "report" in page and page["status"] in {"running", "queued", "pausing"}:
        page["resources"] = {"lean": lean_slots.snapshot(), "model": provider_slots.snapshot()}
        if session is not None and session.activity is not None:
            page["resources"]["search"] = session.activity
    if page.get("problem") == KOBLITZ_TARGET:
        page["problemKind"] = "koblitz-t1"
    response = jsonify(page)
    response.cache_control.private = True
    response.cache_control.no_cache = True
    response.add_etag()
    return response.make_conditional(request)


@app.route("/api/session/<session_id>/control", methods=["POST"])
def control_session(session_id: str):
    data = request.get_json() or {}
    if not isinstance(data, dict) or not isinstance(data.get("command"), str):
        return jsonify({"error": "A control command is required"}), 422
    command = data["command"].lower()
    if command in {"call-limit", "output-limit"}:
        if command == "call-limit":
            field, maximum, update = "maxCalls", MAX_MODEL_CALLS_PER_ATTEMPT, search_manager.update_call_limit
        else:
            field, maximum, update = "maxOutputTokens", MAX_OUTPUT_TOKENS_PER_REQUEST, search_manager.update_output_limit
        limit = data.get(field)
        if type(limit) is not int or not 1 <= limit <= maximum:
            return jsonify({"error": f"{field} must be an integer from 1 to {maximum}"}), 422
        session = search_manager.get_session(session_id)
        if session is None:
            return jsonify({"error": "Session not found"}), 404
        try:
            status = update(session, limit)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"status": status, field: limit})
    if command in {"pause", "resume", "model", "adaptive"}:
        if command == "model" and not valid_model(data.get("model")):
            return jsonify({"error": "Invalid model ID"}), 422
        try:
            options = generation_options(data) if command == "model" else {}
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 422
        session = search_manager.get_session(session_id)
        if session is None:
            return jsonify({"error": "Session not found"}), 404
        try:
            status = search_manager.update_search(session, command, data.get("model"), **options)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"status": status, "model": session.report.get("model"),
                        "reasoningEffort": session.report.get("reasoningEffort", ""),
                        "serviceTier": session.report.get("serviceTier", "")})
    if command == "stop":
        if search_manager.stop_session(session_id):
            session = search_manager.get_session(session_id)
            return jsonify({"status": session.status if session else "stopped"})
        return jsonify({"error": "Session not found"}), 404
    return jsonify({"error": "Unsupported command"}), 400


@app.route("/api/history", methods=["GET"])
def get_history():
    """Get list of all sessions for sidebar"""
    return jsonify(search_manager.get_all_sessions_summary(request.args.get("offset", type=int)))


@app.route("/api/session/<session_id>", methods=["DELETE"])
def delete_session_endpoint(session_id: str):
    success = search_manager.delete_session(session_id)
    if success:
        return jsonify({"status": "deleted"})
    return jsonify({"error": "Failed to delete session"}), 500


# Legacy endpoints
@app.route("/api/strategies", methods=["POST"])
def legacy_strategies():
    data = request.get_json() or {}
    problem = (data.get("problem") or "").strip()
    if not problem:
        return jsonify({"error": "'problem' is required"}), 422
    strategies = generate_strategies_llm(problem)
    return jsonify({"strategies": strategies})


@app.route("/api/refinements", methods=["POST"])
def legacy_refinements():
    data = request.get_json() or {}
    problem = (data.get("problem") or "").strip()
    strategy = (data.get("strategy") or "").strip()
    if not problem or not strategy:
        return jsonify({"error": "'problem' and 'strategy' are required"}), 422
    refinements = generate_refinements_llm(problem, strategy)
    return jsonify({"refinements": refinements})


if __name__ == "__main__":
    if args.prepare_lean:
        ensure_lean_environment()
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", 5000)), debug=False, use_reloader=False)

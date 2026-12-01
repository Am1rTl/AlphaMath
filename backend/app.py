import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
from dotenv import load_dotenv

from llm_prompts import generate_refinements_llm, generate_strategies_llm
from search_manager import SearchManager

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
args, _ = parser.parse_known_args()

if args.print_output:
    os.environ["PRINT_LLM_OUTPUT"] = "1"

logging.basicConfig(level=logging.INFO if args.debug_log else logging.WARNING)
logger = logging.getLogger("mathag.agent")
logger.setLevel(logging.INFO if args.debug_log else logging.WARNING)

BASE_DIR = Path(__file__).resolve().parents[1]
LEAN_ROOT = BASE_DIR / "Lean"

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
ensure_lean_environment()
# --------------------------------------------

app = Flask(__name__, static_folder="../static", template_folder="../templates")
CORS(app, resources={r"/api/*": {"origins": "*"}})

search_manager = SearchManager(LEAN_ROOT, logger=logger)


@app.route("/api/health", methods=["GET"])
def health() -> Any:
    api_key_configured = bool(os.getenv("OPENROUTER_API_KEY"))
    lean_exists = LEAN_ROOT.exists()
    return jsonify({"status": "ok", "openrouter": api_key_configured, "lean": lean_exists})


@app.route("/", methods=["GET"])
def index() -> Any:
    return render_template("index.html")


@app.route("/api/session", methods=["POST"])
def create_session():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    beam_width = data.get("beamWidth", 3)
    if isinstance(beam_width, str) and beam_width.strip().isdecimal():
        beam_width = int(beam_width)
    if type(beam_width) is not int or beam_width < 1:
        return jsonify({"error": "beamWidth must be a positive integer"}), 422
    if not problem:
        return jsonify({"error": "'problem' is required"}), 422
    session = search_manager.create_session(problem, beam_width=beam_width)
    return jsonify({"sessionId": session.id})


@app.route("/api/session/<session_id>", methods=["GET"])
def get_session(session_id: str):
    session = search_manager.get_session(session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404
    return jsonify(search_manager.serialize_session(session))


@app.route("/api/session/<session_id>/control", methods=["POST"])
def control_session(session_id: str):
    data = request.get_json(force=True) or {}
    command = (data.get("command") or "").lower()
    if command == "stop":
        if search_manager.stop_session(session_id):
            return jsonify({"status": "stopped"})
        return jsonify({"error": "Session not found"}), 404
    return jsonify({"error": "Unsupported command"}), 400


@app.route("/api/history", methods=["GET"])
def get_history():
    """Get list of all sessions for sidebar"""
    return jsonify(search_manager.get_all_sessions_summary())


@app.route("/api/session/<session_id>", methods=["DELETE"])
def delete_session_endpoint(session_id: str):
    success = search_manager.delete_session(session_id)
    if success:
        return jsonify({"status": "deleted"})
    return jsonify({"error": "Failed to delete session"}), 500


# Legacy endpoints
@app.route("/api/strategies", methods=["POST"])
def legacy_strategies():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    if not problem:
        return jsonify({"error": "'problem' is required"}), 422
    strategies = generate_strategies_llm(problem)
    return jsonify({"strategies": strategies})


@app.route("/api/refinements", methods=["POST"])
def legacy_refinements():
    data = request.get_json(force=True) or {}
    problem = (data.get("problem") or "").strip()
    strategy = (data.get("strategy") or "").strip()
    if not problem or not strategy:
        return jsonify({"error": "'problem' and 'strategy' are required"}), 422
    refinements = generate_refinements_llm(problem, strategy)
    return jsonify({"refinements": refinements})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=args.debug_log, use_reloader=False)
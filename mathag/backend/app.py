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
args, _ = parser.parse_known_args()

logging.basicConfig(level=logging.INFO if args.debug_log else logging.WARNING)
logger = logging.getLogger("mathag.agent")
logger.setLevel(logging.INFO if args.debug_log else logging.WARNING)

# Определяем пути
BASE_DIR = Path(__file__).resolve().parents[1]  # Папка mathag/
LEAN_ROOT = BASE_DIR / "Lean"                   # Папка mathag/Lean

# --- ЛОГИКА АВТОМАТИЧЕСКОЙ НАСТРОЙКИ LEAN ---
def ensure_lean_environment():
    """
    Проверяет наличие проекта Lean и Mathlib.
    Если их нет или они не собраны, выполняет настройку.
    """
    logger.info("Checking Lean environment...")
    
    def run_cmd(cmd, cwd, desc):
        try:
            logger.info(f"Running: {' '.join(cmd)}")
            subprocess.run(cmd, check=True, cwd=cwd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to {desc}: {e}")
            # Не выходим критически, так как возможно пользователь хочет запустить сервер 
            # даже с неработающим Lean, но предупреждаем
            print(f"WARNING: Lean setup failed ({desc}). Proof verification may not work.")
        except FileNotFoundError:
            logger.error("Lake/Lean not found in PATH.")
            print("WARNING: 'lake' executable not found. Is Lean 4 installed?")

    # 1. Если папки нет, создаем проект
    if not LEAN_ROOT.exists():
        logger.info("Lean folder not found. Initializing new project with mathlib...")
        run_cmd(["lake", "new", "Lean", "math"], cwd=BASE_DIR, desc="init lean project")
    
    # 2. Проверяем наличие lakefile (признак валидного проекта)
    if not (LEAN_ROOT / "lakefile.lean").exists() and not (LEAN_ROOT / "lakefile.toml").exists():
        logger.warning("Lean folder exists but no lakefile found. Skipping setup.")
        return

    # 3. Проверяем, скачан ли кэш Mathlib (наличие папки .lake/build/ir/Mathlib обычно говорит о сборке, 
    # но проще проверить наличие .lake/packages/mathlib)
    # Для надежности запускаем cache get, это быстро, если уже скачано.
    # Но чтобы не тормозить каждый запуск, можно проверить наличие директории.
    mathlib_path = LEAN_ROOT / ".lake" / "packages" / "mathlib"
    if not mathlib_path.exists():
        logger.info("Mathlib not found. Fetching cache...")
        run_cmd(["lake", "exe", "cache", "get"], cwd=LEAN_ROOT, desc="fetch mathlib cache")
        logger.info("Building project...")
        run_cmd(["lake", "build"], cwd=LEAN_ROOT, desc="build project")
    else:
        logger.info("Lean environment appears to be ready.")

# Запускаем проверку перед стартом всего остального
ensure_lean_environment()
# --------------------------------------------

app = Flask(__name__, static_folder="../static", template_folder="../templates")
CORS(app, resources={r"/api/*": {"origins": "*"}})

# Инициализация SearchManager (теперь папка Lean точно должна быть готова)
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
    beam_width = int(data.get("beamWidth") or 3)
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


# Legacy endpoints (optional support for external tooling)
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
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=args.debug_log)

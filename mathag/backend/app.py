import argparse
import logging
import os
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

BASE_DIR = Path(__file__).resolve().parents[1]
LEAN_ROOT = BASE_DIR / "Lean"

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

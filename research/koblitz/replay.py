#!/usr/bin/env python3
"""Replay a finite, agent-written proposal set through AlphaMath without API calls.

This is a research harness for the production search/check/audit path. It does not
replace Lean, bypass its sandbox, or run an autonomous model search. The original
conjecture and the separately proved partial results have distinct sessions.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def replay_case(manager, case, output):
    from lean_server import LeanServerProcess
    from lean_statement import parse_lean_statement
    from research import SearchBudget, active_budget
    from search_manager import SearchNode, SearchSession

    # A failed rerun must not leave a prior proof file looking like a new result.
    artifact_path = output / f"{case['name']}.lean"
    artifact_path.unlink(missing_ok=True)

    # Read the existing conjecture header directly; no restatement can silently
    # change the original assumptions or conclusion in this experiment.
    raw_header = ((HERE / case["statementFile"]).read_text(encoding="utf-8")
                  if "statementFile" in case else case["statement"])
    header = parse_lean_statement(raw_header).source
    budget = SearchBudget(max_calls=0, max_nodes=32, max_seconds=600,
                          model="agent-supplied-proposals")
    root = SearchNode(id=uuid.uuid4().hex, parent_id=None, depth=0,
                      name="Problem Statement", details=header,
                      status="pending", probability=1.0)
    session = SearchSession(id=uuid.uuid4().hex, problem=header, status="running",
                            root_id=root.id, nodes={root.id: root}, budget=budget)
    session.report.update(model=budget.model, attempt=1, maxAttempts=1,
                          roundStartNodes=0, usage=budget.snapshot())
    manager.sessions[session.id] = session
    token = active_budget.set(budget)
    error = None
    try:
        session.lean = LeanServerProcess(ROOT / "Lean")
        manager._expand_node(session, root, model_batch=[header])
        available = [session.nodes[key] for key in root.children
                     if session.nodes[key].status == "pending"]
        if len(available) != 1:
            raise RuntimeError("Lean did not accept the exact header with an open goal")
        node = available[0]
        for batch in case["batches"]:
            previous = set(node.children)
            manager._expand_node(session, node, model_batch=batch)
            if manager._proof_from_report(session.report):
                break
            available = [session.nodes[key] for key in node.children
                         if key not in previous and session.nodes[key].status == "pending"]
            # These recorded batches describe one route. Preserve all rejected
            # alternatives, but do not silently choose between multiple routes.
            if len(available) > 1:
                raise RuntimeError("Ambiguous replay: more than one continuing proposal")
            if available:
                node = available[0]
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        active_budget.reset(token)
        if session.lean is not None:
            session.lean.shutdown()

    proof = manager._proof_from_report(session.report)
    if error:
        outcome = "blocked"
    elif proof:
        outcome = "verified"
    elif any(item.goal_state.strip() for item in session.nodes.values()):
        outcome = "open"
    else:
        outcome = "blocked"
        error = "No proof and no compiler-confirmed open goal"

    required_depth = case.get("minimumOpenDepth", 0)
    if outcome == "open" and not any(item.depth >= required_depth and item.goal_state.strip()
                                     for item in session.nodes.values()):
        outcome = "blocked"
        error = "The recorded structural step did not produce its expected open goal"

    if not proof:
        session.status = "stopped"
        session.report["reason"] = error or "Finite agent proposal set exhausted; theorem remains open"
        session.stop_event.set()
    manager._save_session_to_db(session)

    record = {
        "name": case["name"],
        "outcome": outcome,
        "expectedOutcome": case["expectedOutcome"],
        "statement": header,
        "statementSha256": hashlib.sha256(header.encode("utf-8")).hexdigest(),
        "providerCalls": budget.calls,
        "proof": proof,
        "error": error,
        "nodes": [{"depth": item.depth, "name": item.name,
                   "status": item.status, "leanCode": item.lean_code,
                   "goalState": item.goal_state, "details": item.details}
                  for item in session.nodes.values()],
        "logs": session.logs,
    }
    if proof:
        # Preserve the exact bytes covered by the artifact's SHA-256 digest.
        artifact_path.write_text(proof["leanCode"], encoding="utf-8")
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True,
                        help="directory for the report and audited partial proof sources")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    cases = json.loads((HERE / "agent_proposals.json").read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT / "backend"))

    # A private temporary database keeps the replay separate from users' sessions.
    # The zero-call active budget also covers the optional explanation stage.
    with tempfile.TemporaryDirectory(prefix="alphamath-koblitz-") as temporary:
        os.environ["ALPHAMATH_DB"] = str(Path(temporary) / "replay.db")
        from search_manager import SearchManager

        manager = SearchManager(ROOT / "Lean")
        report = {
            "formatVersion": 1,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "scope": "Finite agent proposals; not an exhaustive proof search",
            "verification": "Production SearchManager and sandboxed LeanServerProcess",
            "environment": manager._proof_environment(),
            "results": [],
        }
        for name, command, directory in (
                ("leanVersion", ["lean", "--version"], ROOT / "Lean"),
                ("gitCommit", ["git", "rev-parse", "HEAD"], ROOT)):
            try:
                report[name] = subprocess.check_output(command, cwd=directory,
                                                       text=True, stderr=subprocess.STDOUT,
                                                       timeout=30).strip()
            except (OSError, subprocess.SubprocessError) as exc:
                report[name] = None
                report.setdefault("metadataErrors", {})[name] = str(exc)
        for case in cases:
            result = replay_case(manager, case, output)
            report["results"].append(result)
            (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)
                                                + "\n", encoding="utf-8")
            print(f"{result['name']}: {result['outcome']}; provider calls={result['providerCalls']}",
                  flush=True)
            if result["error"]:
                print(result["error"], file=sys.stderr, flush=True)

    passed = all(item["outcome"] == item["expectedOutcome"] and item["providerCalls"] == 0
                 for item in report["results"])
    if not passed:
        print("Replay did not match the recorded expectations. Inspect report.json.", file=sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

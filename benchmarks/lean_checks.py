"""Compare sandboxed cold replay, incremental Lean, and cached round resumes.

Run from the repository root: ``python benchmarks/lean_checks.py --output report.json``.
The fixtures use only core Lean and never call a model.  Every check uses the
production Bubblewrap sandbox; a host without working namespaces fails clearly.
Timings are wall-clock measurements, not CPU measurements or universal speedups.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from lean_cache import LeanResultCache
from lean_limits import lean_slots
from lean_server import LeanServerProcess
from lean_service import LeanCheckService


HEADER = "theorem lean_check_benchmark (n : Nat) (h : n = n) : n = n := by"
PREFIX_STEPS = 100
PREFIX = HEADER + "\n" + "\n".join(
    f"  have h{index:03d} : n = n := rfl" for index in range(PREFIX_STEPS))
SUFFIXES = (
    ("open_skip", "skip", "open"),
    ("reject_bool", "exact false", "rejected"),
    ("complete_rfl", "rfl", "complete"),
    ("open_two_skips", "skip\nskip", "open"),
    ("reject_nat", "exact (0 : Nat)", "rejected"),
    ("complete_assumption", "exact h", "complete"),
    ("open_extra_hypothesis", "have pending : True := by trivial\nskip", "open"),
    ("reject_true", "exact True.intro", "rejected"),
    ("complete_first_lemma", "exact h000", "complete"),
    ("open_show", "show n = n\nskip", "open"),
    ("reject_inequality", "exact (Nat.zero_le n)", "rejected"),
    ("complete_last_lemma", "exact h099", "complete"),
)


def fixtures():
    return [dict(name=name, expected=expected,
                 source=PREFIX + "\n" + "\n".join("  " + line for line in tactic.splitlines()))
            for name, tactic, expected in SUFFIXES]


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _status(result):
    ok, _, goals = result
    return ("open" if goals.strip() else "complete") if ok else "rejected"


def _require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def run_scenario(project, name, cases):
    started = time.perf_counter()
    mode = "cold" if name == "cold" else "incremental"
    cache = LeanResultCache(max_entries=0, max_bytes=0) if name == "incremental" else LeanResultCache()
    service = LeanCheckService(project, mode=mode, cache=cache)
    handle = None
    report = {"name": name, "ok": False, "mode": mode,
              "resultRetention": name == "incremental_cached", "rounds": []}
    try:
        for round_index in range(2):
            setup_started = time.perf_counter()
            # Exactly the production lifetime separation: a new session handle
            # releases its processes on shutdown, while the service owns idle
            # workers and completed results across rounds.
            handle = LeanServerProcess(project, service=service,
                                       flight_scope=f"benchmark-{name}-round-{round_index}")
            round_report = {"round": round_index + 1,
                            "phase": "distinct" if round_index == 0 else "identical_after_resume",
                            "handleSetupWallSeconds": time.perf_counter() - setup_started,
                            "checks": []}
            report["rounds"].append(round_report)
            for case in cases:
                check_started = time.perf_counter()
                result = handle.verify(case["source"], timeout=30)
                elapsed = time.perf_counter() - check_started
                stats = service.snapshot()
                _require(not stats["fallbacks"],
                         f"{name}: incremental worker fell back: {stats['lastFallbackError']}")
                status = _status(result)
                round_report["checks"].append(dict(
                    name=case["name"], expected=case["expected"], status=status,
                    sourceSha256=_digest(case["source"]),
                    goalSha256=_digest(result[2].strip()),
                    message=result[1], wallSeconds=elapsed))
                _require(status == case["expected"],
                         f"{name}/{case['name']}: expected {case['expected']}, got {status}: {result[1]}")
            round_report["verificationWallSeconds"] = sum(row["wallSeconds"] for row in round_report["checks"])
            round_report["stats"] = service.snapshot()
            if round_index == 0:
                handle.shutdown()
                handle = None

        before_audit = service.snapshot()
        report["beforeAudit"] = before_audit
        _require(before_audit["fallbacks"] == 0, f"{name}: worker failures caused cold fallbacks")
        _require(before_audit["workerRestarts"] == 0, f"{name}: a worker restarted during the fixed workload")
        _require(before_audit["environmentChanges"] == 0, f"{name}: inputs changed during the benchmark")
        if name == "cold":
            _require(before_audit["coldChecks"] == 2 * len(cases), "Cold baseline skipped a full replay")
            _require(before_audit["incrementalChecks"] == 0, "Cold baseline used an incremental worker")
        else:
            expected_checks = len(cases) if name == "incremental_cached" else 2 * len(cases)
            _require(before_audit["incrementalChecks"] == expected_checks,
                     f"{name}: expected {expected_checks} actual LSP checks")
            _require(before_audit["coldChecks"] == 0, f"{name}: unexpected cold verification before audit")
            _require(before_audit["workerStarts"] == 1, f"{name}: the same worker was not reused across rounds")
            _require(before_audit["cache"]["runs"] == expected_checks,
                     f"{name}: result-cache execution accounting differs")
            expected_hits = len(cases) if name == "incremental_cached" else 0
            _require(before_audit["cache"]["hits"] == expected_hits,
                     f"{name}: expected {expected_hits} completed-result hits")

        audit_started = time.perf_counter()
        audited, axioms = handle.audit(cases[-1]["source"], HEADER, timeout=30)
        report["audit"] = {"ok": audited, "axioms": axioms,
                           "wallSeconds": time.perf_counter() - audit_started}
        after_audit = service.snapshot()
        report["afterAudit"] = after_audit
        _require(audited, f"{name}: fresh final axiom audit failed: {axioms}")
        _require(after_audit["coldChecks"] == before_audit["coldChecks"] + 1,
                 f"{name}: final audit did not execute one independent cold check")
        _require(after_audit["cache"]["hits"] == before_audit["cache"]["hits"],
                 f"{name}: final audit consulted the result cache")

        distinct, repeats = (round_["checks"] for round_ in report["rounds"])
        report["timings"] = dict(
            firstCheckWallSeconds=distinct[0]["wallSeconds"],
            remainingDistinctMedianWallSeconds=statistics.median(row["wallSeconds"] for row in distinct[1:]),
            distinctChecksWallSeconds=sum(row["wallSeconds"] for row in distinct),
            identicalChecksWallSeconds=sum(row["wallSeconds"] for row in repeats),
            identicalMedianWallSeconds=statistics.median(row["wallSeconds"] for row in repeats),
            verificationWallSeconds=sum(row["wallSeconds"] for row in distinct + repeats),
        )
        report["ok"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["failureStats"] = service.snapshot()
    finally:
        if handle is not None:
            handle.shutdown()
        service.close()
        report["scenarioWallSeconds"] = time.perf_counter() - started
    return report


def run_benchmark():
    report = {
        "schemaVersion": 1, "ok": False,
        "measurement": "wall-clock seconds from time.perf_counter; CPU time is not measured",
        "limitations": [
            "Fixed core-Lean fixtures measure local replay overhead, not general theorem-proving throughput.",
            "The first LSP check includes server startup; later checks reuse one open document.",
            "Modes run sequentially with a shared OS page cache; this is not a cold filesystem benchmark.",
            "CPU totals are intentionally omitted: reaped-child rusage alone misses live LSP descendants.",
            "No model calls, network downloads, Mathlib build, or unsandboxed verification fallback.",
        ],
        "host": {"platform": platform.platform(), "python": platform.python_version(),
                 "cpuAffinityCount": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()},
        "fixture": {"prefixTacticCount": PREFIX_STEPS, "distinctCandidates": len(SUFFIXES),
                    "identicalCandidatesAfterResume": len(SUFFIXES), "imports": "implicit core Init",
                    "suffixes": [dict(name=name, tactic=tactic, expected=expected)
                                 for name, tactic, expected in SUFFIXES]},
        "scenarios": [],
    }
    previous_limit = lean_slots.limit
    try:
        lean_slots.resize(1)
        with tempfile.TemporaryDirectory(prefix="alphamath-lean-checks-") as directory:
            project = Path(directory)
            shutil.copyfile(ROOT / "Lean/lean-toolchain", project / "lean-toolchain")
            (project / "lakefile.toml").write_text('name = "lean_check_benchmark"\n')
            report["lean"] = subprocess.check_output(
                ["lean", "--version"], cwd=project, text=True, timeout=10).strip()
            report["toolchain"] = (project / "lean-toolchain").read_text().strip()
            cases = fixtures()
            for name in ("cold", "incremental", "incremental_cached"):
                scenario = run_scenario(project, name, cases)
                report["scenarios"].append(scenario)
                if not scenario["ok"]:
                    raise RuntimeError(scenario.get("error", f"{name}: benchmark failed"))
            baseline = report["scenarios"][0]
            semantics = lambda scenario: [
                (row["sourceSha256"], row["status"], row["goalSha256"])
                for round_ in scenario["rounds"] for row in round_["checks"]]
            for scenario in report["scenarios"][1:]:
                _require(semantics(scenario) == semantics(baseline),
                         f"{scenario['name']}: statuses or open goals differ from cold replay")
            cold, incremental, cached = (scenario["timings"] for scenario in report["scenarios"])
            report["observedWallRatios"] = {
                "coldOverIncrementalDistinct": cold["distinctChecksWallSeconds"] / incremental["distinctChecksWallSeconds"],
                "coldOverCachedIdentical": cold["identicalChecksWallSeconds"] / cached["identicalChecksWallSeconds"],
            }
            report["semanticResultsMatch"] = True
            report["ok"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        lean_slots.resize(previous_limit)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write the complete JSON report to this path")
    args = parser.parse_args()
    report = run_benchmark()
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
        summary = dict(ok=report["ok"], output=str(args.output), measurement=report["measurement"],
                       scenarios=[{key: scenario[key] for key in
                                   ("name", "ok", "timings", "beforeAudit", "error") if key in scenario}
                                  for scenario in report["scenarios"]])
        if "error" in report:
            summary["error"] = report["error"]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(encoded, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

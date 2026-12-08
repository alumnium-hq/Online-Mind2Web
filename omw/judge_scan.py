"""Discover saved attempts and reuse completed WebJudge evaluations."""

import hashlib
import json
import os
from contextlib import nullcontext
from pathlib import Path

from .campaign import campaign_lock, verify_upstream
from .core import CONFIG, REPO, ROOT, UPSTREAM, InfrastructureError, atomic_json, digest, now, read_json, verify_seal
from .individual import judge_attempt, validate_attempt
from .judge import evaluation_identity, parse_status

VENDOR_REVISION_PREFIX = str((ROOT / "vendor").relative_to(REPO))


def relocated(path):
    """Map a saved absolute path from a previous checkout of this benchmark to the current one."""
    path = Path(path)
    if path.exists():
        return path
    parts = path.parts
    for index in range(len(parts) - 1):
        if parts[index:index + 2] == ("benchmarks", ROOT.name) and (candidate := ROOT.joinpath(*parts[index + 2:])).exists():
            return candidate
    return path


def discover(roots):
    attempts, states, evaluations = set(), set(), set()
    excluded = {"preflights", "workspace", "mcp", "export", "requests", "node_modules", ".git", ".venv", "judge-cache"}
    for root in roots:
        root = Path(root).resolve()
        if not root.is_dir():
            raise InfrastructureError("selection", f"Scan directory does not exist: {root}")
        for current, directories, files in os.walk(root):
            directory = Path(current)
            directories[:] = sorted(name for name in directories if name not in excluded)
            if "task.json" in files:
                if read_json(directory / "task.json").get("task_id") != "preflight":
                    attempts.add(directory)
                directories[:] = []
            if "state.json" in files:
                states.add(directory / "state.json")
            if "verdict.json" in files:
                evaluations.add(directory)
                directories[:] = []
    linked = {}
    def link(attempt, evaluation):
        linked.setdefault(Path(attempt).resolve(), set()).add(Path(evaluation).resolve())
    for path in sorted(states):
        state = read_json(path)
        entries = list(state.get("completed", {}).values())
        entries += [old["result"] for old in state.get("superseded_results", [])]
        entries += [state.get("active"), state.get("result"), state.get("selected")]
        # Per-task campaign states (easy, medium, hard) list every judge run
        # of each attempt, including copies imported from diagnostic re-runs.
        entries += [{"attempt": attempt["attempt"], "evaluation": evaluation["path"]}
            for attempt in state.get("attempts", []) if isinstance(attempt, dict)
            for evaluation in attempt.get("evaluations", [])]
        for entry in entries:
            if entry and entry.get("attempt") and entry.get("evaluation") and (path.parent / entry["evaluation"]).exists():
                link(path.parent / entry["attempt"], path.parent / entry["evaluation"])
    for directory in sorted(evaluations):
        if (directory / "input.json").exists():
            metadata = read_json(directory / "input.json")
            if metadata.get("attempt"):
                link(relocated(metadata["attempt"]), directory)
    return sorted(attempts), linked


def cache_key(attempt, identity):
    return hashlib.sha256(json.dumps({"attempt_seal_sha256": digest(attempt / "integrity.json"),
        "evaluation_identity": identity}, sort_keys=True).encode()).hexdigest()


def completed_evaluation(directory, attempt, identity):
    """Import legacy campaign verdicts only with matching evaluator and pinned prompts."""
    directory = Path(directory)
    if not (directory / "verdict.json").exists() or not (directory / "integrity.json").exists():
        return None
    verify_seal(directory)
    verdict = read_json(directory / "verdict.json")
    if verdict.get("evaluator") != identity["evaluator"]:
        return None
    if verdict.get("status") != parse_status(verdict.get("response", "")):
        raise InfrastructureError("invalid_artifact", f"Cached verdict and response disagree: {directory}")
    metadata_path = directory / "input.json"
    if metadata_path.exists():
        metadata = read_json(metadata_path)
        if metadata.get("attempt_seal_sha256") != digest(attempt / "integrity.json"):
            return None
        if "evaluation_identity" in metadata:
            if metadata["evaluation_identity"] != identity:
                return None
        elif identity["protocol"] != 1 or metadata.get("upstream_revision") != UPSTREAM:
            return None
    elif identity["protocol"] != 1:
        return None
    # Historical campaign evaluations predate input.json. Their saved source
    # revisions identify the pinned prompts; state.json identifies the attempt.
    revision = read_json(directory / "revision.json")
    for name, checksum in identity["vendor_sha256"].items():
        key = f"{VENDOR_REVISION_PREFIX}/{name}"
        if revision.get("files_sha256", {}).get(key) != checksum:
            # New evaluations carry the complete identity directly.
            if not metadata_path.exists() or "evaluation_identity" not in read_json(metadata_path):
                return None
    return {"status": verdict["status"], "evaluation": str(directory), "evaluator": verdict["evaluator"]}


def judge_all(roots=None, dry_run=False):
    roots = [Path(root).resolve() for root in roots] if roots else [path for path in (ROOT / "campaigns", ROOT / "runs") if path.exists()]
    cache = ROOT / "runs/judge-cache"
    report = {"started_at": now(), "roots": list(map(str, roots)), "dry_run": dry_run,
        "status": "running", "cached": 0, "evaluated": 0, "pending": 0, "incomplete": [], "results": []}
    attempt = None
    with (nullcontext() if dry_run else campaign_lock(cache)):
        try:
            verify_upstream()
            identity = evaluation_identity()
            index = read_json(cache / "index.json") if (cache / "index.json").exists() else {"version": 1, "entries": {}}
            if index.get("version") != 1 or not isinstance(index.get("entries"), dict):
                raise InfrastructureError("invalid_artifact", "Unrecognized judge cache index")
            attempts, linked = discover(roots)
            # Restrict evidence selection to the requested roots, but recognize
            # evaluations previously saved in the benchmark's default trees.
            known_roots = [path for path in (ROOT / "campaigns", ROOT / "runs")
                if path.exists() and not any(path.is_relative_to(root) for root in roots)]
            if known_roots:
                _, known = discover(known_roots)
                for saved_attempt, evaluations in known.items():
                    linked.setdefault(saved_attempt, set()).update(evaluations)
            for attempt in attempts:
                if not (attempt / "integrity.json").exists() or not (attempt / "export/result.json").exists():
                    report["incomplete"].append(str(attempt))
                    continue
                task = validate_attempt(attempt)
                key = cache_key(attempt, identity)
                entry = index["entries"].get(key)
                candidates = ([Path(entry["evaluation"])] if entry else []) + sorted(linked.get(attempt, []), reverse=True)
                saved = None
                for candidate in dict.fromkeys(candidates):
                    if not (candidate / "input.json").exists() and any(
                        old_key != key and old["evaluation"] == str(candidate) for old_key, old in index["entries"].items()
                    ):
                        continue
                    saved = completed_evaluation(candidate, attempt, identity)
                    if saved:
                        break
                if saved:
                    report["cached"] += 1
                    action = "cached"
                    print(f"Cached {task['task_id']}: {saved['status']}", flush=True)
                elif dry_run:
                    report["pending"] += 1
                    print(f"Pending {task['task_id']}: {attempt}", flush=True)
                    report["results"].append({"task_id": task["task_id"], "attempt": str(attempt), "action": "pending"})
                    continue
                else:
                    saved = judge_attempt(attempt)
                    report["evaluated"] += 1
                    action = "evaluated"
                index["entries"][key] = {"attempt": str(attempt), "evaluation": saved["evaluation"], "identity": identity}
                if not dry_run:
                    atomic_json(cache / "index.json", index)
                report["results"].append({"task_id": task["task_id"], "attempt": str(attempt),
                    "evaluation": saved["evaluation"], "status": saved["status"], "action": action})
                if not dry_run:
                    atomic_json(cache / "report.json", report)
            report["status"] = "complete"
            print(f"WebJudge scan: {report['cached']} cached, {report['evaluated']} evaluated, "
                f"{report['pending']} pending, {len(report['incomplete'])} incomplete attempts skipped.", flush=True)
            return 0
        except BaseException as error:
            report.update(status="paused", pause={"category": getattr(error, "category", "evaluation"),
                "reason": str(error), "attempt": str(attempt) if attempt else None})
            print(f"PAUSED: {report['pause']['category']}: {error}", flush=True)
            return 2
        finally:
            report["finished_at"] = now()
            if not dry_run:
                atomic_json(cache / "report.json", report)
                print(f"Scan report: {cache / 'report.json'}", flush=True)

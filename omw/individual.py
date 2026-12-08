"""Independent task runs and read-only reuse of sealed browser evidence."""

from __future__ import annotations

import time
from pathlib import Path

from .campaign import assert_session, campaign_lock, load_dataset, pause, preflight, verify_upstream
from .controller import run_controller
from .core import CONFIG, DATA_SHA, LEVELS, REVISION, ROOT, UPSTREAM, InfrastructureError, atomic_json, digest, now, read_json, run_configuration, seal, source_revision, verify_seal
from .judge import evaluate, evaluation_identity, export_attempt, validate_export


def list_tasks(search=None, level=None):
    _, tasks = load_dataset()
    query = (search or "").casefold()
    return sorted((task for task in tasks if (level is None or task["level"] == level)
        and query in " ".join(str(task[key]) for key in ("task_id", "website", "confirmed_task")).casefold()),
        key=lambda task: (LEVELS.index(task["level"]), task["task_id"]))


def create_output(output, default):
    directory = Path(output or default).resolve()
    if any((parent / "integrity.json").exists() for parent in directory.parents):
        raise InfrastructureError("invalid_artifact", "Output cannot be inside sealed evidence")
    try:
        directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise InfrastructureError("output_exists", f"Output already exists: {directory}. Choose a new directory or omit --output.") from error
    return directory


def validate_attempt(attempt):
    attempt = Path(attempt).resolve()
    try:
        verify_seal(attempt)
        assert_session(attempt)
        result = validate_export(attempt)
        task = read_json(attempt / "task.json")
        expected = {"task_id": task["task_id"], "task": task["confirmed_task"], "reference_length": task["reference_length"]}
        if any(result[key] != value for key, value in expected.items()):
            raise InfrastructureError("invalid_artifact", "Export does not match the recorded task")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InfrastructureError("invalid_artifact", f"Cannot judge saved attempt {attempt}: {error}") from error
    return task


def record_attempt(task, attempt, headless, full_page_screenshots=True, browser="selenium", mcp_mode="agentic",
                   controller_model=None, controller_reasoning=None, profile=None, window="default"):
    try:
        options = {} if full_page_screenshots else {"full_page_screenshots": False}
        if browser != "selenium":
            options["browser"] = browser
        if mcp_mode != "agentic":
            options["mcp_mode"] = mcp_mode
        if controller_model:
            options["controller_model"] = controller_model
        if controller_reasoning:
            options["controller_reasoning"] = controller_reasoning
        if profile:
            options["profile"] = profile
        if window != "default":
            options["window"] = window
        run_controller(task, attempt, headless=headless, **options)
        assert_session(attempt)
        export_attempt(task, attempt)
    finally:
        if attempt.exists():
            seal(attempt)


def judge_attempt(attempt, output=None, dedupe=False):
    """Write a fresh evaluation without modifying the attempt or campaign state."""
    attempt = Path(attempt).resolve()
    verify_upstream()
    task = validate_attempt(attempt)
    directory = create_output(output, ROOT / "runs/webjudge" / task["task_id"] / str(time.time_ns()))
    print(f"WebJudge evidence: {attempt}\nEvaluation output: {directory}", flush=True)
    started = time.monotonic()
    try:
        atomic_json(directory / "revision.json", source_revision())
        atomic_json(directory / "input.json", {"attempt": str(attempt), "attempt_seal_sha256": digest(attempt / "integrity.json"),
            "task_id": task["task_id"], "evaluator": CONFIG["evaluator"], "upstream_revision": UPSTREAM,
            "evaluation_identity": evaluation_identity(), "started_at": now(),
            **({"dedupe_images": True} if dedupe else {})})
        verdict = evaluate(attempt, directory, **({"dedupe": True} if dedupe else {}))
        summary = {"task_id": task["task_id"], "status": verdict["status"], "attempt": str(attempt),
            "evaluation": str(directory), "evaluator": CONFIG["evaluator"], "evaluation_seconds": time.monotonic() - started}
        atomic_json(directory / "summary.json", summary)
        print(f"WebJudge: {verdict['status']} ({CONFIG['evaluator']['model']}, {CONFIG['evaluator']['reasoning']})", flush=True)
        return summary
    except BaseException as error:
        atomic_json(directory / "error.json", {"category": getattr(error, "category", "evaluation"),
            "reason": str(error), "at": now(), "attempt": str(attempt)})
        raise
    finally:
        seal(directory)


def run_task(task_id, output=None, browser_mode="headful", full_page_screenshots=True, browser="selenium", mcp_mode="agentic",
             window="default"):
    task = next((task for task in list_tasks() if task["task_id"] == task_id), None)
    if task is None:
        raise InfrastructureError("selection", f"Unknown task ID: {task_id}. Use the tasks command to find an exact dataset ID.")
    if browser_mode not in ("headful", "headless"):
        raise InfrastructureError("configuration_drift", "Unknown browser mode")
    if window != "default" and browser_mode == "headless":
        raise InfrastructureError("configuration_drift", "Maximized windows need a headful browser")
    verify_upstream()
    configuration = run_configuration(full_page_screenshots, browser, mcp_mode, window=window)
    directory = create_output(output, ROOT / "runs" / task_id / str(time.time_ns()))
    attempt = directory / "attempt"
    with campaign_lock(directory):
        state = {"status": "preflight", "task_id": task_id, "browser_mode": browser_mode,
            "browser": browser, "mcp_mode": mcp_mode,
            "full_page_screenshots": full_page_screenshots, "preflights": [],
            **({"window": window} if window != "default" else {}),
            "active": {"task_id": task_id, "attempt": "attempt", "phase": "preflight"}, "pause": None}
        atomic_json(directory / "run.json", {"created_at": now(), "kind": "individual", "task": task,
            "dataset": {"repository": "osunlp/Online-Mind2Web", "revision": REVISION, "sha256": DATA_SHA},
            "upstream_revision": UPSTREAM, "configuration": configuration, "browser_mode": browser_mode,
            "full_page_screenshots": full_page_screenshots, "revision": source_revision()})
        atomic_json(directory / "state.json", state)
        print(f"Task: {task_id} ({task['level']}, {browser_mode}, {browser}, {mcp_mode} MCP)\n{task['confirmed_task']}\nRun output: {directory}", flush=True)
        try:
            preflight(directory, state)
            if source_revision()["source_sha256"] != state["preflights"][-1]["source_sha256"]:
                raise InfrastructureError("configuration_drift", "Source changed since preflight; start a new run after the fix")
            state["status"] = state["active"]["phase"] = "browser"
            atomic_json(directory / "state.json", state)
            record_attempt(task, attempt, headless=browser_mode == "headless", full_page_screenshots=full_page_screenshots, browser=browser, mcp_mode=mcp_mode,
                window=window)
            state["status"] = state["active"]["phase"] = "evaluation"
            evaluation = directory / "evaluations" / str(time.time_ns())
            state["active"]["evaluation"] = str(evaluation.relative_to(directory))
            atomic_json(directory / "state.json", state)
            summary = judge_attempt(attempt, evaluation)
            execution = read_json(attempt / "execution.json")
            summary.update(level=task["level"], browser_mode=browser_mode, full_page_screenshots=full_page_screenshots,
                browser=browser, mcp_mode=mcp_mode,
                outcome=execution["outcome"],
                browser_seconds=execution["duration_seconds"])
            atomic_json(directory / "result.json", summary)
            state.update(status="complete", active=None, result=summary)
            atomic_json(directory / "state.json", state)
            print(f"Result: {directory / 'result.json'}", flush=True)
            return 0
        except BaseException as error:
            pause(directory, state, error)
            if (state.get("active") or {}).get("phase") == "evaluation":
                print(f"Browser evidence is preserved. Retry WebJudge with judge --attempt {attempt}", flush=True)
            else:
                print(f"After fixing the issue, rerun task --task-id {task_id} with a new output directory.", flush=True)
            return 2

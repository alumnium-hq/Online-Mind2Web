"""Resumable, sequential browser-only ranges within a difficulty bucket."""

import time
from pathlib import Path

from .campaign import campaign_lock, pause, preflight, verify_upstream
from .core import DATA_SHA, REVISION, ROOT, InfrastructureError, atomic_json, now, read_json, run_configuration, source_revision
from .individual import list_tasks, record_attempt, validate_attempt


def select_batch(level, start=1, count=10):
    tasks = list_tasks(level=level)
    if start < 1 or count < 1 or start > len(tasks):
        raise InfrastructureError("selection", f"Use a positive count and a start from 1 to {len(tasks)} for {level}")
    return tasks[start - 1:start - 1 + count]


def run_batch(level, start=1, count=10, output=None, browser_mode="headful", resuming=False, dry_run=False, browser="selenium"):
    tasks = select_batch(level, start, count)
    end = start + len(tasks) - 1
    configuration = run_configuration(browser=browser)
    for position, task in enumerate(tasks, start):
        print(f"{level} {position}: {task['task_id']}  {task['website']}\n  {task['confirmed_task']}", flush=True)
    if dry_run:
        return 0
    if browser_mode not in ("headful", "headless"):
        raise InfrastructureError("configuration_drift", "Unknown browser mode")
    verify_upstream()
    suffix = "" if browser == "selenium" else f"-{browser}"
    directory = Path(output or ROOT / "runs/batches" / f"{level}-{start:03}-{end:03}-{browser_mode}{suffix}").resolve()
    if any((parent / "integrity.json").exists() for parent in directory.parents):
        raise InfrastructureError("invalid_artifact", "Batch output cannot be inside sealed evidence")
    selection = {"level": level, "start": start, "count": count, "order": "task_id ascending", "tasks": tasks,
        "browser_mode": browser_mode, "configuration": configuration, "dataset_revision": REVISION, "dataset_sha256": DATA_SHA}
    with campaign_lock(directory):
        if (directory / "batch.json").exists():
            metadata = read_json(directory / "batch.json")
            if metadata["selection"] != selection:
                raise InfrastructureError("configuration_drift", "Existing batch selection/configuration differs; choose another --output")
            state = read_json(directory / "state.json")
        else:
            if any(path.name != "runner.lock" for path in directory.iterdir()):
                raise InfrastructureError("output_exists", f"Not an empty batch directory: {directory}")
            atomic_json(directory / "batch.json", {"kind": "batch", "created_at": now(), "selection": selection})
            state = {"status": "prepared", "completed": {}, "active": None, "pause": None,
                "browser_mode": browser_mode, "browser": browser, "preflights": []}
            atomic_json(directory / "state.json", state)
        if (state["status"] == "paused" or state.get("active")) and not resuming:
            raise InfrastructureError("paused", "Batch has unfinished work. Repeat this batch command with --resume after fixing the issue.")
        print(f"Batch output: {directory}", flush=True)
        try:
            for entry in state["completed"].values():
                validate_attempt(directory / entry["attempt"])
            pending = [task for task in tasks if task["task_id"] not in state["completed"]]
            if pending:
                state.update(status="preflight", pause=None)
                preflight(directory, state)
            for task in pending:
                if source_revision()["source_sha256"] != state["preflights"][-1]["source_sha256"]:
                    raise InfrastructureError("configuration_drift", "Source changed since preflight; resume after the fix")
                active = state.get("active")
                saved = directory / active["attempt"] if active and active["task_id"] == task["task_id"] else None
                if saved and (saved / "export/result.json").exists() and (saved / "integrity.json").exists():
                    validate_attempt(saved)
                    attempt = saved
                else:
                    attempt = directory / "attempts" / task["task_id"] / str(time.time_ns())
                    state.update(status="running", active={"task_id": task["task_id"],
                        "attempt": str(attempt.relative_to(directory)), "phase": "browser"})
                    atomic_json(directory / "state.json", state)
                    print(f"Running {task['task_id']} ({len(state['completed']) + 1}/{len(tasks)})", flush=True)
                    record_attempt(task, attempt, headless=browser_mode == "headless", browser=browser)
                execution = read_json(attempt / "execution.json")
                state["completed"][task["task_id"]] = {"attempt": str(attempt.relative_to(directory)),
                    "outcome": execution["outcome"], "browser_seconds": execution["duration_seconds"], "finished_at": now()}
                state["active"] = None
                atomic_json(directory / "state.json", state)
            state.update(status="evidence_complete", pause=None)
            atomic_json(directory / "state.json", state)
            print(f"Browser evidence ready: {len(state['completed'])}/{len(tasks)}. Run judge to evaluate uncached evidence.", flush=True)
            return 0
        except BaseException as error:
            pause(directory, state, error)
            state["pause"]["next_task"] = next((task["task_id"] for task in tasks if task["task_id"] not in state["completed"]), None)
            atomic_json(directory / "state.json", state)
            print("After fixing the issue, repeat this batch command with --resume.", flush=True)
            return 2

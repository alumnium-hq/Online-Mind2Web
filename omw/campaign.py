from __future__ import annotations

import collections
import fcntl
import http.server
import json
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from huggingface_hub import hf_hub_download
from PIL import Image

from .controller import executable, run_controller, session_environment, stop_process
from .core import ALUMNIUM_MODELS, CONFIG, DATA_SHA, LEVELS, ORDINARY, REPO, REVISION, ROOT, UPSTREAM, InfrastructureError, atomic_json, classify, digest, now, read_json, read_jsonl, require_disk_space, run_configuration, seal, selection, source_revision, validate_dataset, verify_seal, policy_mcp_mode
from .judge import BedrockConverse, evaluate, export_attempt
from .evidence import verify_screenshot


@contextmanager
def campaign_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "runner.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise InfrastructureError("concurrent_runner", "Another runner owns this campaign") from error
        yield


def verify_upstream():
    provenance = read_json(ROOT / "vendor/provenance.json")
    for filename, checksum in provenance["sha256"].items():
        if digest(ROOT / "vendor" / filename) != checksum:
            raise InfrastructureError("configuration_drift", f"Pinned upstream file changed: {filename}")


def load_dataset():
    downloaded = ROOT / "data/Online_Mind2Web.json"
    if not downloaded.exists():
        downloaded = Path(hf_hub_download("osunlp/Online-Mind2Web", "Online_Mind2Web.json", repo_type="dataset", revision=REVISION, token=True, local_dir=ROOT / "data"))
    if digest(downloaded) != DATA_SHA:
        raise InfrastructureError("dataset", "Pinned dataset checksum mismatch")
    tasks = read_json(downloaded)
    validate_dataset(tasks)
    return downloaded, tasks


def prepare(directory):
    verify_upstream()
    manifest_path = directory / "manifest.json"
    if manifest_path.exists():
        manifest = read_json(manifest_path)
        if digest(directory / "dataset.json") != DATA_SHA or manifest["configuration"] != CONFIG:
            raise InfrastructureError("configuration_drift", "Existing campaign data/configuration changed")
        return manifest
    downloaded, tasks = load_dataset()
    data = downloaded.read_bytes()
    (directory / "dataset.json").write_bytes(data)
    manifest = {"created_at": now(), "dataset": {"repository": "osunlp/Online-Mind2Web", "revision": REVISION, "sha256": DATA_SHA},
                "upstream_revision": UPSTREAM, "configuration": CONFIG, "selection": selection(tasks),
                "published_counts": {level: sum(t["level"] == level for t in tasks) for level in LEVELS}}
    atomic_json(manifest_path, manifest)
    atomic_json(directory / "state.json", {"status": "prepared", "completed": {}, "active": None, "pause": None, "preflights": [], "pilot_passed": False, "infrastructure_errors": []})
    return manifest


def relocatable(environment):
    """Compare the CloakBrowser cache by its path inside the benchmark, so moved checkouts still validate."""
    cache = environment.get("CLOAKBROWSER_CACHE_DIR")
    if cache is None:
        return environment
    return {**environment, "CLOAKBROWSER_CACHE_DIR": "/".join(Path(cache).parts[-2:])}


def window_requirement(window):
    # Maximized windows take the screen's size, so only their mode is fixed.
    return {} if window == "default" else {"window": None, "windowMode": window}


def assert_session(attempt):
    files = list((attempt / "mcp").glob("*/effective-session.json"))
    if len(files) != 1:
        raise InfrastructureError("invalid_artifact", "Missing unique effective session configuration")
    policy_path = attempt / "session-policy.json"
    full_page_screenshots = True
    browser = "selenium"
    mode = "agentic"
    window = "default"
    effective = read_json(files[0])
    # Attempts recorded before the Bedrock switch stay valid with the Azure model they ran on.
    model = effective.get("model")
    if model not in ALUMNIUM_MODELS:
        raise InfrastructureError("configuration_drift", f"Unapproved Alumnium model: {model}")
    if policy_path.exists():
        policy = read_json(policy_path)
        full_page_screenshots = policy["capabilities"]["alumnium:options"]["fullPageScreenshot"]
        browser = policy.get("browser", "selenium")
        mode = policy_mcp_mode(policy)
        window = policy.get("window", "default")
        environment = {**run_configuration(full_page_screenshots, browser, mode, window=window)["environment"], "ALUMNIUM_MODEL": model}
        if "environment" in policy and relocatable(policy["environment"]) != relocatable(environment):
            raise InfrastructureError("configuration_drift", "Session policy environment differs from approved settings")
    expected = {"model": model, "driver": "SeleniumDriver" if browser == "selenium" else "PlaywrightDriver", "mode": mode, "planner": False, "excludeAttributes": ["url"], "fullPageScreenshot": full_page_screenshots}
    # Alumnium 0.24 drives Chrome over Selenium with CdpDriver, a SeleniumDriver subclass; earlier sessions recorded SeleniumDriver.
    if browser == "selenium" and effective.get("driver") == "CdpDriver":
        effective = {**effective, "driver": "SeleniumDriver"}
    if effective != expected:
        raise InfrastructureError("configuration_drift", "Effective Alumnium session differs from approved settings")
    if browser == "playwright":
        metadata = read_json(files[0].parent / "browser-metadata.json")
        required = {"launcher": "playwright", "playwrightVersion": "1.62.1", "freshProfile": True,
            "window": CONFIG["window"], "tracing": {"screenshots": False, "snapshots": False, "sources": False}}
        required.update(window_requirement(window))
        if any(metadata.get(key) != value for key, value in required.items()) or not metadata.get("chromiumVersion"):
            raise InfrastructureError("configuration_drift", "Playwright launch settings differ from approved configuration")
    elif browser != "selenium":
        metadata_path = files[0].parent / "browser-metadata.json"
        if not metadata_path.exists():
            raise InfrastructureError("invalid_artifact", "CloakBrowser version evidence missing")
        metadata = read_json(metadata_path)
        profile = policy["capabilities"]["alumnium:options"].get("profile") if policy_path.exists() else None
        required = {"launcher": "cloakbrowser", "wrapperVersion": "0.5.12", "playwrightVersion": "1.62.1",
            "build": "legacy", "tier": "free",
            "autoUpdate": False, "freshProfile": not profile, "profile": profile, "humanize": False, "window": CONFIG["window"]}
        required.update(window_requirement(window))
        if any(metadata.get(key) != value for key, value in required.items()) or not metadata.get("binaryVersion") or not re.fullmatch(r"[0-9a-f]{64}", metadata.get("binarySha256", "")):
            raise InfrastructureError("configuration_drift", "CloakBrowser version or launch settings differ from approved configuration")
    stats = list((attempt / "mcp").glob("*/token-stats.json"))
    if len(stats) != 1:
        raise InfrastructureError("invalid_artifact", "Alumnium token stats missing")
    return read_json(stats[0])


def preflight(directory, state):
    require_disk_space(directory)
    headless = state.get("browser_mode", "headless") == "headless"
    full_page_screenshots = state.get("full_page_screenshots", True)
    browser = state.get("browser", "selenium")
    mode = state.get("mcp_mode", "agentic")
    window = state.get("window", "default")
    configuration = run_configuration(full_page_screenshots, browser, mode, state.get("controller_model", CONFIG["controller"]["model"]),
        state.get("controller_reasoning", CONFIG["controller"]["reasoning"]), window)
    browser_options = {"browser": browser} if browser != "selenium" else {}
    if window != "default":
        browser_options["window"] = window
    if mode != "agentic":
        browser_options["mcp_mode"] = mode
    for key in ("controller_model", "controller_reasoning"):
        if state.get(key):
            browser_options[key] = state[key]
    index = len(state["preflights"]) + 1
    target = directory / "preflights" / f"{index:03}-{time.time_ns()}"
    target.mkdir(parents=True)
    state["preflights"].append({"path": str(target.relative_to(directory)), "status": "running", "started_at": now(), "browser_mode": "headless" if headless else "headful"})
    atomic_json(directory / "state.json", state)
    revision = source_revision()
    atomic_json(target / "revision.json", revision)
    versions = {"codex": subprocess.check_output([executable("codex"), "--version"], text=True).strip(),
                "bun": subprocess.check_output([executable("bun"), "--version"], text=True).strip(),
                "python": os.sys.version}
    atomic_json(target / "versions.json", versions)
    try:
        with (target / "source-cli.log").open("w") as output:
            source_cli = subprocess.run([executable("bun"), "./cli/src/cli/bin.ts", "--help"],
                cwd=REPO / "packages/typescript", stdout=output, stderr=subprocess.STDOUT, timeout=30)
        if source_cli.returncode:
            raise InfrastructureError("mcp_crash", f"Source CLI cannot start; see {target / 'source-cli.log'}")
        # Exercise the actual CLI/provider route and required MCP startup.
        with controlled_page() as url:
            run_controller({"website": url, "confirmed_task": "Preflight", "task_id": "preflight", "reference_length": 1}, target / "controller", preflight=True, headless=headless, full_page_screenshots=full_page_screenshots, **browser_options)
        assert_session(target / "controller")
        export_attempt(read_json(target / "controller/task.json"), target / "controller")
        evaluator = BedrockConverse(target / "evaluator")
        response = evaluator.generate([{"role": "user", "content": "Reply exactly PREFLIGHT_OK."}])[0]
        if "PREFLIGHT_OK" not in response:
            raise InfrastructureError("evaluation", "Evaluator preflight sentinel missing")
        controlled = target / browser
        controlled.mkdir()
        with controlled_page() as url:
            env = session_environment(controlled, url, headless, full_page_screenshots, browser, mode, window=window)
            atomic_json(controlled / "mcp-env.json", env)
            with (controlled / "stdout.log").open("w") as out, (controlled / "stderr.log").open("w") as err:
                result = subprocess.Popen([executable("bun"), str(ROOT / "mcp/preflight.ts"), str(controlled), os.sys.executable, "--timeout-cleanup"], cwd=REPO, stdout=out, stderr=err, start_new_session=True)
                deadline = time.monotonic() + 480
                interrupted_wait = False
                try:
                    while result.poll() is None and time.monotonic() < deadline:
                        ledger = controlled / "mcp/mcp-calls.jsonl"
                        if ledger.exists() and any(r["type"] == "started" and r["name"] == "wait" for r in read_jsonl(ledger)):
                            interrupted_wait = True
                            break
                        time.sleep(0.1)
                finally:
                    stop_process(result, controlled)
            if not interrupted_wait:
                diagnostic = (controlled / "stderr.log").read_text()
                category = classify(diagnostic)
                raise InfrastructureError(category if category not in ORDINARY else "preflight", diagnostic[-6000:])
        assert_session(controlled)
        streams = list((controlled / "mcp").glob("*/frames.jsonl"))
        records = read_jsonl(streams[0]) if len(streams) == 1 else []
        actions = {"do"} if mode == "agentic" else {"click", "type"}
        do_calls = [r for r in read_jsonl(controlled / "mcp/mcp-calls.jsonl") if r["type"] == "started" and r["name"] in actions]
        if not 2 <= len(do_calls) <= 6 or any(not any(r.get("callId") == call["callId"] and r["kind"] == "action" for r in records) for call in do_calls):
            raise InfrastructureError("invalid_artifact", "Controlled do calls lack their screenshot evidence")
        if not records or records[-1]["kind"] != "final":
            raise InfrastructureError("invalid_artifact", "Controlled final screenshot missing")
        if not any(r["kind"] == "action" and r["name"] == "wait" for r in records):
            raise InfrastructureError("invalid_artifact", "Interrupted wait action evidence missing")
        if read_json(controlled / "shutdown.json")["mcp_forced"]:
            raise InfrastructureError("preflight", "Controlled MCP did not finish graceful cleanup")
        verify_preflight_capture(streams[0].parent, records[-1], full_page_screenshots, headless)
        state["preflights"][-1].update(status="passed", source_sha256=revision["source_sha256"], finished_at=now())
        atomic_json(target / "result.json", {"status": "passed", "configuration": configuration, "browser_mode": "headless" if headless else "headful", "versions": versions})
        print(f"Preflight passed: {target}", flush=True)
    except BaseException as error:
        state["preflights"][-1].update(status="failed", error=str(error), finished_at=now())
        atomic_json(target / "result.json", {"status": "failed", "category": getattr(error, "category", "preflight"), "error": str(error)})
        raise
    finally:
        atomic_json(directory / "state.json", state)
        seal(target)


def verify_preflight_capture(directory, record, full_page_screenshots, headless):
    with Image.open(directory / record["screenshot"]) as image:
        valid_height = image.height >= 2400 if full_page_screenshots else 0 < image.height <= CONFIG["window"]["height"]
        valid_width = image.width == 1280
        if not headless and full_page_screenshots:
            # Native Selenium and Playwright full-page captures can omit the
            # visible scrollbar. Verify the real width in the viewport companion.
            viewport = record.get("viewportScreenshot")
            if not viewport:
                raise InfrastructureError("invalid_artifact", "Headful viewport companion missing")
            with Image.open(directory / viewport) as companion:
                valid_width = companion.width == 1280 and 1260 <= image.width <= 1280
        if not valid_height or not valid_width:
            mode = "full-page" if full_page_screenshots else "viewport"
            raise InfrastructureError("configuration_drift", f"Expected {mode} 1280px screenshot, got {image.size}")


@contextmanager
def controlled_page():
    html = b'''<!doctype html><html><body style="margin:0;min-height:2800px"><h1>Recorder preflight</h1>
<a href="https://example.com/hidden-url-sentinel">Example link</a>
<button onclick="this.textContent='Color changed';document.body.style.background='#dfffe5'">Change color</button>
<label>Result <input aria-label="Result"></label>
<div style="position:absolute;top:2600px">BEYOND_VIEWPORT_SENTINEL</div></body></html>'''
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def task_order(manifest):
    selected = manifest["selection"]
    return [(task_id, "pilot") for task_id in selected["pilot"]] + [
        (task_id, f"batch-{index + 1:02}") for index, tasks in enumerate(selected["batches"]) for task_id in tasks]


def configure_resume(directory, manifest, state, browser_mode=None, retry_pilot=None):
    indices = retry_pilot or []
    selected = manifest["selection"]["pilot"]
    if len(indices) != len(set(indices)) or any(index < 1 or index > len(selected) for index in indices):
        raise InfrastructureError("configuration_drift", "Retry indices must be unique pilot positions from 1 to 15")
    retry_ids = [selected[index - 1] for index in indices]
    if any(task_id not in state["completed"] for task_id in retry_ids):
        raise InfrastructureError("configuration_drift", "Retry selection must reference evaluated pilot tasks")
    if browser_mode is not None and browser_mode not in ("headless", "headful"):
        raise InfrastructureError("configuration_drift", "Unknown browser mode")
    if browser_mode is None and not retry_ids:
        return
    change = {"at": now(), "previous_browser_mode": state.get("browser_mode", "headless"),
              "browser_mode": browser_mode or state.get("browser_mode", "headless"),
              "retry_pilot": indices, "task_ids": retry_ids, "previous_active": state.get("active"),
              "revision": source_revision()}
    state.setdefault("execution_changes", []).append(change)
    state["browser_mode"] = change["browser_mode"]
    pending = state.setdefault("pending_retries", [])
    pending.extend(task_id for task_id in retry_ids if task_id not in pending)
    if pending:
        state["pilot_passed"] = False
    atomic_json(directory / "state.json", state)


def pause(directory, state, error):
    state["status"] = "paused"
    state["pause"] = {"category": getattr(error, "category", "runner_failure"), "reason": str(error),
                      "at": now(), "affected": state.get("active"), "diagnostics": str(directory)}
    state.setdefault("infrastructure_errors", []).append(state["pause"])
    manifest = read_json(directory / "manifest.json") if (directory / "manifest.json").exists() else None
    if manifest:
        state["pause"]["next_task"] = next(iter(state.get("pending_retries", [])), None) or next((task for task, _ in task_order(manifest) if task not in state["completed"]), None)
    atomic_json(directory / "state.json", state)
    print(f"PAUSED: {state['pause']['category']}: {error}", flush=True)


def run(directory, manifest, state, pilot_only=None, resuming=False, through_batch=None):
    if state["status"] == "paused" and not resuming:
        raise InfrastructureError("paused", "Campaign is paused. Use resume only after explicit user instruction.")
    if state.get("active") and not resuming:
        raise InfrastructureError("interrupted", "Unfinished task exists. Explicit resume is required.")
    if through_batch is None and resuming and not pilot_only:
        through_batch = state.get("execution_through_batch")
    if through_batch is not None and (pilot_only or not 1 <= through_batch <= len(manifest["selection"]["batches"])):
        raise InfrastructureError("selection", "Use a campaign batch boundary from 1 to 10 without --pilot-only")
    if pilot_only is None:
        pilot_only = through_batch is None and resuming and state.get("execution_scope") == "pilot"
    state.update(status="preflight", pause=None, execution_scope="pilot" if pilot_only else "batches" if through_batch else "all",
                 execution_through_batch=through_batch)
    tasks = {t["task_id"]: t for t in read_json(directory / "dataset.json")}
    try:
        preflight(directory, state)
        state.update(status="running", pause=None)
        atomic_json(directory / "state.json", state)
        order = [(task_id, "pilot") for task_id in state.get("pending_retries", [])] + task_order(manifest)
        for task_id, batch in order:
            if through_batch is not None and batch != "pilot" and int(batch.removeprefix("batch-")) > through_batch:
                break
            retrying = task_id in state.get("pending_retries", [])
            if task_id in state["completed"] and not retrying:
                continue
            if pilot_only and batch != "pilot":
                break
            if batch != "pilot" and not state["pilot_passed"]:
                validate_pilot(directory, manifest, state)
            if source_revision()["source_sha256"] != state["preflights"][-1]["source_sha256"]:
                raise InfrastructureError("configuration_drift", "Source changed since preflight; resume to record and validate the fix")
            task = tasks[task_id]
            active = state.get("active")
            reuse = active and active["task_id"] == task_id and (directory / active["attempt"] / "export/result.json").exists() and (directory / active["attempt"] / "integrity.json").exists()
            if reuse:
                policy = read_json(directory / active["attempt"] / "session-policy.json")
                reuse = policy["capabilities"]["alumnium:options"]["headless"] == (state.get("browser_mode", "headless") == "headless")
            if reuse:
                attempt = directory / active["attempt"]
                verify_seal(attempt)
            else:
                parent = directory / "attempts" / task_id
                number = len(list(parent.glob("*"))) + 1
                attempt = parent / f"{number:03}-{time.time_ns()}"
                state["active"] = {"task_id": task_id, "batch": batch, "attempt": str(attempt.relative_to(directory)), "phase": "browser"}
                atomic_json(directory / "state.json", state)
                position = manifest["selection"]["pilot"].index(task_id) + 1 if batch == "pilot" else len(state["completed"]) + 1
                target_count = len(manifest["selection"]["pilot"]) + sum(map(len, manifest["selection"]["batches"][:through_batch])) if through_batch else 15 if pilot_only else 300
                print(f"{batch} {position}/{target_count} {'retry ' if retrying else ''}{state.get('browser_mode', 'headless')} {task['level']} {task_id}", flush=True)
                try:
                    run_controller(task, attempt, headless=state.get("browser_mode", "headless") == "headless")
                    assert_session(attempt)
                    export_attempt(task, attempt)
                finally:
                    if attempt.exists():
                        seal(attempt)
            state["active"]["phase"] = "evaluation"
            existing_evaluation = state["active"].get("evaluation")
            saved_evaluation = directory / existing_evaluation if existing_evaluation else None
            evaluation = saved_evaluation if saved_evaluation and (saved_evaluation / "verdict.json").exists() and (saved_evaluation / "integrity.json").exists() else directory / "evaluations" / task_id / str(time.time_ns())
            state["active"]["evaluation"] = str(evaluation.relative_to(directory))
            atomic_json(directory / "state.json", state)
            started = time.monotonic()
            if evaluation.exists():
                verify_seal(evaluation)
                verdict = read_json(evaluation / "verdict.json")
            else:
                evaluation.mkdir(parents=True)
                atomic_json(evaluation / "revision.json", source_revision())
                try:
                    verdict = evaluate(attempt, evaluation)
                finally:
                    seal(evaluation)
            execution = read_json(attempt / "execution.json")
            failed_calls = [r for r in read_jsonl(attempt / "mcp/mcp-calls.jsonl") if r["type"] == "failed"]
            outcomes = [classify(r["error"]) for r in failed_calls]
            answer = (attempt / "final-answer.txt").read_text() if (attempt / "final-answer.txt").exists() else ""
            blocked = classify(answer) == "blocked" or "blocked" in outcomes
            if retrying:
                state.setdefault("superseded_results", []).append({"task_id": task_id, "result": state["completed"][task_id],
                    "superseded_at": now(), "replacement_attempt": str(attempt.relative_to(directory))})
                state["pending_retries"].remove(task_id)
            state["completed"][task_id] = {"status": verdict["status"], "batch": batch, "level": task["level"], "blocked": blocked,
                "attempt": str(attempt.relative_to(directory)), "evaluation": str(evaluation.relative_to(directory)),
                "browser_mode": execution.get("browser_mode", "headless"),
                "outcome": execution["outcome"], "browser_seconds": execution["duration_seconds"], "evaluation_seconds": time.monotonic() - started}
            state["active"] = None
            atomic_json(directory / "state.json", state)
            report(directory, manifest, state)
            print(f"  evaluated: {verdict['status']}", flush=True)
            if not state.get("pending_retries") and all(t in state["completed"] for t in manifest["selection"]["pilot"]) and not state["pilot_passed"]:
                validate_pilot(directory, manifest, state)
        state["status"] = "complete" if len(state["completed"]) == 300 else "batch_complete" if through_batch else "pilot_complete"
        atomic_json(directory / "state.json", state)
        if through_batch:
            print(f"Requested campaign batches through {through_batch} are complete.", flush=True)
    except BaseException as error:
        pause(directory, state, error)
        report(directory, manifest, state)
        return 2
    report(directory, manifest, state)
    return 0


def validate_pilot(directory, manifest, state):
    if state.get("pending_retries"):
        raise InfrastructureError("pilot_gate", "Requested pilot retries are not yet evaluated")
    inspected = []
    for task_id in manifest["selection"]["pilot"]:
        entry = state["completed"].get(task_id)
        if not entry or entry["status"] not in ("success", "failure"):
            raise InfrastructureError("pilot_gate", f"Missing valid pilot evaluation: {task_id}")
        attempt = directory / entry["attempt"]
        verify_seal(attempt)
        verify_seal(directory / entry["evaluation"])
        assert_session(attempt)
        result = read_json(attempt / "export/result.json")
        for step in result["action_history"]:
            verify_screenshot(attempt / "export/trajectory" / step["screenshot"])
        inspected.append({"task_id": task_id, "status": entry["status"], "steps": len(result["action_history"])})
    atomic_json(directory / "pilot-gate.json", {"passed_at": now(), "criterion": "15 valid evaluations, no critical infrastructure failures", "inspected": inspected})
    state["pilot_passed"] = True
    atomic_json(directory / "state.json", state)
    print("Pilot gate passed: all 15 tasks have valid evaluations.", flush=True)


def report(directory, manifest, state):
    entries = list(state["completed"].values())
    def rates(items):
        return {"evaluated": len(items), "successes": sum(e["status"] == "success" for e in items),
                "success_rate": sum(e["status"] == "success" for e in items) / len(items) if items else None,
                "blocked": sum(e["blocked"] for e in items), "browser_seconds": sum(e["browser_seconds"] for e in items),
                "evaluation_seconds": sum(e["evaluation_seconds"] for e in items)}
    tokens = {component: collections.Counter() for component in ("controller", "alumnium", "evaluator")}
    for entry in entries:
        attempt = directory / entry["attempt"]
        for usage in read_json(attempt / "execution.json")["controller_usage"]:
            tokens["controller"].update({k: v for k, v in (usage or {}).items() if isinstance(v, (int, float))})
        stats = assert_session(attempt)
        tokens["alumnium"].update(stats["total"])
        for request in read_json(directory / entry["evaluation"] / "requests/usage.json"):
            tokens["evaluator"].update({k: v for k, v in (request["usage"] or {}).items() if isinstance(v, (int, float))})
    all_tokens = {component: collections.Counter() for component in ("controller", "alumnium", "evaluator")}
    for path in (directory / "attempts").glob("*/*/execution.json"):
        for usage in read_json(path)["controller_usage"]:
            all_tokens["controller"].update({k: v for k, v in (usage or {}).items() if isinstance(v, (int, float))})
    for path in (directory / "attempts").glob("*/*/mcp/*/token-stats.json"):
        all_tokens["alumnium"].update(read_json(path)["total"])
    for path in (directory / "evaluations").glob("*/*/requests/usage.json"):
        for request in read_json(path):
            all_tokens["evaluator"].update({k: v for k, v in (request["usage"] or {}).items() if isinstance(v, (int, float))})
    result = {"updated_at": now(), "status": state["status"], "evaluator": CONFIG["evaluator"], "overall": rates(entries),
              "current_browser_mode": state.get("browser_mode", "headless"),
              "by_browser_mode": {mode: rates([e for e in entries if e.get("browser_mode", "headless") == mode]) for mode in ("headless", "headful")},
              "pending_retries": state.get("pending_retries", []), "superseded_results": state.get("superseded_results", []),
              "by_difficulty": {level: rates([e for e in entries if e["level"] == level]) for level in LEVELS},
              "by_batch": {batch: rates([e for e in entries if e["batch"] == batch]) for batch in ["pilot"] + [f"batch-{i:02}" for i in range(1, 11)]},
              "tokens_completed_tasks": {k: dict(v) for k, v in tokens.items()}, "pause": state["pause"],
              "tokens_all_attempts": {k: dict(v) for k, v in all_tokens.items()},
              "infrastructure_errors": state.get("infrastructure_errors", []),
              "blocked_tasks": [task_id for task_id, entry in state["completed"].items() if entry["blocked"]],
              "failed_preflights": sum(p["status"] == "failed" for p in state["preflights"]), "pending": 300 - len(entries)}
    selected = manifest["selection"]["pilot"]
    pilot_entries = [state["completed"][task_id] for task_id in selected if task_id in state["completed"]]
    result["pilot_validation"] = {"selected": len(selected), "evaluated": len(pilot_entries),
        "evaluation_coverage": len(pilot_entries) / len(selected),
        "successes": sum(e["status"] == "success" for e in pilot_entries),
        "all_successful": len(pilot_entries) == len(selected) and all(e["status"] == "success" for e in pilot_entries)}
    atomic_json(directory / "report.json", result)
    lines = ["# Online-Mind2Web campaign", "", f"State: {state['status']}. Controller: Codex on ChatGPT subscription gpt-5.6-sol. Evaluator: {CONFIG['evaluator']['provider']} {CONFIG['evaluator']['model']}, {CONFIG['evaluator']['reasoning']} reasoning.", "",
             f"Pilot evaluation coverage: {len(pilot_entries)}/{len(selected)} ({result['pilot_validation']['evaluation_coverage']:.1%}). Successful tasks: {result['pilot_validation']['successes']}/{len(selected)}.", "",
             "| Group | Evaluated | Successes | Success rate | Blocked |", "|---|---:|---:|---:|---:|"]
    for label, values in [("Overall", result["overall"]), *result["by_difficulty"].items(), *result["by_browser_mode"].items(), *result["by_batch"].items()]:
        rate = f"{values['success_rate']:.1%}" if values["success_rate"] is not None else "—"
        lines.append(f"| {label} | {values['evaluated']} | {values['successes']} | {rate} | {values['blocked']} |")
    lines += ["", f"Current browser mode: {result['current_browser_mode']}. Requested retries pending: {len(result['pending_retries'])}. Superseded evaluations preserved: {len(result['superseded_results'])}.",
              "Results use the latest evaluated attempt per task. Browser-mode groups may differ; the combined rate is not a uniform-mode baseline."]
    if state["pause"]:
        lines += ["", "Paused: " + state["pause"]["category"] + ". See state.json for diagnostics."]
    (directory / "report.md").write_text("\n".join(lines) + "\n")
    return result

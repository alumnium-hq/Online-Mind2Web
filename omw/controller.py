from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from .core import CONFIG, CONTROLLER_MODEL, CONTROLLER_REASONING, ENVIRONMENT, ORDINARY, REPO, ROOT, InfrastructureError, atomic_json, capabilities, classify, now, read_jsonl, require_disk_space, run_configuration, source_revision

TOOLS = ["start", "stop", "do", "get", "check", "wait", "fetch_accessibility_tree"]
# Direct mode exposes the native actions the agentic actor may use, plus a seconds-based wait and JavaScript.
DIRECT_ACTIONS = ["click", "drag_and_drop", "drag_slider", "execute_javascript", "hover", "navigate_back", "navigate_to_url",
    "press_key", "print_to_pdf", "scroll", "switch_to_next_tab", "switch_to_previous_tab", "type", "upload", "wait"]
DIRECT_TOOLS = ["start", "stop", "fetch_accessibility_tree", *DIRECT_ACTIONS]
MODE_TOOLS = {"agentic": TOOLS, "direct": DIRECT_TOOLS}
# The controller runs on the logged-in ChatGPT subscription; API keys must never reach Codex.
SUBSCRIPTION_BLOCKED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY")
DISABLED = ["shell_tool", "unified_exec", "multi_agent", "multi_agent_v2", "plugins", "apps", "skill_search", "hooks", "browser_use", "browser_use_external", "computer_use", "in_app_browser", "image_generation", "view_image", "workspace_dependencies", "goals", "sleep_tool", "tool_suggest", "unbounded_connection_retries"]


def executable(name):
    found = shutil.which(name)
    if not found and name == "bun":
        candidates = list((Path.home() / ".local/share/mise/installs/bun").glob("*/bin/bun"))
        found = str(sorted(candidates)[-1]) if candidates else None
    if not found:
        raise InfrastructureError("configuration_drift", f"Missing executable {name}")
    return str(Path(found).resolve())


def toml(value):
    if isinstance(value, dict):
        return "{" + ", ".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
    return json.dumps(value)


def session_environment(attempt, website, headless=True, full_page_screenshots=True, browser="selenium", mcp_mode="agentic", profile=None,
                        window="default"):
    attempt = Path(attempt).resolve()
    if window != "default" and headless:
        raise InfrastructureError("configuration_drift", "Maximized windows need a headful browser")
    environment = run_configuration(full_page_screenshots, browser, mcp_mode, window=window)["environment"]
    env = dict(environment)
    env.update({"ALUMNIUM_MCP_ARTIFACTS_DIR": str(attempt / "mcp"),
                "ALUMNIUM_STORE_DIR": str(attempt / "store"),
                "ALUMNIUM_LOG_PATH": str(attempt / "alumnium.log"),
                "OMW_MCP_STDERR_PATH": str(attempt / "mcp-stderr.log"),
                "OMW_MCP_PROCESS_PATH": str(attempt / "mcp-process.json"),
                "ALUMNIUM_MCP_SESSION_POLICY": str(attempt / "session-policy.json")})
    if profile and browser != "cloakbrowser-legacy":
        raise InfrastructureError("configuration_drift", "Persistent profiles are only approved for CloakBrowser")
    policy = {"capabilities": capabilities(website, headless, full_page_screenshots, profile, mcp_mode), "environment": environment, "maxActions": CONFIG["limits"]["primitive_actions"]}
    if browser != "selenium":
        policy["browser"] = browser
    if window != "default":
        policy["window"] = window
    atomic_json(attempt / "session-policy.json", policy)
    return env


def command(attempt, env, preflight=False, controller_model=CONTROLLER_MODEL, controller_reasoning=CONTROLLER_REASONING):
    mode = env["ALUMNIUM_MCP_MODE"]
    enabled_tools = ["start", "fetch_accessibility_tree", "stop"] if preflight else MODE_TOOLS[mode]
    config = {
        "model_provider": "openai", "forced_login_method": "chatgpt",
        "model": controller_model, "model_reasoning_effort": controller_reasoning,
        "web_search": "disabled", "project_doc_max_bytes": 0,
        "approval_policy": "never", "features.skip_host_skill_discovery": True,
        "mcp_servers.alumnium": {
            "command": os.sys.executable, "args": [str(ROOT / "omw/mcp_launch.py"), executable("bun"), str(ROOT / "mcp/bootstrap.ts"), "mcp", "--mode", mode],
            "cwd": str(REPO / "packages/typescript"), "env": env,
            "env_vars": ["AWS_ACCESS_KEY", "AWS_SECRET_KEY", "AWS_REGION_NAME"],
            "required": True, "startup_timeout_sec": 60, "tool_timeout_sec": 300,
            "enabled_tools": enabled_tools,
            "tools": {name: {"approval_mode": "approve"} for name in enabled_tools},
        },
    }
    args = [executable("codex"), "exec", "--ignore-user-config", "--strict-config", "--ephemeral", "--skip-git-repo-check", "--json", "--color", "never", "--sandbox", "read-only", "--cd", str(attempt / "workspace"), "--output-last-message", str(attempt / "final-answer.txt")]
    for key, value in config.items():
        args += ["-c", key + "=" + toml(value)]
    for feature in DISABLED:
        args += ["--disable", feature]
    # Store configuration without credentials. Provider uses env_key, never inline keys.
    atomic_json(attempt / "effective-config.json", {"codex": config, "disabled_features": DISABLED,
        "benchmark": run_configuration(env["ALUMNIUM_FULL_PAGE_SCREENSHOT"] == "true", env.get("OMW_BROWSER", "selenium"), mode, controller_model, controller_reasoning,
            env.get("OMW_WINDOW", "default"))})
    return args + ["-"]


def prompt(task, headless=True, full_page_screenshots=True, mcp_mode="agentic", profile=None):
    if mcp_mode == "direct":
        tools = (
            "You have 20 minutes and 100 primitive browser actions. "
            "Call MCP tools sequentially; wait for each call to finish before making the next. "
            "Read the id from start's returned JSON and use that exact nonempty id in all later calls. "
            "Call fetch_accessibility_tree to inspect the page. Each action tool (click, type, press_key, scroll, hover, "
            "drag_slider, drag_and_drop, navigate_to_url, navigate_back, switch tabs, wait) performs one native browser operation "
            "and returns the updated accessibility tree. Pass element_id values from the most recent tree only; "
            "IDs from an earlier tree are not valid after an action. "
            "A key acts on the currently focused control; focus the intended field first. "
            "After two actions that produce the same state, inspect the current accessibility tree and choose a different "
            "native route rather than repeating the action. ")
        verify = "Verify facts and conditions in the returned accessibility tree. Your final answer is not independent proof of completion. "
        interactions = (
            "Prefer native browser actions. Use execute_javascript only when native actions cannot operate a control; "
            "it returns no value, so verify its effect in the returned accessibility tree. Do not use it to inject answers, "
            "fabricate results, or bypass CAPTCHAs or bot checks. If a requirement still cannot be completed, preserve the visible blocker and report it. ")
    else:
        tools = (
            "You have 20 minutes and 100 primitive browser actions. Use do/get/check as needed. "
            "Call MCP tools sequentially; wait for each call to finish before making the next. "
            "Read the id from start's returned JSON and use that exact nonempty id in all later calls. The do tool cannot initialize a browser. "
            "The internal planner is disabled: use a focused action for each do call and inspect its returned changes before continuing. "
            "Name the exact native operation in do: click, type, select a named option, scroll an element into view, or press a key. "
            "A key acts on the currently focused control; focus the intended field first. "
            "A completed do with no performed tools is not progress. After two attempts that produce the same state, "
            "inspect the current accessibility tree and choose a different native route rather than repeating the action. ")
        verify = "Use get for factual retrieval and check for verifying conditions. A change summary or your final answer is not independent proof of completion. "
        interactions = (
            "Use native browser interactions only. Do not request or execute JavaScript, change DOM values, "
            "dispatch synthetic events, remove overlays, or inject answers. If native interactions cannot "
            "complete a requirement, preserve the visible blocker and report it. ")
    return (
        "Execute this browser benchmark task using only the Alumnium MCP tools. "
        "The configured Alumnium server is required to initialize before execution. "
        "Your first operation must be an actual start tool call. Do not claim the browser tools are unavailable "
        "without attempting that call and receiving a tool error. "
        "Start exactly one fresh browser using start with the following capabilities JSON string, "
        "without changing any setting:\n" + json.dumps(capabilities(task["website"], headless, full_page_screenshots, profile, mcp_mode)) +
        "\nTask (preserve dated requirements exactly):\n" + task["confirmed_task"] +
        "\nUse the specified website as the starting point. Work until the task is complete or blocked. "
        + tools +
        "For combined filters, verify every requested filter remains selected after each later selection and before finishing. "
        "For latest, most recent, first, or highest-ranked results, verify visible ordering, dates, and any relevant sort control; "
        "do not infer recency from a featured card or substitute a remembered event date. "
        "Before finishing an information task, scroll the relevant answer or ranked result into the viewport and inspect it. "
        "For playback tasks, verify the requested media is actually playing rather than only opening its page. "
        + verify +
        "Do not use shell commands, files, web search, other tools, external agents, or caches. "
        + interactions +
        "For consent dialogs, reject optional tracking, targeted advertising, and sale or sharing of personal information. "
        "Use privacy options to opt out when available; do not accept optional consent or choose an ambiguous Continue action. "
        "Before saving consent preferences, inspect the current accessibility control states: an unchecked/off switch does not enable its label, including a negatively worded opt-out label. "
        "Verify the requested opt-out is enabled before saving; do not rely only on a prose change summary. "
        "If you cannot proceed without granting that consent, report the blocker. "
        "Do not solve CAPTCHAs. If blocked, stop and report the visible blocker. "
        "Stop before any payment or legally binding submission that requires a human's final confirmation; preserve the completed form for review. "
        "Before your final answer, call stop on the browser id with save_cache=false. "
        "Do not restart a stopped browser. Keep the final answer concise and factual."
    )


def validate_event(event):
    if event.get("type") in ("error", "turn.failed"):
        message = event.get("message") or event.get("error", {}).get("message", "")
        # Subscription quota exhaustion or model capacity ends Codex and then the browser;
        # report it before capture errors (e.g. ECONNREFUSED screenshots) mask it.
        category = classify(message)
        # Codex retries transient provider errors itself; only its failed turn is final.
        if category == "usage_limit" or category == "provider_retries" and event["type"] == "turn.failed":
            raise InfrastructureError(category, message)
    item = event.get("item", {})
    kind = item.get("type")
    if kind == "mcp_tool_call":
        if item.get("server") != "alumnium" or item.get("tool") not in {*TOOLS, *DIRECT_TOOLS}:
            raise InfrastructureError("unexpected_tool", f"Unexpected MCP tool: {item.get('server')}/{item.get('tool')}")
        if item.get("error"):
            message = item["error"].get("message", str(item["error"]))
            category = "mcp_approval" if "approval" in message.lower() else "mcp_crash"
            raise InfrastructureError(category, message)
    elif kind and kind not in ("agent_message", "reasoning", "todo_list", "error"):
        raise InfrastructureError("unexpected_tool", f"Unexpected Codex item type: {kind}")


def parse_events(path, validate=True):
    events = read_jsonl(path)
    if validate:
        for event in events:
            validate_event(event)
    completed = [e for e in events if e.get("type") == "turn.completed"]
    failures = [e for e in events if e.get("type") in ("error", "turn.failed")]
    return {"completed": bool(completed), "usage": [e.get("usage") for e in completed], "failures": failures,
            "mcp_calls": [e["item"] for e in events if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "mcp_tool_call"]}


def signal_process(pid, sig, group=False):
    try:
        (os.killpg if group else os.kill)(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS refuses to signal a group that only holds an unreaped zombie,
        # e.g. Codex exiting on a provider error just before shutdown. Our
        # controller and MCP processes each lead their own group (pid == pgid).
        if group_running(pid):
            raise


def group_running(pgid):
    # A stopped controller cannot reap MCP yet. Zombies cannot write artifacts.
    rows = subprocess.check_output(["ps", "-axo", "pgid=,stat="], text=True)
    return any(int(group) == pgid and not state.startswith("Z")
               for group, state in (row.split() for row in rows.splitlines()))


def stop_process(process, attempt, grace=120):
    started = time.monotonic()
    interrupted = process.poll() is None
    cleanup_interrupted = False
    def defer_interrupt(*args):
        nonlocal cleanup_interrupted
        cleanup_interrupted = True
    previous_interrupt = signal.signal(signal.SIGINT, defer_interrupt)
    if interrupted:
        # Freeze controller decisions without closing MCP's pipes or killing Chrome.
        signal_process(process.pid, signal.SIGSTOP, group=True)
    forced = False
    mcp_path = attempt / "mcp-process.json"
    try:
        if mcp_path.exists():
            mcp = json.loads(mcp_path.read_text())
            if mcp["pid"] != mcp["pgid"] or mcp["pgid"] == process.pid:
                raise InfrastructureError("configuration_drift", "MCP process group is not isolated")
            if group_running(mcp["pgid"]):
                # Signal only MCP. Its exit hook drains the active call, saves stats
                # and final evidence, then quits the browser itself.
                signal_process(mcp["pid"], signal.SIGTERM)
                deadline = time.monotonic() + grace
                while group_running(mcp["pgid"]) and time.monotonic() < deadline:
                    time.sleep(0.2)
                forced = group_running(mcp["pgid"])
                if forced:
                    signal_process(mcp["pgid"], signal.SIGKILL, group=True)
                    deadline = time.monotonic() + 10
                    while group_running(mcp["pgid"]) and time.monotonic() < deadline:
                        time.sleep(0.2)
                    if group_running(mcp["pgid"]):
                        raise InfrastructureError("cleanup_timeout", "MCP descendants survived forced shutdown")
    finally:
        try:
            if interrupted:
                signal_process(process.pid, signal.SIGKILL, group=True)
                process.wait(timeout=10)
            atomic_json(attempt / "shutdown.json", {"finished_at": now(), "duration_seconds": time.monotonic() - started,
                        "controller_interrupted": interrupted, "cleanup_interrupted": cleanup_interrupted,
                        "mcp_forced": forced, "grace_seconds": grace})
        finally:
            signal.signal(signal.SIGINT, previous_interrupt)
    if forced:
        raise InfrastructureError("cleanup_timeout", "MCP did not finish evidence cleanup within its grace period")
    if cleanup_interrupted:
        raise InfrastructureError("interrupted", "Runner interrupted during cleanup; evidence was drained before stopping")


def run_controller(task, attempt, preflight=False, headless=True, full_page_screenshots=True, browser="selenium", mcp_mode="agentic",
                   controller_model=CONTROLLER_MODEL, controller_reasoning=CONTROLLER_REASONING, profile=None, window="default"):
    attempt = Path(attempt).resolve()
    require_disk_space(attempt)
    attempt.mkdir(parents=True, exist_ok=False)
    (attempt / "workspace").mkdir()
    env = session_environment(attempt, task["website"], headless, full_page_screenshots, browser, mcp_mode,
        profile if browser == "cloakbrowser-legacy" else None, window)
    profile = profile if browser == "cloakbrowser-legacy" else None
    args = command(attempt, env, preflight=preflight, controller_model=controller_model, controller_reasoning=controller_reasoning)
    revision = source_revision()
    atomic_json(attempt / "revision.json", revision)
    atomic_json(attempt / "evidence-config.json", {"granularity": "mcp-call", "action_source": "codex-transcript",
        "before_screenshot": "previous-frame", "recorder": "benchmark-local",
        "screenshot_mode": "full-page" if full_page_screenshots else "viewport",
        "viewport_companion": full_page_screenshots, "capture_version": 2})
    atomic_json(attempt / "task.json", task)
    instruction = (
        "Perform an MCP preflight. Call Alumnium start exactly once with this exact capabilities JSON string: "
        + json.dumps(capabilities(task["website"], headless, full_page_screenshots, mcp_mode=env["ALUMNIUM_MCP_MODE"]))
        + ". Read the id string in start's returned JSON. Pass that exact id as the required id argument "
        "to fetch_accessibility_tree. Then call stop with the same id and save_cache=false. "
        "Never omit id or call start again. Use only those three calls, sequentially, "
        "and reply PREFLIGHT_OK after all three succeed."
    ) if preflight else prompt(task, headless, full_page_screenshots, mcp_mode, profile)
    (attempt / "prompt.txt").write_text(instruction)
    start = time.monotonic()
    reason = None
    critical = None
    event_offset = 0
    carry = ""
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("ALUMNIUM_") and k not in SUBSCRIPTION_BLOCKED_ENV}
    with (attempt / "codex-events.jsonl").open("w") as out, (attempt / "codex-stderr.log").open("w") as err:
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                   env=child_env, start_new_session=True, text=True)
        process.stdin.write(instruction)
        process.stdin.close()
        atomic_json(attempt / "process.json", {"pid": process.pid, "started_at": now()})
        try:
            while process.poll() is None:
                require_disk_space(attempt, minimum_bytes=256 * 1024 ** 2)
                if time.monotonic() - start > (180 if preflight else CONFIG["limits"]["seconds"]):
                    reason = "time_limit"
                    break
                with (attempt / "codex-events.jsonl").open() as stream:
                    stream.seek(event_offset)
                    carry += stream.read()
                    event_offset = stream.tell()
                lines = carry.split("\n")
                carry = lines.pop()
                for line in lines:
                    if line:
                        validate_event(json.loads(line))
                ledger = attempt / "mcp/mcp-calls.jsonl"
                if ledger.exists():
                    for record in read_jsonl(ledger):
                        if record["type"] == "failed":
                            category = classify(record["error"])
                            if category not in ORDINARY:
                                raise InfrastructureError(category, record["error"])
                time.sleep(1)
        except BaseException as error:
            if isinstance(error, InfrastructureError):
                critical = error
            elif isinstance(error, KeyboardInterrupt):
                critical = InfrastructureError("interrupted", "Runner interrupted; explicit resume required")
            else:
                critical = InfrastructureError("invalid_artifact", str(error))
        finally:
            try:
                stop_process(process, attempt)
            except InfrastructureError as error:
                critical = critical or error
    parsed = parse_events(attempt / "codex-events.jsonl", validate=critical is None)
    metadata = {"duration_seconds": time.monotonic() - start, "exit_code": process.returncode,
                "outcome": critical.category if critical else reason or "completed", "controller_usage": parsed["usage"],
                "browser_mode": "headless" if headless else "headful",
                "full_page_screenshots": full_page_screenshots, "finished_at": now()}
    if browser != "selenium":
        metadata["browser"] = browser
    if mcp_mode != "agentic":
        metadata["mcp_mode"] = mcp_mode
    if controller_model != CONTROLLER_MODEL:
        metadata["controller_model"] = controller_model
    if controller_reasoning != CONTROLLER_REASONING:
        metadata["controller_reasoning"] = controller_reasoning
    if profile:
        metadata["profile"] = profile
    atomic_json(attempt / "execution.json", metadata)
    if critical:
        raise critical
    for record in read_jsonl(attempt / "mcp/mcp-calls.jsonl") if (attempt / "mcp/mcp-calls.jsonl").exists() else []:
        if record["type"] == "failed" and classify(record["error"]) not in ORDINARY:
            raise InfrastructureError(classify(record["error"]), record["error"])
    if not reason and (process.returncode != 0 or not parsed["completed"]):
        diagnostic = json.dumps(parsed["failures"]) + (attempt / "codex-stderr.log").read_text()
        startup_failed = "required MCP servers failed to initialize" in diagnostic
        mcp_stderr = attempt / "mcp-stderr.log"
        if startup_failed and mcp_stderr.exists():
            diagnostic = mcp_stderr.read_text()
        category = "mcp_crash" if startup_failed else classify(diagnostic)
        # Provider /models payloads can be large. Preserve it raw without burying the actual error.
        lines = [line for line in diagnostic.splitlines() if any(word in line.lower() for word in ("error", "failed", "syntax", "cannot"))]
        summary = "\n".join(lines[-8:]) or diagnostic[-1500:]
        raise InfrastructureError(category if category not in ORDINARY else "controller_failure", summary)
    if preflight:
        if "PREFLIGHT_OK" not in (attempt / "final-answer.txt").read_text():
            raise InfrastructureError("controller_failure", "Controller preflight did not return its sentinel")
        if [call["tool"] for call in parsed["mcp_calls"]] != ["start", "fetch_accessibility_tree", "stop"]:
            raise InfrastructureError("controller_failure", "Controller preflight did not exercise start, observe, and stop")
    else:
        try:
            assert_browser_started(parsed)
        except InfrastructureError as error:
            metadata["outcome"] = error.category
            atomic_json(attempt / "execution.json", metadata)
            raise
    return metadata


def assert_browser_started(parsed):
    from .transcript import rejected_before_execution
    # Schema validation runs before the recorder and cannot create a browser.
    # Keep these errors in the raw transcript without counting extra sessions.
    starts = [call for call in parsed["mcp_calls"] if call["tool"] == "start"
              and not rejected_before_execution(call)]
    if not starts:
        raise InfrastructureError("controller_failure", "Controller ended without attempting the required Alumnium start call")
    if len(starts) != 1:
        raise InfrastructureError("configuration_drift", f"Expected one start call, got {len(starts)}")

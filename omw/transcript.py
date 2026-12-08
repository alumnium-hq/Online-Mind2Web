"""Join MCP-call screenshots with factual tool results from Codex JSON events."""

import json
import shutil
from pathlib import Path

import jsonschema
from .controller import DIRECT_ACTIONS
from .core import ROOT, InfrastructureError, atomic_json, read_json, read_jsonl
from .evidence import verify_screenshot


# The MCP server applies these schema defaults before invoking the recorder;
# Codex preserves the original arguments, which may omit them.
MCP_DEFAULTS = {"do": {"vision": False}, "get": {"vision": False}, "check": {"vision": False},
    "stop": {"save_cache": False}, "wait": {"timeout": 10}}


def effective_arguments(name, arguments):
    if not isinstance(arguments, dict):
        raise InfrastructureError("invalid_artifact", "MCP arguments must be an object")
    return {**MCP_DEFAULTS.get(name, {}), **arguments}


# Direct-mode MCP parameters, renamed back to the actor's tool argument names.
DIRECT_PARAMETERS = {"element_id": "id", "from_element_id": "from_id", "to_element_id": "to_id"}


def direct_action(item):
    """Describe one direct-mode tool call the way agentic performed_steps name actor tools."""
    executed = item.get("executed_arguments", item["arguments"])
    arguments = {DIRECT_PARAMETERS.get(key, key): value for key, value in executed.items() if key != "id"}
    name = "".join(part.capitalize() for part in item["tool"].split("_")) + "Tool"
    return f"{name}({', '.join(f'{key}={value!r}' for key, value in arguments.items())})"


def direct_call(name, arguments):
    # Agentic wait takes a condition (`for`); the direct actor wait takes `seconds`.
    return name in DIRECT_ACTIONS and (name != "wait" or "seconds" in (arguments or {}))


def rejected_before_execution(item):
    if item.get("tool") not in {"start", "do", "get", "check", "wait", "stop", "fetch_accessibility_tree", *DIRECT_ACTIONS}:
        return False
    response = item.get("result") or {}
    if item.get("status") != "failed" and not response.get("isError"):
        return False
    text = "\n".join(part.get("text", "") for part in response.get("content", []) if part.get("type") == "text")
    return text.startswith(f"MCP error -32602: Input validation error: Invalid arguments for tool {item['tool']}:")


def transcript_calls(attempt, ledger, rejected=None):
    items = {}
    for event in read_jsonl(attempt / "codex-events.jsonl"):
        item = event.get("item", {})
        if item.get("type") == "mcp_tool_call":
            if item.get("server") != "alumnium" or not item.get("id"):
                raise InfrastructureError("invalid_artifact", "Unexpected MCP transcript item")
            items[item["id"]] = item
    calls = []
    previous = None
    for item in items.values():
        if rejected_before_execution(item):
            if rejected is not None:
                rejected.append({"after_codex_item_id": previous, "item": item})
        else:
            calls.append(item)
            previous = item["id"]
    started = [record for record in ledger if record["type"] == "started"]
    if len(calls) != len(started):
        raise InfrastructureError("invalid_artifact", "Codex transcript and MCP call counts disagree")
    result = {}
    remaining = list(calls)
    for record in started:
        # Codex may submit calls together and report their completions in a
        # different order. The recorder executes them sequentially; match the
        # actual tool and arguments rather than assuming completion order.
        match = next((index for index, item in enumerate(remaining)
            if item["tool"] == record["name"] and same_arguments(item["tool"], item.get("arguments"), record["input"])), None)
        if match is None:
            raise InfrastructureError("invalid_artifact", "Codex transcript and MCP call arguments disagree")
        item = remaining.pop(match)
        if direct_call(item["tool"], record["input"]):
            # Report what the server executed, not parameters it ignored.
            item = {**item, "executed_arguments": record["input"]}
        result[record["callId"]] = item
    return result


def same_arguments(name, requested, executed):
    requested, executed = effective_arguments(name, requested), effective_arguments(name, executed)
    if direct_call(name, executed):
        # Direct tool schemas drop parameters the actor tool does not have
        # (e.g. scroll direction); everything that ran must match the request.
        requested = {key: value for key, value in requested.items() if key in executed}
    return requested == executed


def call_result(item, status):
    name = item["tool"]
    if status == "FAILED":
        return f"MCP {name} failed; internal action details unavailable | FAILED", "FAILED"
    response = item.get("result")
    if not response:
        return f"MCP {name} completed; controller response unavailable | SUCCESS", "SUCCESS"
    if response.get("isError"):
        raise InfrastructureError("invalid_artifact", "Failed MCP response conflicts with successful frame")
    if name == "do":
        try:
            text = "\n".join(part["text"] for part in response["content"] if part["type"] == "text")
            payload = json.loads(text)
            steps = payload["performed_steps"]
            if not isinstance(steps, list):
                raise ValueError("performed_steps must be a list")
            tools = []
            for step in steps:
                if not isinstance(step["tools"], list) or not all(isinstance(tool, str) for tool in step["tools"]):
                    raise ValueError("tools must be a list of executed tool strings")
                tools.extend(step["tools"])
        except (ValueError, KeyError, TypeError) as error:
            raise InfrastructureError("invalid_artifact", f"Malformed performed_steps: {error}") from error
        # Only executor-produced tool strings; never goal, step name, changes,
        # explanation, or the controller's final-answer claims.
        return ("; ".join(tools) if tools else "MCP do completed; no primitive actions reported") + " | SUCCESS", "SUCCESS"
    if direct_call(name, item["arguments"]):
        # The tool result is the executed actor call; the appended accessibility tree is not an action claim.
        return direct_action(item) + " | SUCCESS", "SUCCESS"
    if name == "wait":
        payload = response_payload(response, name)
        wait_for = item["arguments"].get("for")
        if isinstance(wait_for, (int, float)) and not isinstance(wait_for, bool):
            seconds = payload.get("waited_seconds")
            if seconds != max(1, min(30, int(wait_for))) or isinstance(seconds, bool):
                raise InfrastructureError("invalid_artifact", "Wait duration response conflicts with request")
            return f"MCP wait elapsed {seconds} seconds | SUCCESS", "SUCCESS"
        if not isinstance(wait_for, str) or payload.get("condition") != wait_for:
            raise InfrastructureError("invalid_artifact", "Wait condition response conflicts with request")
        if payload.get("status") == "timeout":
            return "MCP wait condition timed out | FAILED", "FAILED"
        if payload.get("status") == "met":
            # A model's assertion is not independent factual browser evidence.
            # Preserve it in the transcript, but do not turn its requested
            # condition or explanation into an action-history success claim.
            return "MCP wait condition check returned met; verify screenshots | SUCCESS", "SUCCESS"
        raise InfrastructureError("invalid_artifact", "Unrecognized wait condition outcome")
    if name == "check":
        payload = response_payload(response, name)
        if payload.get("result") == "failure":
            return "MCP check returned false | FAILED", "FAILED"
        if payload.get("result") == "success":
            return "MCP check returned true; verify screenshots | SUCCESS", "SUCCESS"
        raise InfrastructureError("invalid_artifact", "Unrecognized check outcome")
    return f"MCP {name} completed | SUCCESS", "SUCCESS"


def response_payload(response, name):
    try:
        text = "\n".join(part["text"] for part in response["content"] if part["type"] == "text")
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("response must be an object")
        return payload
    except (ValueError, KeyError, TypeError) as error:
        raise InfrastructureError("invalid_artifact", f"Malformed {name} outcome: {error}") from error


def export_transcript_attempt(task, attempt, stream):
    attempt, stream = Path(attempt), Path(stream)
    records = read_jsonl(stream)
    if not records or records[0]["kind"] != "initial" or records[-1]["kind"] != "final":
        raise InfrastructureError("invalid_artifact", "Initial/final MCP-call evidence missing")
    ledger = read_jsonl(attempt / "mcp/mcp-calls.jsonl")
    rejected = []
    calls = transcript_calls(attempt, ledger, rejected)
    outcomes = {record["callId"]: record["type"] for record in ledger if record["type"] in ("completed", "failed")}
    answer_path = attempt / "final-answer.txt"
    answer = answer_path.read_text() if answer_path.exists() else None
    trajectory = attempt / "export/trajectory"
    trajectory.mkdir(parents=True, exist_ok=True)
    steps, mappings = [], []
    previous = None
    previous_export = None
    pending_rejections = {}
    for rejected_call in rejected:
        # Validation can reject a call before start opens a browser. There is
        # no screenshot for that event: retain it in the metadata and raw
        # transcript rather than inventing a browser state in the trajectory.
        if rejected_call["after_codex_item_id"] is not None:
            pending_rejections.setdefault(rejected_call["after_codex_item_id"], []).append(rejected_call["item"])
    for index, frame in enumerate(records):
        if frame["step"] != index or frame.get("beforeScreenshot") != previous or frame.get("granularity") != "mcp-call":
            raise InfrastructureError("invalid_artifact", f"Invalid screenshot mapping at frame {index}")
        source = (stream.parent / frame["screenshot"]).resolve()
        if not source.is_relative_to(stream.parent.resolve()):
            raise InfrastructureError("invalid_artifact", "Screenshot outside attempt")
        verify_screenshot(source)
        step_index = len(steps)
        screenshot = f"{step_index:04}.png"
        shutil.copyfile(source, trajectory / screenshot)
        item = calls.get(frame.get("callId"))
        status = frame["status"]
        if frame["kind"] == "initial":
            action = "OBSERVE INITIAL"
        elif frame["kind"] == "final":
            action = "TASK_COMPLETE -> ANSWER: " + answer if answer is not None else "OBSERVE FINAL"
        else:
            if item is None or item["tool"] != frame["name"] or frame["callId"] not in outcomes:
                raise InfrastructureError("invalid_artifact", f"No matching transcript result for frame {index}")
            if outcomes[frame["callId"]] == "failed":
                status = "FAILED"
            action, status = call_result(item, status)
        steps.append({"step": step_index, "screenshot": screenshot, "action": action, "thought": None,
            "url": frame["url"], "action_status": status})
        mappings.append({"step": step_index, "frame": index, "view": "primary", "call_id": frame.get("callId"), "codex_item_id": item["id"] if item else None,
            "source_screenshot": str(source.relative_to(attempt)), "before_screenshot": previous_export,
            "after_screenshot": screenshot, "settled": frame.get("settled")})
        if frame.get("viewportScreenshot"):
            viewport = (stream.parent / frame["viewportScreenshot"]).resolve()
            if not viewport.is_relative_to(stream.parent.resolve()):
                raise InfrastructureError("invalid_artifact", "Viewport screenshot outside attempt")
            verify_screenshot(viewport)
            viewport_index = len(steps)
            viewport_screenshot = f"{viewport_index:04}.png"
            shutil.copyfile(viewport, trajectory / viewport_screenshot)
            steps.append({"step": viewport_index, "screenshot": viewport_screenshot,
                "action": "OBSERVE VIEWPORT", "thought": None, "url": frame["url"], "action_status": status})
            mappings.append({"step": viewport_index, "frame": index, "view": "viewport", "call_id": frame.get("callId"),
                "codex_item_id": item["id"] if item else None, "source_screenshot": str(viewport.relative_to(attempt)),
                "before_screenshot": previous_export, "after_screenshot": viewport_screenshot,
                "primary_screenshot": screenshot, "settled": frame.get("settled")})
        previous = frame["screenshot"]
        previous_export = screenshot
        # The MCP server rejects malformed arguments before the recorder or
        # browser executes. Preserve these failed calls using the previous
        # captured state, explicitly identified as reused rather than new.
        for rejected_item in pending_rejections.pop(item["id"] if item else None, []):
            rejected_index = len(steps)
            rejected_screenshot = f"{rejected_index:04}.png"
            shutil.copyfile(source, trajectory / rejected_screenshot)
            steps.append({"step": rejected_index, "screenshot": rejected_screenshot,
                "action": f"MCP {rejected_item['tool']} rejected invalid arguments before execution; no browser action | FAILED",
                "thought": None, "url": frame["url"], "action_status": "FAILED"})
            mappings.append({"step": rejected_index, "frame": index, "view": "reused_previous",
                "call_id": None, "codex_item_id": rejected_item["id"],
                "source_screenshot": str(source.relative_to(attempt)),
                "before_screenshot": screenshot, "after_screenshot": rejected_screenshot,
                "reused_browser_state": True, "settled": frame.get("settled")})
    if pending_rejections:
        raise InfrastructureError("invalid_artifact", "Rejected calls have no matching captured browser state")
    result = {"schema_version": "online-mind2web-v2", "task": task["confirmed_task"], "task_id": task["task_id"],
        "reference_length": task["reference_length"], "agent_final_answer": answer, "action_history": steps}
    jsonschema.validate(result, read_json(ROOT / "vendor/schema_v2.json"), format_checker=jsonschema.FormatChecker())
    atomic_json(attempt / "export/result.json", result)
    atomic_json(attempt / "export/evidence-map.json", {"granularity": "mcp-call", "action_source": "codex-transcript", "frames": mappings,
        "rejected_calls": [{"codex_item_id": entry["item"]["id"], "tool": entry["item"]["tool"],
            "arguments": entry["item"]["arguments"], "result": entry["item"]["result"],
            "browser_executed": False, "before_browser_start": entry["after_codex_item_id"] is None} for entry in rejected]})
    return result

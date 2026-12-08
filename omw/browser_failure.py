"""Identify sealed failed browser sessions that can consume one retry slot."""

from pathlib import Path

from .core import ALUMNIUM_MODELS, read_json, read_jsonl, verify_seal


def browser_failure_reason(category, reason, attempt):
    attempt = Path(attempt)
    if not all((attempt / name).exists() for name in (
        "integrity.json", "execution.json", "shutdown.json", "mcp-process.json", "mcp/mcp-calls.jsonl",
    )):
        return None
    verify_seal(attempt)
    execution = read_json(attempt / "execution.json")
    shutdown = read_json(attempt / "shutdown.json")
    if shutdown.get("cleanup_interrupted") or execution["outcome"] == "interrupted":
        return None
    ledger = read_jsonl(attempt / "mcp/mcp-calls.jsonl")
    started_browser = any(call["name"] == "start" and call["type"] == "completed" for call in ledger)
    registered = list((attempt / "mcp").glob("*/effective-session.json"))
    initialized_capture = False
    full_page_session = False
    if len(registered) == 1 and (attempt / "mcp/action-count.json").exists():
        session = read_json(registered[0])
        actions = read_json(attempt / "mcp/action-count.json")
        initialized_capture = (session.get("model") in ALUMNIUM_MODELS
            and session.get("driver") in {"SeleniumDriver", "CdpDriver", "PlaywrightDriver"}
            and session.get("mode") in ("agentic", "direct") and session.get("planner") is False
            and session.get("excludeAttributes") == ["url"]
            and isinstance(session.get("fullPageScreenshot"), bool)
            and actions.get("primitive_actions") == 1 and actions.get("maximum") == 100)
        full_page_session = (session.get("model") in ALUMNIUM_MODELS
            and session.get("driver") in {"SeleniumDriver", "CdpDriver", "PlaywrightDriver"}
            and session.get("mode") in ("agentic", "direct") and session.get("planner") is False
            and session.get("excludeAttributes") == ["url"]
            and session.get("fullPageScreenshot") is True
            and actions.get("maximum") == 100
            and isinstance(actions.get("primitive_actions"), int)
            and 1 <= actions["primitive_actions"] <= 100)
    # Chromium rejects virtualized documents whose scroll height exceeds its
    # capture limit. This is a known native capability failure, not evidence
    # corruption: keep full-page mode and consume the bounded browser slot.
    capture_limit = (category == "invalid_artifact" and execution["outcome"] == "invalid_artifact"
        and full_page_session and "Page is too large." in reason
        and any(call["type"] == "failed" and native_capture_limit(call.get("error", "")) for call in ledger))
    if capture_limit:
        return "Chromium refused the full-page screenshot because the document exceeds its native capture size limit."
    if not started_browser:
        if (initialized_capture and category == "mcp_crash"
                and execution["outcome"] == "mcp_crash" and shutdown.get("mcp_forced") is True
                and "timed out awaiting tools/call after 300s" in reason
                and any(call["name"] == "start" and call["type"] == "started" for call in ledger)):
            return "The browser was initialized, but its initial screenshot timed out and cleanup required forced shutdown."
        return None
    started = {call["callId"] for call in ledger if call["type"] == "started"}
    ended = {call["callId"] for call in ledger if call["type"] in ("completed", "failed")}
    crashed = [call for call in ledger if call["type"] == "failed" and any(
        marker in call.get("error", "").lower() for marker in (
            "tab crashed", "chrome not reachable", "session deleted", "invalid session id",
            "target page, context or browser has been closed",
        ))]
    if (crashed and category in {"browser_crash", "invalid_artifact"}
            and execution["outcome"] == category):
        return "The browser crashed after startup; its incomplete evidence cannot be evaluated."
    if not started - ended:
        return None
    if (category == "mcp_crash" and execution["outcome"] == "mcp_crash"
            and "timed out awaiting tools/call after 300s" in reason
            and shutdown.get("mcp_forced") is True):
        return "A browser call timed out after startup and cleanup required forced shutdown."
    if (category == "cleanup_timeout" and execution["outcome"] == "cleanup_timeout"
            and shutdown.get("mcp_forced") is True):
        return "The browser stopped responding and could not finish cleanup within its grace period."
    if (category == "invalid_artifact" and reason == "Alumnium token stats missing"
            and execution["outcome"] == "completed"
            and not list((attempt / "mcp").glob("*/token-stats.json"))):
        frames = [row for path in (attempt / "mcp").glob("*/frames.jsonl") for row in read_jsonl(path)]
        if frames and not any(row["kind"] == "final" for row in frames):
            return "The controller ended with an unfinished browser call, no final screenshot, and no token statistics."
    return None


def native_capture_limit(message):
    return ("INVALID_ARTIFACT: screenshot" in message and "Page is too large." in message
        and ("unhandled inspector error" in message or "Page.captureScreenshot" in message))

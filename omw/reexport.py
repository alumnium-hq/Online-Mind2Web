"""Rebuild an export in a new sealed copy of existing browser evidence."""

import shutil
import time
import json
from datetime import datetime
from pathlib import Path

from .core import ROOT, InfrastructureError, atomic_json, digest, now, read_json, read_jsonl, seal, source_revision, verify_seal
from .individual import create_output, validate_attempt
from .campaign import assert_session
from .judge import export_attempt


def validate_drained_evidence(attempt):
    """Require initial/final screenshots and a fully drained browser ledger."""
    stream, = (attempt / "mcp").glob("*/frames.jsonl")
    frames = read_jsonl(stream)
    ledger = read_jsonl(attempt / "mcp/mcp-calls.jsonl")
    started = {entry["callId"] for entry in ledger if entry["type"] == "started"}
    ended = {entry["callId"] for entry in ledger if entry["type"] in ("completed", "failed")}
    captured = {frame["callId"] for frame in frames if frame.get("callId")}
    if not frames or frames[0]["kind"] != "initial" or frames[-1]["kind"] != "final" or not started or started != ended or started != captured:
        raise InfrastructureError("invalid_artifact", "Recovery requires initial/final screenshots and a drained action ledger")
    from .transcript import transcript_calls
    transcript_calls(attempt, ledger)
    return {"final_frame_timestamp": frames[-1]["timestamp"], "all_mcp_calls_drained": True,
        "supplementary_trace_used_by_judge": False}


def validate_cleanup_evidence(attempt):
    """Allow an explicit recovery only after the recorder drained every call."""
    execution = read_json(attempt / "execution.json")
    shutdown = read_json(attempt / "shutdown.json")
    if execution["outcome"] != "cleanup_timeout" or not shutdown.get("mcp_forced") or shutdown.get("cleanup_interrupted"):
        raise InfrastructureError("invalid_artifact", "Cleanup recovery requires a recorded cleanup timeout after forced shutdown")
    return {"category": "cleanup_timeout", "execution_outcome_preserved": True, **validate_drained_evidence(attempt)}


def validate_start_count_evidence(attempt):
    """Recover a counting error only when one browser actually started."""
    from .controller import assert_browser_started, parse_events
    from .transcript import rejected_before_execution
    execution = read_json(attempt / "execution.json")
    shutdown = read_json(attempt / "shutdown.json")
    if (execution["outcome"] != "configuration_drift" or shutdown.get("mcp_forced")
            or shutdown.get("cleanup_interrupted") or shutdown.get("controller_interrupted")):
        raise InfrastructureError("invalid_artifact", "Start-count recovery requires a completed controller and browser cleanup")
    parsed = parse_events(attempt / "codex-events.jsonl")
    starts = [call for call in parsed["mcp_calls"] if call["tool"] == "start"]
    rejected = [call for call in starts if rejected_before_execution(call)]
    if not parsed["completed"] or not rejected:
        raise InfrastructureError("invalid_artifact", "Start-count recovery requires rejected start arguments and a completed controller")
    assert_browser_started(parsed)
    ledger = read_jsonl(attempt / "mcp/mcp-calls.jsonl")
    if sum(call["type"] == "started" and call["name"] == "start" for call in ledger) != 1:
        raise InfrastructureError("invalid_artifact", "Start-count recovery requires exactly one recorded browser start")
    return {"category": "configuration_drift", "reason": "Schema-rejected start calls were counted as browser sessions",
        "execution_outcome_preserved": True, "rejected_start_calls": len(rejected),
        "actual_browser_starts": 1, **validate_drained_evidence(attempt)}


def validate_jsonl_reader_evidence(attempt):
    """Recover only a completed session rejected by the old Unicode reader."""
    from .controller import assert_browser_started, parse_events
    if (attempt / "execution.json").exists():
        raise InfrastructureError("invalid_artifact", "JSONL reader recovery requires missing execution metadata")
    raw = (attempt / "codex-events.jsonl").read_text()
    try:
        [json.loads(line) for line in raw.splitlines() if line]
    except ValueError:
        pass
    else:
        raise InfrastructureError("invalid_artifact", "Old JSONL reader failure cannot be reproduced")
    parsed = parse_events(attempt / "codex-events.jsonl")
    shutdown = read_json(attempt / "shutdown.json")
    if not parsed["completed"] or parsed["failures"] or any(shutdown.get(key, True)
            for key in ("mcp_forced", "cleanup_interrupted", "controller_interrupted")):
        raise InfrastructureError("invalid_artifact", "JSONL reader recovery requires completed controller and cleanup")
    assert_browser_started(parsed)
    duration = (datetime.fromisoformat(shutdown["finished_at"])
        - datetime.fromisoformat(read_json(attempt / "process.json")["started_at"])).total_seconds()
    if duration < 0:
        raise InfrastructureError("invalid_artifact", "Saved process and cleanup timestamps are inconsistent")
    return {"category": "invalid_artifact", "reason": "Old JSONL reader split valid Unicode characters inside strings",
        "original_execution_metadata_missing": True, "controller_completed": True,
        "controller_usage": parsed["usage"], "duration_seconds": duration,
        "duration_source": "saved process start to cleanup completion (wall clock)",
        **validate_drained_evidence(attempt)}


def reexport_attempt(attempt, output=None, recover_cleanup=False, recover_start_count=False, recover_jsonl_reader=False):
    attempt = Path(attempt).resolve()
    recovery = None
    if sum((recover_cleanup, recover_start_count, recover_jsonl_reader)) > 1:
        raise InfrastructureError("invalid_artifact", "Choose one explicit evidence recovery reason")
    if (attempt / "export/result.json").exists():
        task = validate_attempt(attempt)
    else:
        # A completed browser can be sealed even when its exporter fails.
        # Repair only a fresh copy; the original incomplete export stays intact.
        verify_seal(attempt)
        assert_session(attempt)
        if recover_cleanup:
            recovery = validate_cleanup_evidence(attempt)
        elif recover_start_count:
            recovery = validate_start_count_evidence(attempt)
        elif recover_jsonl_reader:
            recovery = validate_jsonl_reader_evidence(attempt)
        elif read_json(attempt / "execution.json")["outcome"] in {"time_limit", "action_limit"}:
            shutdown = read_json(attempt / "shutdown.json")
            if shutdown.get("mcp_forced") or shutdown.get("cleanup_interrupted"):
                raise InfrastructureError("invalid_artifact", "Limited-task recovery requires completed browser cleanup")
            recovery = {"category": read_json(attempt / "execution.json")["outcome"],
                "execution_outcome_preserved": True, **validate_drained_evidence(attempt)}
        elif read_json(attempt / "execution.json")["outcome"] != "completed":
            raise InfrastructureError("invalid_artifact", "Missing export can only be recovered from completed browser evidence")
        task = read_json(attempt / "task.json")
    directory = create_output(output, ROOT / "runs/reexports" / task["task_id"] / str(time.time_ns()))
    source_seal = digest(attempt / "integrity.json")
    try:
        # Only the root export and integrity manifest are replaced. Native
        # images, session transcript, browser timing, and source revision stay
        # byte-for-byte identical to the original browser attempt.
        for source in attempt.iterdir():
            if source.name in ("export", "integrity.json", "reexport.json", "export-revision.json"):
                continue
            target = directory / source.name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copyfile(source, target)
        if recover_jsonl_reader:
            atomic_json(directory / "execution.json", {"outcome": "invalid_artifact", "exit_code": None,
                "controller_completed": True, "controller_usage": recovery["controller_usage"],
                "duration_seconds": recovery["duration_seconds"], "duration_source": recovery["duration_source"],
                "finished_at": read_json(attempt / "shutdown.json")["finished_at"],
                "reconstructed_after_reader_fix": True})
        export_attempt(task, directory)
        metadata = {"created_at": now(), "kind": "evidence-reexport", "source_attempt": str(attempt),
            "source_attempt_seal_sha256": source_seal, "browser_replayed": False,
            "source_browser_revision": read_json(attempt / "revision.json")}
        if recovery:
            metadata["infrastructure_recovery"] = recovery
        atomic_json(directory / "reexport.json", metadata)
        atomic_json(directory / "export-revision.json", source_revision())
        for filename, checksum in read_json(attempt / "integrity.json").items():
            if filename.startswith("export/") or filename in ("reexport.json", "export-revision.json"):
                continue
            if digest(directory / filename) != checksum:
                raise InfrastructureError("invalid_artifact", f"Browser evidence changed while re-exporting: {filename}")
        verify_seal(attempt)
        if digest(attempt / "integrity.json") != source_seal:
            raise InfrastructureError("invalid_artifact", "Source evidence seal changed while re-exporting")
        seal(directory)
        validate_attempt(directory)
    except BaseException as error:
        atomic_json(directory / "reexport-error.json", {"at": now(), "reason": str(error),
            "source_attempt": str(attempt), "source_attempt_seal_sha256": source_seal})
        seal(directory)
        raise
    print(f"Re-exported browser evidence without replay: {directory}", flush=True)
    return directory

"""Verify finished campaign records without browser or model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from omw.campaign import assert_session, relocatable
from omw.core import (
    CONFIG,
    CONTROLLER_MODEL,
    CONTROLLER_REASONING,
    InfrastructureError,
    atomic_json,
    digest,
    now,
    read_json,
    read_jsonl,
    run_configuration,
    source_revision,
    verify_seal,
)
from omw.evidence import validate_judge_images
from omw.easy import RETRY_POLICY as EASY_RETRY_POLICY, easy_settings
from omw.hard import RETRY_POLICY as HARD_RETRY_POLICY, hard_settings
from omw.individual import validate_attempt
from omw.judge import evaluation_identity, factual_history, validate_policy_block
from omw.judge_scan import completed_evaluation
from omw.medium import RETRY_POLICY as MEDIUM_RETRY_POLICY, medium_settings
from omw.parallel import TERMINAL, browser_schedule, campaign_snapshot

LEVELS = {
    "easy": (easy_settings, EASY_RETRY_POLICY),
    "medium": (medium_settings, MEDIUM_RETRY_POLICY),
    "hard": (hard_settings, HARD_RETRY_POLICY),
}
# Codex reached gpt-5.6-sol through Azure before the switch to the ChatGPT subscription ("openai").
CODEX_PROVIDERS = {"azure", "openai"}
# Attempts recorded outside the campaign schedule: user-requested re-runs and imported experiments.
OUT_OF_SCHEDULE = ("rerun_at", "imported_at")
# Attempts finished before this date were judged again with the campaign evaluator, replacing experimental verdicts.
EVALUATOR_SWITCH = "2026-11-04"


def validate_limit(attempt, evaluation):
    """Require an intact, matching evaluation with the same reproducible limit."""
    attempt, evaluation = Path(attempt).resolve(), Path(evaluation).resolve()
    validate_attempt(attempt)
    verify_seal(evaluation)
    metadata = read_json(evaluation / "input.json")
    if (
        metadata["attempt_seal_sha256"] != digest(attempt / "integrity.json")
        or metadata["evaluation_identity"] != evaluation_identity()
        or Path(metadata["attempt"]).resolve() != attempt
    ):
        raise InfrastructureError(
            "invalid_artifact", "Evaluation limit does not match its sealed attempt"
        )
    error = read_json(evaluation / "error.json")
    if (
        error["category"] != "evaluation_limit"
        or (evaluation / "verdict.json").exists()
        or list(evaluation.glob("requests/*"))
    ):
        raise InfrastructureError(
            "invalid_artifact",
            "Expected a limit before any provider request or verdict",
        )
    result = read_json(attempt / "export/result.json")
    images = [
        attempt / "export/trajectory" / step["screenshot"]
        for step in result["action_history"]
    ]
    try:
        validate_judge_images(images)
    except InfrastructureError as actual:
        if actual.category != "evaluation_limit" or str(actual) != error["reason"]:
            raise InfrastructureError(
                "invalid_artifact", "Saved evaluation limit cannot be reproduced"
            ) from actual
        return error
    raise InfrastructureError(
        "invalid_artifact", "Saved screenshots do not exceed WebJudge limits"
    )


def attempt_settings(policy):
    """The settings an attempt actually ran with, read from its session policy."""
    environment = policy["environment"]
    return {
        "browser": policy.get("browser", "selenium"),
        "full_page_screenshots": policy["capabilities"]["alumnium:options"][
            "fullPageScreenshot"
        ],
        "mcp_mode": environment.get("ALUMNIUM_MCP_MODE", "agentic"),
        "window": policy.get("window", "default"),
    }


def audit(directory, require_complete=False):
    directory = Path(directory).resolve()
    manifest = read_json(directory / "manifest.json")
    checkpoint = read_json(directory / "state.json")
    level = manifest.get("level", manifest.get("kind", "easy"))
    build_settings, retry_policy = LEVELS[level]
    settings = build_settings()
    total = len(settings["tasks"])
    judge_limit = retry_policy["judge_retries"] + 1
    assert manifest["tasks"] == settings["tasks"], "Saved task settings changed"
    assert (
        manifest["settings_sha256"]
        == hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    ), "Settings checksum changed"
    assert manifest["retry_policy"] == retry_policy, "Retry policy changed"
    assert manifest["evaluation_identity"] == evaluation_identity(), (
        "Evaluator identity changed"
    )
    assert manifest["max_workers"] <= 4 and checkpoint["workers"] <= 4
    assert len(checkpoint["active"]) <= 4, "Too many workers"
    assert (
        source_revision()["source_sha256"] == manifest["revisions"][-1]["source_sha256"]
    ), "Current source revision changed"
    revisions = {revision["source_sha256"] for revision in manifest["revisions"]}
    revision_details = []
    for revision in manifest["revisions"]:
        product = {
            key: value
            for key, value in revision["files_sha256"].items()
            if key.startswith("packages/")
        }
        revision_details.append(
            {
                "source_sha256": revision["source_sha256"],
                "git_head": revision.get("git_head"),
                "product_sha256": hashlib.sha256(
                    json.dumps(product, sort_keys=True).encode()
                ).hexdigest(),
            }
        )
    rows, summary = campaign_snapshot(directory, manifest)
    if require_complete:
        assert (
            checkpoint["status"] == "complete"
            and summary["finished"] == total
            and not checkpoint["active"]
        ), "Campaign still has work"
    identity = evaluation_identity()
    changed = {
        position
        for change in manifest["settings_changes"]
        for position in change.get("positions", [])
    }
    for record in directory.glob("import-*.json"):
        imported = read_json(record)
        if isinstance(imported, dict) and imported.get(
            "settings_sha256_before", imported.get("settings_sha256_after")
        ) != imported.get("settings_sha256_after"):
            changed |= {task["position"] for task in imported["tasks"]}
    checked = Counter()
    results = []
    verified = set()

    def verify(path):
        if path not in verified:
            verify_seal(path)
            verified.add(path)

    for row in rows:
        state, saved, root = row["state"], row["settings"], row["directory"]
        if state["status"] not in TERMINAL:
            continue
        assert state["active"] is None, "Finished task has active work"
        selected = state["selected"]
        schedule = browser_schedule(saved)
        slots = {}
        for entry in state["attempts"]:
            number = entry["number"]
            out_of_schedule = any(entry.get(key) for key in OUT_OF_SCHEDULE)
            if not out_of_schedule:
                on_schedule = (
                    1 <= number <= len(schedule)
                    and entry["browser"] == schedule[number - 1]
                )
                assert on_schedule or saved["position"] in changed, (
                    "Attempt off the browser schedule"
                )
                if number in slots:
                    assert slots[number]["status"] == "interrupted", (
                        "A consumed browser slot was replayed"
                    )
                slots[number] = entry
            attempt = root / entry["attempt"]
            if not attempt.exists():
                # Storage maintenance keeps only the evidence that decides each task.
                assert entry["attempt"] != selected["attempt"], (
                    "Selected attempt evidence missing"
                )
                checked["pruned_attempts"] += 1
                continue
            verify(attempt)
            checked["physical_browser_attempts"] += 1
            task = read_json(attempt / "task.json")
            # Updated tasks run under the original ID with a suffix naming the update.
            assert (
                task["task_id"].startswith(saved["task"]["task_id"])
                and task["website"] == saved["task"]["website"]
            ), "Attempt ran a different task"
            policy = read_json(attempt / "session-policy.json")
            ran = attempt_settings(policy)
            assert ran["browser"] == entry["browser"], (
                "Attempt browser differs from its state entry"
            )
            if not out_of_schedule:
                expected = {
                    "browser": entry["browser"],
                    "full_page_screenshots": saved["full_page_screenshots"],
                    "mcp_mode": saved.get("mcp_mode", "agentic"),
                    "window": saved.get("window", "default"),
                }
                if ran != expected:
                    assert saved["position"] in changed, (
                        "Attempt settings differ from the task settings"
                    )
                    checked["attempts_before_settings_change"] += 1
            else:
                checked["out_of_schedule_attempts"] += 1
            # Validates the model, driver, environment and browser launch against the approved configuration.
            assert_session(attempt)
            options = policy["capabilities"]["alumnium:options"]
            assert options["baseUrl"] == saved["task"]["website"]
            assert options["headless"] == (saved["browser_mode"] == "headless")
            assert options["planner"] is False and options["excludeAttributes"] == [
                "url"
            ]
            assert policy["maxActions"] == CONFIG["limits"]["primitive_actions"]
            config = read_json(attempt / "effective-config.json")
            codex = config["codex"]
            controller = config["benchmark"]["controller"]
            assert (
                codex["model"] == controller["model"]
                and codex["model_provider"] in CODEX_PROVIDERS
            )
            assert (
                codex["model_reasoning_effort"] == controller["reasoning"]
                and codex["web_search"] == "disabled"
            )
            if (
                controller["model"] != CONTROLLER_MODEL
                or controller["reasoning"] != CONTROLLER_REASONING
            ):
                checked["controller_overrides"] += 1
            assert codex["mcp_servers.alumnium"]["required"] is True
            benchmark = run_configuration(
                ran["full_page_screenshots"],
                ran["browser"],
                ran["mcp_mode"],
                controller["model"],
                controller["reasoning"],
                ran["window"],
            )
            assert relocatable(config["benchmark"]["environment"]) == relocatable(
                {
                    **benchmark["environment"],
                    "ALUMNIUM_MODEL": config["benchmark"]["environment"][
                        "ALUMNIUM_MODEL"
                    ],
                }
            )
            assert config["benchmark"]["limits"] == benchmark["limits"]
            # Re-runs and imports ran outside a campaign run, so their revisions are not in the manifest.
            assert (
                out_of_schedule
                or read_json(attempt / "revision.json")["source_sha256"] in revisions
            )
            for event in read_jsonl(attempt / "codex-events.jsonl"):
                item = event.get("item", {})
                if item.get("type") == "mcp_tool_call":
                    assert (
                        item["server"] == "alumnium"
                        and item["tool"]
                        in codex["mcp_servers.alumnium"]["enabled_tools"]
                    )
                elif item.get("type"):
                    assert item["type"] in {
                        "agent_message",
                        "reasoning",
                        "todo_list",
                        "error",
                    }, "Unexpected controller tool"
            count = attempt / "mcp/action-count.json"
            if count.exists():
                actions = read_json(count)
                assert (
                    actions["maximum"] == CONFIG["limits"]["primitive_actions"]
                    and actions["primitive_actions"] <= actions["maximum"]
                )
            if entry.get("source_attempt"):
                source = root / entry["source_attempt"]
                verify(source)
                metadata = read_json(attempt / "reexport.json")
                assert metadata["source_attempt"] == str(source.resolve())
                assert metadata["source_attempt_seal_sha256"] == digest(
                    source / "integrity.json"
                )
                assert metadata["browser_replayed"] is False
                for filename, checksum in read_json(source / "integrity.json").items():
                    if not filename.startswith("export/") and filename not in {
                        "reexport.json",
                        "export-revision.json",
                    }:
                        assert digest(attempt / filename) == checksum, (
                            "Native evidence changed in an export copy"
                        )
                checked["export_only_copies"] += 1
            assert len(entry["evaluations"]) <= judge_limit
            assert [value["number"] for value in entry["evaluations"]] == list(
                range(1, len(entry["evaluations"]) + 1)
            )
            if entry["status"] in {"complete", "evaluation_blocked"}:
                validate_attempt(attempt)
                result = read_json(attempt / "export/result.json")
                assert all(
                    not value.startswith(("TASK_COMPLETE", "OBSERVE"))
                    for value in factual_history(result)
                )
                mappings = read_json(attempt / "export/evidence-map.json")["frames"]
                assert len(mappings) == len(result["action_history"])
                for mapping, step in zip(mappings, result["action_history"]):
                    assert (
                        mapping["step"] == step["step"]
                        and mapping["after_screenshot"] == step["screenshot"]
                    )
                    assert digest(attempt / mapping["source_screenshot"]) == digest(
                        attempt / "export/trajectory" / step["screenshot"]
                    )
                checked["judgeable_browser_attempts"] += 1
                if entry["status"] == "evaluation_blocked":
                    if (root / entry["blocked_evaluation"]).exists():
                        validate_policy_block(
                            attempt, root / entry["blocked_evaluation"]
                        )
                        checked["policy_blocked_evaluations"] += 1
                    else:
                        assert entry["blocked_evaluation"] != selected.get(
                            "blocked_evaluation"
                        ), "Selected blocked evaluation missing"
                        checked["pruned_evaluations"] += 1
            else:
                assert not entry["evaluations"], (
                    "Incomplete browser evidence has a verdict"
                )
                if entry.get("error", {}).get("category") == "evaluation_limit":
                    validate_limit(attempt, root / entry["failed_evaluation"])
                    checked["limited_evaluations"] += 1
                checked["incomplete_browser_attempts"] += 1
            statuses = []
            for evaluation in entry["evaluations"]:
                path = root / evaluation["path"]
                statuses.append(evaluation["status"])
                if not path.exists():
                    assert evaluation["path"] != selected["evaluation"], (
                        "Selected evaluation missing"
                    )
                    checked["pruned_evaluations"] += 1
                    continue
                saved_evaluation = completed_evaluation(path, attempt, identity)
                if saved_evaluation is None:
                    # Experimental verdict; kept as history, never the deciding verdict.
                    verify(path)
                    assert evaluation["path"] != selected["evaluation"], (
                        "Deciding verdict is experimental"
                    )
                    checked["earlier_evaluator_evaluations"] += 1
                    continue
                assert saved_evaluation["status"] == evaluation["status"], (
                    "Cached evaluation mismatch"
                )
                checked["completed_evaluations"] += 1
            if "success" in statuses:
                assert statuses.index("success") == len(statuses) - 1, (
                    "Judging continued after success"
                )
            elif entry["status"] == "complete" and not out_of_schedule:
                # The re-evaluation after the evaluator switch kept only each task's deciding verdict.
                assert len(statuses) in {1, judge_limit}, (
                    "Failed evidence did not receive all allowed judge evaluations"
                )
                checked["re_evaluated_failures"] += len(statuses) == 1
        entry = next(
            value
            for value in state["attempts"]
            if value["attempt"] == selected["attempt"]
        )
        if selected["evaluation"]:
            verdict = read_json(root / selected["evaluation"] / "verdict.json")
            assert verdict["status"] == selected["webjudge"]
            assert verdict.get("evaluator") == identity["evaluator"], (
                "Deciding verdict is experimental"
            )
        elif selected.get("blocked_evaluation"):
            assert (
                selected["webjudge"] is None and entry["status"] == "evaluation_blocked"
            )
            assert selected["blocked_evaluation"] == entry["blocked_evaluation"]
            validate_policy_block(
                root / selected["attempt"], root / selected["blocked_evaluation"]
            )
        else:
            assert (
                selected["webjudge"] is None
                and entry["number"] == len(schedule)
                and entry["status"] == "failed_execution"
            )
        expected = (
            "impossible"
            if saved["classification"] == "impossible"
            else selected["webjudge"] or "failure"
        )
        assert (
            state["status"] in {expected, "updated"}
            if saved["classification"] == "updated"
            else state["status"] == expected
        )
        if selected["webjudge"] != "success" and not selected.get("blocked_evaluation"):
            # The re-evaluation ran no new browser attempts, so a verdict it turned into a failure can leave retries unused;
            # so can a final attempt the user requested outside the schedule.
            re_evaluated = (entry.get("finished_at") or "") < EVALUATOR_SWITCH
            user_requested = any(entry.get(key) for key in OUT_OF_SCHEDULE)
            assert (
                set(range(1, len(schedule) + 1)) <= set(slots)
                or saved.get("block_fallback")
                or re_evaluated
                or user_requested
            ), "Final failure has remaining browser retries"
        results.append(
            {
                "position": saved["position"],
                "status": state["status"],
                "webjudge": selected["webjudge"],
                "physical_browser_attempts": len(state["attempts"]),
                "logical_browser_slots": len(slots),
                "completed_evaluations": sum(
                    len(value["evaluations"]) for value in state["attempts"]
                ),
            }
        )
        print(f"Verified {level} {saved['position']:03}: {state['status']}", flush=True)
    for path in directory.glob("tasks/*/attempts/*/evaluations/*/error.json"):
        if (path.parent / "integrity.json").exists():
            verify(path.parent)
            checked["interrupted_or_error_evaluations"] += 1
    return {
        "at": now(),
        "status": "passed",
        "level": level,
        "campaign_status": checkpoint["status"],
        "total_tasks": total,
        "finished_tasks_verified": len(results),
        "remaining_tasks": total - len(results),
        "source_revision": manifest["revisions"][-1]["source_sha256"],
        "revisions": revision_details,
        "product_versions": len(
            {revision["product_sha256"] for revision in revision_details}
        ),
        "checks": dict(checked),
        "tasks": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "levels",
        nargs="*",
        default=list(LEVELS),
        metavar="level",
        help="campaigns to audit under runs/: easy, medium or hard (default: all three)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="save each result to runs/<level>/audit-completed-tasks.json",
    )
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    if unknown := set(args.levels) - set(LEVELS):
        parser.error(f"unknown level: {', '.join(sorted(unknown))}")
    for level in args.levels:
        result = audit(ROOT / "runs" / level, args.require_complete)
        if args.write:
            atomic_json(ROOT / "runs" / level / "audit-completed-tasks.json", result)
        print(
            f"Audit passed for {level}: {result['finished_tasks_verified']}/{result['total_tasks']} tasks; "
            f"{result['remaining_tasks']} unfinished. Checks: {result['checks']}"
        )

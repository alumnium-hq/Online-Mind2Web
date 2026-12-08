"""Fresh easy-task campaign with bounded process workers and explicit retries."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from .browser_failure import browser_failure_reason
from .campaign import campaign_lock, preflight, verify_upstream
from .controller import group_running, signal_process
from .core import (
    CONFIG,
    DATA_SHA,
    ORDINARY,
    REVISION,
    ROOT,
    InfrastructureError,
    atomic_json,
    digest,
    now,
    read_json,
    source_revision,
    verify_seal,
)
from .individual import judge_attempt, record_attempt, validate_attempt
from .judge import evaluation_identity, validate_policy_block
from .markdown import atomic_markdown, inline, link
from .reexport import reexport_attempt

RETRY_POLICY = {"selenium_retries": 3, "playwright_retries": 1, "judge_retries": 5}
TERMINAL = {"success", "failure", "updated"}
CRITICAL = {
    "authentication",
    "deployment",
    "disk_space",
    "configuration_drift",
    "unexpected_tool",
    "provider_retries",
    "invalid_artifact",
    "browser_crash",
    "mcp_crash",
    "evaluation",
    "worker_crash",
    "worker_error",
}
RETRYABLE_EXECUTION = ORDINARY | {"controller_failure"}
# Site-level bot protection in the agent's final answer. Generic "blocked by <control>"
# wording is deliberately excluded: it describes interaction problems, not bot blocks.
BOT_BLOCK = re.compile(
    r"access denied|captcha|verify (that )?you(\u2019|')?re human|verify (that )?you are (a )?human|"
    r"human verification|are you a robot|unusual traffic|press (and|&) hold|cloudflare|bot (detection|protection|challenge)|"
    r"(site|website|page) (is )?temporarily unavailable|request (was )?blocked|\b403\b|forbidden",
    re.IGNORECASE,
)


def bot_blocked(attempt):
    answer = Path(attempt) / "final-answer.txt"
    return answer.exists() and bool(BOT_BLOCK.search(answer.read_text()))


def block_fallback_active(state, settings):
    """After a bot block, skip remaining non-fallback slots, including on resume."""
    return bool(settings.get("block_fallback")) and any(
        entry["status"] == "blocked" for entry in state["attempts"]
    )


def browser_schedule(settings):
    return settings.get("browser_schedule") or [
        settings["browser"],
        *(["selenium"] * RETRY_POLICY["selenium_retries"]),
        "playwright",
    ]


def task_directory(directory, row):
    return Path(directory) / "tasks" / f"{row['position']:03}-{row['task']['task_id']}"


def fresh_task_state(row):
    return {
        "task_id": row["task"]["task_id"],
        "position": row["position"],
        "status": "pending",
        "attempts": [],
        "active": None,
        "selected": None,
        "errors": [],
        "started_at": None,
        "finished_at": None,
    }


def save_task(directory, state):
    atomic_json(directory / "state.json", state)


def validate_finished_attempt(entry, root):
    attempt = root / entry["attempt"]
    validate_attempt(attempt)
    for evaluation in entry["evaluations"]:
        path = root / evaluation["path"]
        verify_seal(path)
        metadata = read_json(path / "input.json")
        if (
            metadata["attempt_seal_sha256"] != digest(attempt / "integrity.json")
            or metadata["evaluation_identity"] != evaluation_identity()
        ):
            raise InfrastructureError(
                "configuration_drift",
                "Saved WebJudge input no longer matches the attempt or evaluator",
            )
        verdict = read_json(path / "verdict.json")
        if verdict["status"] != evaluation["status"]:
            raise InfrastructureError(
                "invalid_artifact",
                "Saved judge checkpoint differs from the actual verdict",
            )


def check_revision(manifest):
    if source_revision()["source_sha256"] != manifest["revisions"][-1]["source_sha256"]:
        raise InfrastructureError(
            "configuration_drift",
            "Benchmark or Alumnium code changed during the campaign; resume explicitly after checking the revision",
        )


def complete_task(state, settings, entry, verdict):
    state.update(
        status="updated" if settings["classification"] == "updated" else verdict,
        selected={
            "attempt": entry["attempt"],
            "browser": entry["browser"],
            "webjudge": verdict,
            "evaluation": next(
                (
                    e["path"]
                    for e in reversed(entry["evaluations"])
                    if e["status"] == verdict
                ),
                None,
            ),
        },
        active=None,
        finished_at=now(),
    )


def finish_without_evaluation(state, settings, entry):
    state.update(
        status="updated" if settings["classification"] == "updated" else "failure",
        selected={
            "attempt": entry["attempt"],
            "browser": entry["browser"],
            "webjudge": None,
            "evaluation": None,
            "reason": entry["error"]["reason"],
        },
        active=None,
        finished_at=now(),
    )


def finish_policy_block(state, settings, entry, root, evaluation):
    validate_attempt(root / entry["attempt"])
    validate_policy_block(root / entry["attempt"], root / evaluation)
    reason = (
        "Azure image-content policy rejected benchmark evidence; no WebJudge verdict"
    )
    entry.update(
        status="evaluation_blocked",
        blocked_evaluation=evaluation,
        finished_at=now(),
        error={"category": "evaluation_blocked", "reason": reason},
    )
    state.update(
        status="failure",
        selected={
            "attempt": entry["attempt"],
            "browser": entry["browser"],
            "webjudge": None,
            "evaluation": None,
            "blocked_evaluation": evaluation,
            "reason": reason,
        },
        active=None,
        finished_at=now(),
    )


def retryable_execution(error, attempt):
    if error.category in RETRYABLE_EXECUTION:
        return True
    if error.category in {"mcp_crash", "browser_crash", "invalid_artifact"}:
        if browser_failure_reason(error.category, str(error), attempt) is None:
            return False
        mcp = read_json(attempt / "mcp-process.json")
        return mcp["pid"] == mcp["pgid"] and not group_running(mcp["pgid"])
    if error.category != "cleanup_timeout":
        return False
    # A forced cleanup after a stuck task has no complete evidence to judge.
    # Keep the sealed records, count this failed browser slot, and use the
    # bounded browser retry schedule instead of resetting the slot forever.
    verify_seal(attempt)
    execution = read_json(attempt / "execution.json")
    shutdown = read_json(attempt / "shutdown.json")
    return (
        execution["outcome"] == "cleanup_timeout" and shutdown.get("mcp_forced") is True
    )


def recover_limited_export(error, attempt):
    if (
        error.category != "invalid_artifact"
        or (attempt / "export/result.json").exists()
    ):
        return None
    if not (attempt / "execution.json").exists():
        return None
    verify_seal(attempt)
    if read_json(attempt / "execution.json")["outcome"] not in {
        "time_limit",
        "action_limit",
    }:
        return None
    return reexport_attempt(attempt, attempt.parent / f"reexport-{time.time_ns()}")


def run_one(directory, task_id):
    """One worker owns one task and all of its browser/judge retries sequentially."""
    directory = Path(directory).resolve()
    manifest = read_json(directory / "manifest.json")
    settings = next(
        row for row in manifest["tasks"] if row["task"]["task_id"] == task_id
    )
    label = settings["task"]["level"]
    total = len(manifest["tasks"])
    policy = manifest.get("retry_policy", RETRY_POLICY)
    schedule = browser_schedule(settings)
    root = task_directory(directory, settings)
    root.mkdir(parents=True, exist_ok=True)
    with campaign_lock(root):
        state = (
            read_json(root / "state.json")
            if (root / "state.json").exists()
            else fresh_task_state(settings)
        )
        if state["status"] in TERMINAL:
            return 0
        state.update(status="running", started_at=state["started_at"] or now())
        save_task(root, state)
        os.environ["OMW_JUDGE_SLOTS_DIR"] = str(directory / "judge-slots")
        try:
            check_revision(manifest)
            # Recover the original sealed HTTP 400 after upgrading its precise
            # classification. Never resend an image refused by the provider.
            active = state.get("active")
            if active and active["phase"] == "evaluation":
                evaluation = root / active["evaluation"]
                if (evaluation / "error.json").exists():
                    saved_error = read_json(evaluation / "error.json")
                    if (
                        saved_error["category"] == "evaluation_blocked"
                        or saved_error["category"] == "evaluation"
                        and saved_error["reason"]
                        == "Azure HTTP 400; see saved diagnostic"
                    ):
                        try:
                            validate_policy_block(root / active["attempt"], evaluation)
                        except InfrastructureError:
                            if saved_error["category"] == "evaluation_blocked":
                                raise
                        else:
                            finish_policy_block(
                                state,
                                settings,
                                state["attempts"][-1],
                                root,
                                active["evaluation"],
                            )
                            save_task(root, state)
                            return 0
            for entry in state["attempts"]:
                if entry["status"] in ("judging", "complete"):
                    validate_finished_attempt(entry, root)
            for number, browser in enumerate(schedule, 1):
                check_revision(manifest)
                if (
                    block_fallback_active(state, settings)
                    and browser != settings["block_fallback"]
                    and not any(e["number"] == number for e in state["attempts"])
                ):
                    continue
                entry = next(
                    (
                        entry
                        for entry in reversed(state["attempts"])
                        if entry["number"] == number
                        and entry["status"] != "interrupted"
                    ),
                    None,
                )
                if entry and entry["status"] == "complete":
                    verdict = (
                        "success"
                        if any(e["status"] == "success" for e in entry["evaluations"])
                        else "failure"
                    )
                    if verdict == "success":
                        complete_task(state, settings, entry, verdict)
                        save_task(root, state)
                        return 0
                    continue
                if entry and entry["status"] in ("failed_execution", "blocked"):
                    if number == len(schedule):
                        finish_without_evaluation(state, settings, entry)
                        save_task(root, state)
                        return 0
                    continue
                if not entry:
                    name = f"{number:02}-{browser}-{time.time_ns()}"
                    entry = {
                        "number": number,
                        "browser": browser,
                        "attempt": f"attempts/{name}/attempt",
                        "evaluations": [],
                        "status": "browser",
                        "started_at": now(),
                    }
                    state["attempts"].append(entry)
                attempt = root / entry["attempt"]
                state["active"] = {
                    "number": number,
                    "browser": browser,
                    "phase": "browser",
                    "attempt": entry["attempt"],
                }
                save_task(root, state)
                print(
                    f"{label} {settings['position']:03}/{total}: attempt {number}/{len(schedule)}, {browser}, "
                    f"{'full-page' if settings['full_page_screenshots'] else 'viewport'}"
                    f"{', ' + settings['mcp_mode'] + ' MCP' if settings.get('mcp_mode', 'agentic') != 'agentic' else ''}",
                    flush=True,
                )
                if entry["status"] == "browser":
                    # A crashed/interrupted process never reuses partial browser work.
                    if attempt.exists():
                        if (attempt / "integrity.json").exists() and (
                            attempt / "export/result.json"
                        ).exists():
                            validate_attempt(attempt)
                        else:
                            entry["status"] = "interrupted"
                            save_task(root, state)
                            raise InfrastructureError(
                                "interrupted",
                                "Incomplete browser attempt needs a fresh session on resume",
                            )
                    else:
                        try:
                            record_attempt(
                                settings["task"],
                                attempt,
                                settings["browser_mode"] == "headless",
                                full_page_screenshots=settings["full_page_screenshots"],
                                browser=browser,
                                **(
                                    {"mcp_mode": settings["mcp_mode"]}
                                    if settings.get("mcp_mode", "agentic") != "agentic"
                                    else {}
                                ),
                                **{
                                    key: settings[key]
                                    for key in (
                                        "controller_model",
                                        "controller_reasoning",
                                        "profile",
                                    )
                                    if settings.get(key)
                                },
                            )
                        except InfrastructureError as error:
                            recovered = recover_limited_export(error, attempt)
                            if recovered:
                                entry["source_attempt"] = entry["attempt"]
                                entry["attempt"] = str(recovered.relative_to(root))
                                state["active"]["attempt"] = entry["attempt"]
                                attempt = recovered
                                save_task(root, state)
                            else:
                                if not retryable_execution(error, attempt):
                                    raise
                                blocked = (
                                    error.category == "blocked"
                                    and settings.get("block_fallback")
                                    and browser != settings["block_fallback"]
                                )
                                entry.update(
                                    status="blocked" if blocked else "failed_execution",
                                    finished_at=now(),
                                    error={
                                        "category": error.category,
                                        "reason": str(error),
                                    },
                                )
                                state["active"] = None
                                save_task(root, state)
                                print(
                                    f"{label} {settings['position']:03}: attempt {number}: {error.category}; trying the next browser slot",
                                    flush=True,
                                )
                                if number == len(schedule):
                                    finish_without_evaluation(state, settings, entry)
                                    save_task(root, state)
                                    return 0
                                continue
                    execution = read_json(attempt / "execution.json")
                    if (
                        settings.get("block_fallback")
                        and browser != settings["block_fallback"]
                        and bot_blocked(attempt)
                    ):
                        entry.update(
                            status="blocked",
                            execution=execution["outcome"],
                            browser_seconds=execution["duration_seconds"],
                            finished_at=now(),
                            error={
                                "category": "blocked",
                                "reason": (attempt / "final-answer.txt")
                                .read_text()
                                .strip()[:500],
                            },
                        )
                        state["active"] = None
                        save_task(root, state)
                        print(
                            f"{label} {settings['position']:03}: attempt {number}: bot block; switching to {settings['block_fallback']}",
                            flush=True,
                        )
                        if number == len(schedule):
                            finish_without_evaluation(state, settings, entry)
                            save_task(root, state)
                            return 0
                        continue
                    entry.update(
                        status="judging",
                        execution=execution["outcome"],
                        browser_seconds=execution["duration_seconds"],
                    )
                    save_task(root, state)
                verdict = (
                    "success"
                    if any(e["status"] == "success" for e in entry["evaluations"])
                    else "failure"
                )
                for judge_number in range(
                    len(entry["evaluations"]) + 1, policy["judge_retries"] + 2
                ):
                    if verdict == "success":
                        break
                    check_revision(manifest)
                    evaluation = (
                        attempt.parent
                        / "evaluations"
                        / f"{judge_number:02}-{time.time_ns()}"
                    )
                    state["active"].update(
                        phase="evaluation",
                        judge_number=judge_number,
                        evaluation=str(evaluation.relative_to(root)),
                    )
                    save_task(root, state)
                    try:
                        summary = judge_attempt(attempt, evaluation)
                    except InfrastructureError as error:
                        if error.category != "evaluation_blocked":
                            raise
                        finish_policy_block(
                            state,
                            settings,
                            entry,
                            root,
                            str(evaluation.relative_to(root)),
                        )
                        save_task(root, state)
                        print(
                            f"{label} {settings['position']:03}: evaluation blocked by Cloud image policy; evidence retained; continuing campaign",
                            flush=True,
                        )
                        return 0
                    verdict = summary["status"]
                    entry["evaluations"].append(
                        {
                            "number": judge_number,
                            "path": str(evaluation.relative_to(root)),
                            "status": verdict,
                            "seconds": summary["evaluation_seconds"],
                        }
                    )
                    save_task(root, state)
                    print(
                        f"{label} {settings['position']:03}: attempt {number}, judge {judge_number}/{policy['judge_retries'] + 1}: {verdict}",
                        flush=True,
                    )
                    if verdict == "success":
                        break
                entry.update(status="complete", finished_at=now())
                state["active"] = None
                if verdict == "success" or number == len(schedule):
                    complete_task(state, settings, entry, verdict)
                    save_task(root, state)
                    return 0
                save_task(root, state)
            # A resume after the last failed attempt still must finalize its task.
            complete_task(state, settings, state["attempts"][-1], "failure")
            save_task(root, state)
            return 0
        except BaseException as error:
            category = getattr(
                error,
                "category",
                "interrupted"
                if isinstance(error, KeyboardInterrupt)
                else "worker_error",
            )
            state["errors"].append(
                {
                    "category": category,
                    "reason": str(error),
                    "at": now(),
                    "active": state["active"],
                }
            )
            active = state.get("active")
            if active and active["phase"] == "browser":
                entry = state["attempts"][-1]
                evidence = root / entry["attempt"]
                if not (evidence / "export/result.json").exists():
                    entry["status"] = "interrupted"
            state["status"] = "error"
            save_task(root, state)
            print(f"{label} {settings['position']:03}: {category}: {error}", flush=True)
            return 2


def campaign_snapshot(directory, manifest=None):
    directory = Path(directory).resolve()
    manifest = manifest or read_json(directory / "manifest.json")
    rows = []
    for settings in manifest["tasks"]:
        root = task_directory(directory, settings)
        state = (
            read_json(root / "state.json")
            if (root / "state.json").exists()
            else fresh_task_state(settings)
        )
        rows.append({"settings": settings, "state": state, "directory": root})
    counts = Counter(row["state"]["status"] for row in rows)
    finished = sum(row["state"]["status"] in TERMINAL for row in rows)
    evaluated = sum(
        (row["state"]["selected"] or {}).get("webjudge") in ("success", "failure")
        for row in rows
    )
    success = sum(
        (row["state"]["selected"] or {}).get("webjudge") == "success" for row in rows
    )
    attempts = sum(len(row["state"]["attempts"]) for row in rows)
    evaluations = sum(
        len(a["evaluations"]) for row in rows for a in row["state"]["attempts"]
    )
    summary = {
        "updated_at": now(),
        "tasks": len(manifest["tasks"]),
        "finished": finished,
        "evaluated": evaluated,
        "counts": dict(counts),
        "evaluation_blocked_tasks": sum(
            bool((row["state"]["selected"] or {}).get("blocked_evaluation"))
            for row in rows
        ),
        "webjudge_successes": success,
        "webjudge_failures": evaluated - success,
        "browser_attempts": attempts,
        "evaluations": evaluations,
        "evaluator": manifest.get("evaluation_identity", {}).get(
            "evaluator", CONFIG["evaluator"]
        ),
        "retry_policy": manifest.get("retry_policy", RETRY_POLICY),
    }
    return rows, summary


def refresh_campaign(directory=None):
    directory = Path(directory or ROOT / "runs/easy").resolve()
    manifest = read_json(directory / "manifest.json")
    campaign = read_json(directory / "state.json")
    rows, summary = campaign_snapshot(directory, manifest)
    level = manifest.get("level", "easy")
    total = len(manifest["tasks"])
    ledger_name = {"medium": "MEDIUM.md", "hard": "HARD.md"}.get(level, "EASY.md")
    title = {"medium": "# Medium task progress", "hard": "# Hard task progress"}.get(
        level, "# Easy task progress"
    )
    strategy = {
        "medium": "Selenium first, up to three fresh Selenium retries, then plain Playwright and cached CloakBrowser legacy. All browsers use fresh visible sessions and full-page screenshots.",
        "hard": "Up to two Selenium attempts, then up to two plain Playwright attempts, then up to two cached CloakBrowser legacy attempts. "
        "A bot block (Access Denied, CAPTCHA, human verification, Cloudflare and similar) in the agent's answer skips the remaining Selenium/Playwright slots and goes straight to CloakBrowser; "
        "blocked attempts are not judged. All browsers use fresh visible sessions; screenshot mode is per task.",
    }.get(
        level,
        "First browser attempt uses the saved launcher. A failed task gets up to three fresh Selenium retries, then one plain Playwright retry.",
    )
    notes_path = ROOT / f"{level}-notes.json"
    notes = read_json(notes_path) if notes_path.exists() else {}
    lines = [
        title,
        "",
        f"Updated: {summary['updated_at']} (UTC).",
        "",
        (
            f"Fresh run of the first {total} published {level} tasks in task-ID order, with up to four independent workers."
            if level == "hard"
            else f"Fresh run of all {total} published {level} tasks in task-ID order, with up to four independent workers."
        ),
        "Each worker completes browser execution and evaluation before starting another task. Original task text and published difficulty labels are preserved.",
        "",
        "Controller: Codex on ChatGPT subscription `gpt-5.6-sol`, low reasoning. Alumnium: `azure_openai/gpt-5.6-luna`, agentic mode, planner disabled, URL attributes excluded, action cache disabled.",
        f"WebJudge: {summary['evaluator']['provider']} `{summary['evaluator']['model']}`, {summary['evaluator']['reasoning']} reasoning, pinned protocol 1 and score threshold 3; at most four concurrent evaluator requests across all workers. "
        f"`{summary['evaluator']['model']}` is the WebJudge backbone recommended upstream ([OSU-NLP-Group/Online-Mind2Web#22](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/22)).",
        "",
        strategy,
        "A failed WebJudge verdict gets up to five evaluations of the same evidence after its initial evaluation. All verdicts are retained; the first success ends that evidence's judge retries.",
        "The primary result includes those authorized retries. First-evaluation results are also reported separately. "
        "Updated is a preserved user classification for a task that cannot be completed as written, separate from the actual WebJudge verdict: "
        "its notes quote the exact adjusted task that was run and verified instead, and link the upstream ticket proposing the change.",
        "",
        f"Campaign: **{campaign['status']}**. Finished: **{summary['finished']}/{total}**. Browser attempts: **{summary['browser_attempts']}**. WebJudge evaluations: **{summary['evaluations']}**.",
        "",
        "| Status | Tasks |",
        "| --- | ---: |",
    ]
    for status in ("success", "failure", "updated", "running", "pending", "error"):
        lines.append(f"| {status.capitalize()} | {summary['counts'].get(status, 0)} |")
    first = [
        next(
            a["evaluations"][0]["status"]
            for a in row["state"]["attempts"]
            if a["number"] == 1 and a["evaluations"]
        )
        for row in rows
        if any(a["number"] == 1 and a["evaluations"] for a in row["state"]["attempts"])
    ]
    lines += [
        "",
        f"First browser attempt / first WebJudge evaluation: {first.count('success')} passed, {first.count('failure')} failed ({len(first)} evaluated).",
        f"Selected WebJudge results after retries: {summary['webjudge_successes']} passed, {summary['webjudge_failures']} failed ({summary['evaluated']} evaluated).",
        f"Azure image-policy blocked tasks: {summary['evaluation_blocked_tasks']} (counted as task failures, with no WebJudge verdict).",
        "",
    ]
    if campaign.get("pause"):
        lines += [
            f"Paused reason: {inline(campaign['pause']['category'])}: {inline(campaign['pause']['reason'])}",
            "",
        ]
    lines += [
        f"Manifest: {link('saved settings and revisions', directory / 'manifest.json', ROOT)}. "
        f"Checkpoint: {link('state', directory / 'state.json', ROOT)}. "
        f"Summary: {link('JSON', directory / 'report.json', ROOT)}.",
        "",
        "| # | Task | Saved browser / capture | Possible? | Status | Browser attempts / judge evaluations | WebJudge | Evidence and notes |",
        "| ---: | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        settings, state, root = row["settings"], row["state"], row["directory"]
        task = settings["task"]
        selected = state["selected"] or {}
        evidence = []
        if (root / "state.json").exists():
            evidence.append(link("history", root / "state.json", ROOT))
        if selected:
            if selected["evaluation"]:
                evidence += [
                    link(
                        "screenshots",
                        root / selected["attempt"] / "export/result.json",
                        ROOT,
                    ),
                    link("judge", root / selected["evaluation"] / "verdict.json", ROOT),
                ]
            else:
                evidence += [
                    link("failed attempt", root / selected["attempt"], ROOT),
                    inline(selected["reason"]),
                ]
                if selected.get("blocked_evaluation"):
                    evidence.append(
                        link(
                            "provider refusal",
                            root / selected["blocked_evaluation"] / "error.json",
                            ROOT,
                        )
                    )
        if state["active"]:
            evidence.append(
                f"{state['active']['browser']} · {state['active']['phase']}"
            )
        if state["errors"]:
            evidence.append(
                inline(
                    state["errors"][-1]["category"]
                    + ": "
                    + state["errors"][-1]["reason"]
                )
            )
        if settings["classification_reason"]:
            evidence.append(inline(settings["classification_reason"]))
        if notes.get(task["task_id"]):
            evidence.append(inline(notes[task["task_id"]]))
        elif selected.get("evaluation"):
            verdict = read_json(root / selected["evaluation"] / "verdict.json")
            explanation = (
                verdict.get("response", "")
                .split("\nStatus:")[0]
                .removeprefix("Thoughts:")
                .strip()
            )
            evidence.append(
                inline(
                    "Judge: "
                    + (
                        explanation[:297] + "…"
                        if len(explanation) > 300
                        else explanation
                    )
                )
            )
        tries = f"{len(state['attempts'])} / {sum(len(a['evaluations']) for a in state['attempts'])}"
        lines.append(
            f"| {settings['position']} | {inline(task['confirmed_task'])}<br>[{inline(task['website'])}]({task['website']}) "
            f"<br>`{task['task_id']}` | {settings['browser']} · {'full-page' if settings['full_page_screenshots'] else 'viewport'}"
            f"{' · ' + settings['mcp_mode'] + ' MCP' if settings.get('mcp_mode', 'agentic') != 'agentic' else ''}"
            f"{' · ' + settings['controller_model'] if settings.get('controller_model') else ''}"
            f"{' · ' + settings['controller_reasoning'] + ' reasoning' if settings.get('controller_reasoning') else ''} | "
            f"{settings['classification']} | {state['status']} | {tries} | {selected.get('webjudge', '—')} | {'; '.join(evidence)} |"
        )
    atomic_markdown(ROOT / ledger_name, "\n".join(lines) + "\n")
    serializable = [
        {
            "settings": row["settings"],
            "state": row["state"],
            "directory": str(row["directory"]),
        }
        for row in rows
    ]
    atomic_json(
        directory / "report.json",
        {**summary, "campaign": campaign, "tasks": serializable},
    )
    return summary


def required_preflights(tasks):
    settings = {
        (
            row["browser"],
            row["full_page_screenshots"],
            row["browser_mode"],
            row.get("mcp_mode", "agentic"),
            row.get("controller_model", ""),
            row.get("controller_reasoning", ""),
        )
        for row in tasks
    }
    settings.update(
        (
            browser,
            row["full_page_screenshots"],
            row["browser_mode"],
            row.get("mcp_mode", "agentic"),
            row.get("controller_model", ""),
            row.get("controller_reasoning", ""),
        )
        for row in tasks
        for browser in browser_schedule(row)
    )
    return sorted(settings)


def run_parallel_campaign(
    settings,
    output,
    workers=4,
    resuming=False,
    dry_run=False,
    *,
    kind,
    retry_policy,
    settings_sha256,
):
    if not isinstance(workers, int) or not 1 <= workers <= 4:
        raise InfrastructureError("configuration_drift", "Use 1–4 task workers")
    directory = Path(output).resolve()
    level = settings.get("level", "easy")
    total = len(settings["tasks"])
    ledger = {"medium": "MEDIUM.md", "hard": "HARD.md"}.get(level, "EASY.md")
    if any((parent / "integrity.json").exists() for parent in directory.parents):
        raise InfrastructureError(
            "invalid_artifact", "Campaign output cannot be inside sealed evidence"
        )
    if dry_run:
        print(
            json.dumps(
                {
                    "output": str(directory),
                    "workers": workers,
                    "retry_policy": retry_policy,
                    "preflights": required_preflights(settings["tasks"]),
                    "tasks": settings["tasks"],
                },
                indent=2,
            )
        )
        return 0
    verify_upstream()
    with campaign_lock(directory):
        if (directory / "manifest.json").exists():
            manifest = read_json(directory / "manifest.json")
            state = read_json(directory / "state.json")
            if (
                manifest["tasks"] != settings["tasks"]
                or manifest["retry_policy"] != retry_policy
                or manifest["evaluation_identity"] != evaluation_identity()
            ):
                raise InfrastructureError(
                    "configuration_drift",
                    f"Existing {kind} selection, retries, or evaluator changed",
                )
            if state["status"] == "complete":
                refresh_campaign(directory)
                return 0
            if not resuming:
                raise InfrastructureError(
                    "paused",
                    f"Existing {kind} run needs explicit --resume; completed attempts will be preserved",
                )
        else:
            if any(path.name != "runner.lock" for path in directory.iterdir()):
                raise InfrastructureError(
                    "output_exists", f"Choose an empty {kind} output directory"
                )
            manifest = {
                "kind": kind,
                "level": level,
                "created_at": now(),
                "dataset_revision": REVISION,
                "dataset_sha256": DATA_SHA,
                "settings_sha256": settings_sha256,
                "tasks": settings["tasks"],
                "configuration": CONFIG,
                "retry_policy": retry_policy,
                "evaluation_identity": evaluation_identity(),
                "max_workers": workers,
                "revisions": [source_revision()],
            }
            state = {
                "status": "prepared",
                "workers": workers,
                "active": {},
                "pause": None,
                "preflights": [],
                "started_at": now(),
                "finished_at": None,
                "errors": [],
            }
            atomic_json(directory / "manifest.json", manifest)
            atomic_json(directory / "state.json", state)
        live = {}
        stopping = False

        def stop_handler(signum, frame):
            nonlocal stopping
            stopping = True

        previous = {
            sig: signal.signal(sig, stop_handler)
            for sig in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            if resuming:
                # The campaign lock alone does not prove abandoned workers are dead.
                for active in state.get("active", {}).values():
                    try:
                        os.kill(active["pid"], 0)
                    except ProcessLookupError:
                        continue
                    raise InfrastructureError(
                        "concurrent_runner",
                        f"Saved worker PID {active['pid']} is still live",
                    )
                manifest["revisions"].append(source_revision())
                atomic_json(directory / "manifest.json", manifest)
                state["active"] = {}
            state.update(status="preflight", pause=None, workers=workers)
            atomic_json(directory / "state.json", state)
            refresh_campaign(directory)
            # Only check the routes that unfinished tasks can still use; finished
            # tasks never start a browser again.
            unfinished = [
                row
                for row in manifest["tasks"]
                if not (
                    (task_directory(directory, row) / "state.json").exists()
                    and read_json(task_directory(directory, row) / "state.json")[
                        "status"
                    ]
                    in TERMINAL
                )
            ]
            for (
                browser,
                full_page,
                mode,
                mcp_mode,
                controller_model,
                controller_reasoning,
            ) in required_preflights(unfinished):
                if stopping:
                    raise InfrastructureError(
                        "interrupted", "User requested benchmark stop"
                    )
                check_revision(manifest)
                for retry in range(3):
                    target = (
                        directory
                        / "preflight-routes"
                        / (
                            f"{browser}-{'full' if full_page else 'viewport'}"
                            f"{'-' + mcp_mode if mcp_mode != 'agentic' else ''}{'-' + controller_model if controller_model else ''}{'-' + controller_reasoning if controller_reasoning else ''}-{time.time_ns()}"
                        )
                    )
                    target.mkdir(parents=True)
                    route = {
                        "browser": browser,
                        "browser_mode": mode,
                        "full_page_screenshots": full_page,
                        "preflights": [],
                    }
                    if mcp_mode != "agentic":
                        route["mcp_mode"] = mcp_mode
                    if controller_model:
                        route["controller_model"] = controller_model
                    if controller_reasoning:
                        route["controller_reasoning"] = controller_reasoning
                    try:
                        preflight(target, route)
                        break
                    except InfrastructureError as error:
                        if (
                            error.category not in {"controller_failure", "preflight"}
                            or retry == 2
                        ):
                            raise
                        print(
                            f"Retrying ordinary preflight model miss ({retry + 1}/2): {error}",
                            flush=True,
                        )
                state["preflights"].append(
                    {
                        "browser": browser,
                        "full_page_screenshots": full_page,
                        "browser_mode": mode,
                        "path": str(target.relative_to(directory)),
                        "status": "passed",
                        **({"mcp_mode": mcp_mode} if mcp_mode != "agentic" else {}),
                        **(
                            {"controller_model": controller_model}
                            if controller_model
                            else {}
                        ),
                        **(
                            {"controller_reasoning": controller_reasoning}
                            if controller_reasoning
                            else {}
                        ),
                    }
                )
                atomic_json(directory / "state.json", state)
            state["status"] = "running"
            atomic_json(directory / "state.json", state)
            refresh_campaign(directory)
            completed = set()
            pending = []
            for settings in manifest["tasks"]:
                root = task_directory(directory, settings)
                task_state = (
                    read_json(root / "state.json")
                    if (root / "state.json").exists()
                    else fresh_task_state(settings)
                )
                if task_state["status"] in TERMINAL:
                    for entry in task_state["attempts"]:
                        if entry["status"] == "complete":
                            validate_finished_attempt(entry, root)
                    completed.add(settings["task"]["task_id"])
                else:
                    pending.append(settings)
            issue_streak = []
            while pending or live:
                if stopping:
                    raise InfrastructureError(
                        "interrupted", "User requested benchmark stop"
                    )
                check_revision(manifest)
                while pending and len(live) < workers:
                    row = pending.pop(0)
                    task_id = row["task"]["task_id"]
                    root = task_directory(directory, row)
                    root.mkdir(parents=True, exist_ok=True)
                    log = open(root / f"worker-{time.time_ns()}.log", "w")
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "omw.parallel",
                            "--worker",
                            task_id,
                            "--output",
                            str(directory),
                        ],
                        cwd=ROOT,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    live[task_id] = (process, log, row)
                    state["active"][task_id] = {
                        "pid": process.pid,
                        "position": row["position"],
                        "started_at": now(),
                    }
                    atomic_json(directory / "state.json", state)
                    print(
                        f"Started {level} {row['position']:03}/{total} (PID {process.pid}, {len(live)}/{workers} workers)",
                        flush=True,
                    )
                for task_id, (process, log, row) in list(live.items()):
                    result = process.poll()
                    if result is None:
                        continue
                    log.close()
                    del live[task_id]
                    del state["active"][task_id]
                    root = task_directory(directory, row)
                    task_state = (
                        read_json(root / "state.json")
                        if (root / "state.json").exists()
                        else fresh_task_state(row)
                    )
                    if result == 0 and task_state["status"] in TERMINAL:
                        completed.add(task_id)
                        issue_streak.clear()
                        print(
                            f"Finished {level} {row['position']:03}: {task_state['status']} ({len(completed)}/{total})",
                            flush=True,
                        )
                    else:
                        error = (
                            task_state["errors"][-1]
                            if task_state["errors"]
                            else {
                                "category": "worker_crash",
                                "reason": f"Worker exited {result}",
                                "at": now(),
                            }
                        )
                        state["errors"].append(
                            {**error, "task_id": task_id, "position": row["position"]}
                        )
                        issue_streak.append(error["category"])
                        if (
                            error["category"] in CRITICAL
                            or error["category"] == "interrupted"
                            or issue_streak[-3:] == [error["category"]] * 3
                        ):
                            raise InfrastructureError(
                                error["category"],
                                f"{level} {row['position']}: {error['reason']}; see {root}",
                            )
                        # Local browser/evidence trouble gets a fresh process/session.
                        pending.append(row)
                    atomic_json(directory / "state.json", state)
                refresh_campaign(directory)
                if live:
                    time.sleep(5)
            state.update(status="complete", active={}, finished_at=now())
            atomic_json(directory / "state.json", state)
            summary = refresh_campaign(directory)
            print(
                f"Complete: {summary['finished']}/{total}; {summary['webjudge_successes']} WebJudge passes, "
                f"{summary['webjudge_failures']} failures. Progress: {ROOT / ledger}",
                flush=True,
            )
            return 0
        except BaseException as error:
            # Signal workers individually: their main thread drains MCP/browser
            # evidence before exiting. Never kill unrelated Chrome windows.
            for process, _, _ in live.values():
                signal_process(process.pid, signal.SIGINT)
            deadline = time.monotonic() + 180
            while live and time.monotonic() < deadline:
                for task_id, (process, log, _) in list(live.items()):
                    if process.poll() is not None:
                        log.close()
                        del live[task_id]
                if live:
                    time.sleep(1)
            category = getattr(
                error,
                "category",
                "interrupted"
                if isinstance(error, KeyboardInterrupt)
                else "runner_error",
            )
            state.update(
                status="paused",
                pause={
                    "category": category,
                    "reason": str(error),
                    "at": now(),
                    "explicit_resume_required": True,
                    "surviving_workers": [p.pid for p, _, _ in live.values()],
                },
            )
            state["active"] = {
                task_id: value
                for task_id, value in state["active"].items()
                if task_id in live
            }
            atomic_json(directory / "state.json", state)
            refresh_campaign(directory)
            print(f"Paused: {category}: {error}", flush=True)
            return 2
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Internal campaign task worker")
    parser.add_argument("--worker", required=True)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    raise SystemExit(run_one(arguments.output, arguments.worker))

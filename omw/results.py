"""Cross-level results built from the easy, medium and hard campaign checkpoints."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from statistics import median

from .core import CONFIG, REVISION, ROOT, InfrastructureError, atomic_json, now, policy_mcp_mode, read_json
from .parallel import campaign_snapshot, refresh_campaign
from .markdown import atomic_markdown, inline, link

CAMPAIGNS = {"easy": "runs/easy", "medium": "runs/medium", "hard": "runs/hard"}
LEDGERS = {"easy": "EASY.md", "medium": "MEDIUM.md", "hard": "HARD.md"}
STATUSES = ("success", "updated", "failure")
ISSUE_JUDGE = "https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/22"
ISSUE_TASKS = "https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/23"
ISSUES = "https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/"
# Upstream task-update ticket for each updated task, proposed through the CONTRIBUTING.md form.
UPSTREAM_TICKETS = {
    "92160852a6bbbc165cee4e14ab0b1d59": 32,  # easy 47 ups.com
    "db1ffb5e60578597d1c3aa3c389ac7b1": 33,  # easy 74 google.com/shopping
    "f389398d2eeb29e5571e00439c57eb76": 35,  # easy 80 theweathernetwork.com
    "255bf27c43fd3f9254d6b81a5f36d3a9": 36,  # medium 21 landwatch.com
    "62f1626ce249c31098854f8b38bdd6cf_110325": 29,  # medium 60 microcenter.com
    "199be0b54a436daee74247971fc684ee_070826": 31,  # hard 7 dillards.com
    "1bc154377120ec15b18dbabdba49c741_051526": 26,  # hard 10 stubhub.com
    "5dec0e6620849459f29e6465982c597e": 30,  # hard 23 bestbuy.com
    "9af05e392cf3f5a8ff17aa764ba5bda6": 34,  # hard 40 bbb.org
    "c577a14301a725e09ccd269a3e0b271e_110325": 27,  # hard 58 wineaccess.com
    "d1970c16271496cbbe166ecbecc0a1d8": 28,  # hard 64 macyswineshop.com
    "dcd26e662a616d373ddd339747c6ce5b": 38,  # hard 67 healthline.com
    "fc53ddd3421411a41c1020a3fdc84ec4_070826": 37,  # hard 77 bestbuy.com
}


def rates(counts, total):
    passed, updated = counts["success"], counts["updated"]
    return {"tasks": total, **{status: counts[status] for status in STATUSES},
        "unfinished": total - sum(counts[status] for status in STATUSES),
        "pass_rate": (passed + updated) / total if total else None,
        "pass_rate_passed_only": passed / total if total else None}


def upstream_ticket(task_id, status):
    """The upstream ticket proposing an updated task's change; every updated task must have one."""
    if status != "updated":
        return None
    if task_id not in UPSTREAM_TICKETS:
        raise InfrastructureError("configuration_drift", f"Updated task {task_id} has no upstream ticket")
    return ISSUES + str(UPSTREAM_TICKETS[task_id])


def task_text(directory, settings, state):
    """The task text the final attempt ran, and the published text when an updated task changed it."""
    published = settings["task"]["confirmed_task"]
    attempt = Path(directory) / (state["selected"] or {}).get("attempt", "")
    ran = read_json(attempt / "task.json")["confirmed_task"] if (attempt / "task.json").is_file() else published
    if (ran != published) != (state["status"] == "updated"):
        raise InfrastructureError("configuration_drift", f"Task {settings['task']['task_id']} ran {ran!r} with status {state['status']}")
    return ran, published if ran != published else None


# Codex input tokens of one model request before any task content: system prompt and tool definitions, measured
# with the campaign's exact Codex + Alumnium MCP configuration and the 8-token prompt "Say hello. Do not
# call any tools." (8,408 agentic and 8,404 direct for gpt-5.6-sol), minus that prompt.
CODEX_SETUP_TOKENS = {"gpt-5.6-sol": 8400}
# Task prompt characters per token: easy #80's prompt with a no-op instruction (3,780 characters) cost 9,137 input
# tokens, 731 more than the 33-character trivial prompt.
PROMPT_CHARS_PER_TOKEN = 5.13


def codex_session(attempt, usage, model):
    """Estimate the distinct tokens of a Codex session from its reported usage.

    Codex re-sends the whole conversation with every model request, so reported input counts the setup (system prompt,
    tool definitions and task prompt) once per request plus everything added so far. With one request per tool call
    plus one per turn, and the conversation growing by a similar amount at each step, the content added over the
    session is twice the re-sent remainder divided by the number of requests.
    """
    events = [json.loads(line) for line in (attempt / "codex-events.jsonl").read_text().splitlines() if line.startswith("{")]
    requests = sum(1 for e in events if e.get("type") == "turn.completed"
        or (e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "mcp_tool_call"))
    if not requests or not usage.get("input_tokens"):
        return None
    prompt = (attempt / "prompt.txt").read_text() if (attempt / "prompt.txt").exists() else ""
    setup = CODEX_SETUP_TOKENS[model] + len(prompt) / PROMPT_CHARS_PER_TOKEN
    added = 2 * max(usage["input_tokens"] - requests * setup, 0) / requests
    output = usage.get("output_tokens", 0)
    return {"requests": requests, "setup_tokens": round(setup), "added_tokens": round(added), "output_tokens": output,
        "total_tokens": round(setup + added + output)}


def judge_thoughts(evaluation):
    """The deciding WebJudge verdict's reasoning, without its status line."""
    if not evaluation or not (evaluation / "verdict.json").exists():
        return ""
    response = read_json(evaluation / "verdict.json").get("response", "")
    return response.split("\nStatus:")[0].removeprefix("Thoughts:").strip()


def final_attempt(root, state):
    """Configuration and usage of the attempt that decided a task's final status."""
    selected = state["selected"] or {}
    attempt = root / selected["attempt"] if selected.get("attempt") else None
    if not attempt or not attempt.exists():
        return {}
    policy = read_json(attempt / "session-policy.json") if (attempt / "session-policy.json").exists() else {}
    codex = read_json(attempt / "effective-config.json").get("codex", {}) if (attempt / "effective-config.json").exists() else {}
    execution = read_json(attempt / "execution.json") if (attempt / "execution.json").exists() else {}
    usage = Counter()
    for entry in execution.get("controller_usage", []):
        usage.update({key: value for key, value in (entry or {}).items() if isinstance(value, (int, float))})
    evaluator = Counter()
    evaluation = root / selected["evaluation"] if selected.get("evaluation") else None
    if evaluation and (evaluation / "requests/usage.json").exists():
        for request in read_json(evaluation / "requests/usage.json"):
            evaluator.update({key: value for key, value in (request.get("usage") or {}).items() if isinstance(value, (int, float))})
    entry = next((entry for entry in state["attempts"] if entry["attempt"] == selected["attempt"]), {})
    seconds = next((e.get("seconds") for e in entry.get("evaluations", []) if e["path"] == selected.get("evaluation")), None)
    model = codex.get("model", CONFIG["controller"]["model"])
    session = codex_session(attempt, usage, model) if (attempt / "codex-events.jsonl").exists() else None
    return {"attempt": attempt, "evaluation": evaluation, "browser": policy.get("browser", selected.get("browser")),
        "mcp_mode": policy_mcp_mode(policy) if policy else "agentic",
        "controller_model": model, "controller_session": session,
        "full_page_screenshots": policy.get("capabilities", {}).get("alumnium:options", {}).get("fullPageScreenshot"),
        "controller_usage": dict(usage), "evaluator_usage": dict(evaluator),
        "browser_seconds": execution.get("duration_seconds"), "evaluation_seconds": seconds, "judge_thoughts": judge_thoughts(evaluation)}


def collect_results(root=None):
    root = Path(root or ROOT)
    levels, tasks = {}, []
    totals = Counter()
    alumnium, evaluators = [], {}
    for level, path in CAMPAIGNS.items():
        directory = root / path
        rows, summary = campaign_snapshot(directory)
        manifest = read_json(directory / "manifest.json")
        alumnium.append(manifest["configuration"]["alumnium"])
        evaluators[level] = manifest["evaluation_identity"]["evaluator"]
        notes = read_json(root / f"{level}-notes.json") if (root / f"{level}-notes.json").exists() else {}
        counts = Counter(row["state"]["status"] for row in rows)
        if set(counts) - set(STATUSES) - {"pending", "running", "error"}:
            raise InfrastructureError("configuration_drift", f"Unknown task statuses in {path}: {sorted(set(counts) - set(STATUSES))}")
        totals.update(counts)
        levels[level] = {**rates(counts, len(rows)), "browser_attempts": summary["browser_attempts"],
            "evaluations": summary["evaluations"], "ledger": LEDGERS[level]}
        for row in rows:
            settings, state = row["settings"], row["state"]
            final = final_attempt(row["directory"], state)
            ran, original = task_text(row["directory"], settings, state)
            tasks.append({"level": level, "position": settings["position"], "task_id": settings["task"]["task_id"],
                "website": settings["task"]["website"], "task": ran, "original_task": original, "status": state["status"],
                "webjudge": (state["selected"] or {}).get("webjudge"), "reason": settings.get("classification_reason"),
                "notes": notes.get(settings["task"]["task_id"], ""), "attempts": len(state["attempts"]),
                "upstream_ticket": upstream_ticket(settings["task"]["task_id"], state["status"]),
                "evaluations": sum(len(entry["evaluations"]) for entry in state["attempts"]),
                **{key: (str(value) if isinstance(value, Path) else value) for key, value in final.items()}})
    overall = {**rates(totals, len(tasks)), "browser_attempts": sum(level["browser_attempts"] for level in levels.values()),
        "evaluations": sum(level["evaluations"] for level in levels.values())}
    usage = {"controller": Counter(), "evaluator": Counter()}
    session = Counter()
    for task in tasks:
        usage["controller"].update(task.get("controller_usage", {}))
        usage["evaluator"].update(task.get("evaluator_usage", {}))
        session.update(task.get("controller_session") or {})
    durations = {name: [task[key] for task in tasks if task.get(key) is not None]
        for name, key in (("browser", "browser_seconds"), ("evaluation", "evaluation_seconds"))}
    # Report what the campaigns ran with, which may predate the current CONFIG.
    # Levels may record different WebJudge evaluators; browser runs must share the Alumnium model.
    if any(model != alumnium[0] for model in alumnium):
        raise InfrastructureError("configuration_drift", "Campaigns ran with different Alumnium models")
    return {"updated_at": now(), "dataset_revision": REVISION, "controller": CONFIG["controller"],
        "alumnium": alumnium[0], "evaluators": evaluators,
        "selection_policy": "Each campaign's selected final attempt and the WebJudge evaluation that decided it.",
        "overall": overall, "by_difficulty": levels,
        "final_attempts": {key: dict(Counter(str(task.get(key)) for task in tasks))
            for key in ("browser", "mcp_mode", "controller_model")},
        "usage_final_attempts": {name: dict(values) for name, values in usage.items()},
        "controller_session_final_attempts": dict(session),
        "latency_final_attempts": {name: {"tasks": len(values), "total_seconds": sum(values),
            "median_seconds": median(values) if values else None} for name, values in durations.items()},
        "tasks": tasks}


def judges(evaluators, code=lambda model: f"`{model}`"):
    """WebJudge model per difficulty, grouped: "AWS Bedrock Converse `m` (easy); Azure ... `n` (medium, hard)"."""
    groups = {}
    for level, evaluator in evaluators.items():
        groups.setdefault(json.dumps(evaluator, sort_keys=True), (evaluator, []))[1].append(level)
    if len(groups) == 1:
        evaluator, _ = next(iter(groups.values()))
        return f"{evaluator['provider']} {code(evaluator['model'])}, {evaluator['reasoning']} reasoning"
    return "; ".join(f"{e['provider']} {code(e['model'])}, {e['reasoning']} reasoning ({', '.join(levels)})" for e, levels in groups.values())


def percent(value):
    return f"{value:.1%}" if value is not None else "—"


def render_results(result, directory=None):
    directory = Path(directory or ROOT)
    overall = result["overall"]
    lines = ["# Online-Mind2Web overall results", "", f"Updated: {result['updated_at']} (UTC).", "",
        f"All {overall['tasks']} published tasks, one final attempt each: **{percent(overall['pass_rate'])}** "
        f"({overall['success'] + overall['updated']}/{overall['tasks']}) counting updated tasks as passes. "
        f"{overall['success']} passed as written, {overall['updated']} passed an updated task, "
        f"and {overall['failure']} failed.", "",
        f"Controller: Codex on ChatGPT subscription `{result['controller']['model']}`, {result['controller']['reasoning']} reasoning, "
        "unless a task's ledger row names another model or Alumnium MCP mode. "
        f"Alumnium: `{result['alumnium']['model']}`, agentic mode by default.",
        f"WebJudge: {judges(result['evaluators'])}; pinned protocol 1, score threshold 3; "
        f"the WebJudge backbone recommended upstream ([OSU-NLP-Group/Online-Mind2Web#22]({ISSUE_JUDGE})).", "",
        "Updated tasks cannot be completed as written on the current websites, or WebJudge cannot verify them as written; "
        "they passed with a minimal change to the task text, quoted in the reason. "
        "Each change is proposed upstream in its own ticket, linked in the table below.", "",
        "| Difficulty | Tasks | Passed | Updated | Failed | Pass rate | Passed only | Ledger |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for label, values in [*result["by_difficulty"].items(), ("overall", overall)]:
        ledger = link(values["ledger"], directory / values["ledger"], directory) if values.get("ledger") else "—"
        name = f"**{label.capitalize()}**" if label == "overall" else label.capitalize()
        lines.append(f"| {name} | {values['tasks']} | {values['success']} | {values['updated']} | {values['failure']} | "
            f"{percent(values['pass_rate'])} | {percent(values['pass_rate_passed_only'])} | {ledger} |")
    if overall["unfinished"]:
        lines += ["", f"Unfinished tasks: {overall['unfinished']}; every rate uses all published tasks as its denominator."]
    lines += ["", "Results include retries: each task ran up to six browser attempts and up to six WebJudge evaluations per attempt, "
        f"{overall['browser_attempts']} browser attempts and {overall['evaluations']} evaluations in total. "
        "Only the final attempt and its deciding evaluation are kept; earlier ones were removed on Oct 22, 2026.", "",
        "## Tasks that did not pass as written", "",
        "| Level | # | Website and task | Status | Reason | Evidence |", "| --- | ---: | --- | --- | --- | --- |"]
    for task in result["tasks"]:
        if task["status"] == "success":
            continue
        clip = lambda text, size: text[:size - 3] + "…" if len(text) > size else text
        if task["reason"]:
            reason = clip(task["reason"], 400)
        else:
            # Failures lead with the deciding verdict's reasoning; notes may predate the current judge.
            reason = " ".join(part for part in (task.get("judge_thoughts") and f"Judge: {clip(task['judge_thoughts'], 600)}",
                task["notes"] and f"Notes: {clip(task['notes'], 300)}") if part)
        evidence = []
        if task.get("upstream_ticket"):
            evidence.append(f"[ticket]({task['upstream_ticket']})")
        if task.get("attempt"):
            evidence.append(link("screenshots", Path(task["attempt"]) / "export/result.json", directory))
        if task.get("evaluation"):
            evidence.append(link("judge", Path(task["evaluation"]) / "verdict.json", directory))
        text = f"Updated: {inline(task['task'])}<br>Original: {inline(task['original_task'])}" if task.get("original_task") else inline(task["task"])
        lines.append(f"| {task['level']} | {task['position']} | [{inline(task['website'])}]({task['website']})<br>{text} | "
            f"{task['status']} | {inline(reason)} | {' · '.join(evidence) or '—'} |")
    names = {"browser": "Browser", "mcp_mode": "Alumnium MCP mode", "controller_model": "Controller model"}
    lines += ["", "## Final attempt configuration", "",
        "Retries switched browsers, screenshot modes, MCP modes and controller models per task; these counts describe the final attempts.", "",
        "| Setting | Tasks |", "| --- | --- |"]
    for key, counts in result["final_attempts"].items():
        lines.append(f"| {names[key]} | {', '.join(f'{value}: {count}' for value, count in sorted(counts.items(), key=lambda item: -item[1]))} |")
    lines += ["", "## Usage and latency of final attempts", "", "Earlier retries and evaluations are excluded.", "",
        "| Component | Input tokens | Cached input tokens | Output tokens |", "| --- | ---: | ---: | ---: |"]
    for component, usage in result["usage_final_attempts"].items():
        lines.append(f"| {component} | {usage.get('input_tokens', 0):,} | {usage.get('cached_input_tokens', 0):,} | {usage.get('output_tokens', 0):,} |")
    session = result["controller_session_final_attempts"]
    if session:
        lines += ["", f"Controller input above counts the whole conversation again for each of about {session['requests']:,} model requests. "
            f"Estimated distinct controller tokens: {session['total_tokens']:,} ({session['setup_tokens']:,} setup, i.e. system prompt, "
            f"tool definitions and task prompt once per task; {session['added_tokens']:,} added during sessions; {session['output_tokens']:,} output)."]
    for component, values in result["latency_final_attempts"].items():
        if values["median_seconds"] is not None:
            lines += ["", f"{component.capitalize()} duration: {values['total_seconds'] / 3600:.1f} hours total; "
                f"{values['median_seconds']:.0f} seconds median across {values['tasks']} tasks."]
    lines += ["", "Refresh the ledgers and this report with `./run.sh progress`; it reads saved checkpoints and evidence only, "
        "without browser or model calls. [RESULTS.json](RESULTS.json) lists every task with its final attempt.", "",
        f"Dataset revision: `{result['dataset_revision']}`. Published difficulty labels are preserved.", ""]
    return "\n".join(lines)


def refresh_results():
    """Refresh the easy, medium and hard ledgers, then the cross-level results."""
    for path in CAMPAIGNS.values():
        refresh_campaign(ROOT / path)
    result = collect_results(ROOT)
    atomic_json(ROOT / "RESULTS.json", result)
    atomic_markdown(ROOT / "RESULTS.md", render_results(result, ROOT))
    print(f"Updated {ROOT / 'RESULTS.md'}: {result['overall']}")
    return 0

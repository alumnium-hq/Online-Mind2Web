import argparse
import json
from pathlib import Path

from .campaign import campaign_lock, configure_resume, pause, preflight, prepare, report, run
from .batch import run_batch
from .core import BROWSERS, LEVELS, MCP_MODES, ROOT, InfrastructureError, read_json
from .individual import judge_attempt, list_tasks, run_task
from .judge_scan import judge_all
from .results import refresh_results
from .html_report import generate_html_report
from .easy import refresh_easy, run_easy
from .hard import refresh_hard, run_hard
from .medium import refresh_medium, run_medium
from .reexport import reexport_attempt


def main():
    parser = argparse.ArgumentParser(description="Online-Mind2Web with Codex + Alumnium")
    campaign_commands = ["prepare", "preflight", "pilot", "run", "status", "resume", "report"]
    parser.add_argument("command", choices=campaign_commands + ["tasks", "task", "batch", "judge", "reexport", "progress", "easy", "progress-easy", "medium", "progress-medium", "hard", "progress-hard", "report-html"],
        help="progress refreshes EASY.md, MEDIUM.md, HARD.md and RESULTS.md/RESULTS.json from saved checkpoints and cached verdicts without browser/model calls")
    parser.add_argument("--campaign", type=Path, help="Campaign directory (default: campaigns/sol-low-luna)")
    parser.add_argument("--pilot-only", action="store_true", help="Stop after the 15 selected pilot tasks, including on resume")
    parser.add_argument("--through-batch", type=int, help="For run/resume: stop after this original campaign batch (1–10); preserved on resume")
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument("--headful", action="store_const", const="headful", dest="browser_mode", help="Visible Chrome for task/batch (default), or this and later resumes")
    browser.add_argument("--headless", action="store_const", const="headless", dest="browser_mode", help="Headless Chrome for task/batch, or this and later resumes")
    parser.add_argument("--retry-pilot", nargs="+", type=int, help="On explicit resume, retry these original pilot positions (1–15)")
    parser.add_argument("--task-id", help="For task: exact ID from any of the 300 dataset tasks; automatically runs WebJudge")
    parser.add_argument("--browser", choices=BROWSERS, help="For task/batch: browser launcher (default: selenium); cloakbrowser-legacy uses Playwright and the free legacy CloakBrowser build")
    parser.add_argument("--mcp-mode", choices=MCP_MODES, help="For task: Alumnium MCP mode (default: agentic)")
    parser.add_argument("--viewport-screenshots", action="store_true", help="For task: disable full-page screenshots for this run; record the exception in its configuration")
    parser.add_argument("--maximized-window", action="store_true", help="For task: headful playwright/cloakbrowser-legacy in a maximized window instead of 1280x960; record the exception in its configuration")
    parser.add_argument("--search", help="For tasks: case-insensitive match in ID, website, or task text")
    parser.add_argument("--level", choices=LEVELS, help="For tasks/batch: published difficulty bucket")
    parser.add_argument("--json", action="store_true", help="For tasks: print matching task records as JSON")
    parser.add_argument("--attempt", type=Path, help="For judge/reexport: sealed browser attempt directory, containing export/result.json")
    parser.add_argument("--output", type=Path, help="Task/judge/reexport output, or batch checkpoint directory")
    parser.add_argument("--recover-cleanup", action="store_true", help="For reexport: explicitly recover drained screenshots/transcript after a cleanup timeout; preserve its infrastructure outcome")
    parser.add_argument("--recover-start-count", action="store_true", help="For reexport: recover a completed single browser session whose schema-rejected start calls caused a counting error; preserve the original outcome")
    parser.add_argument("--recover-jsonl-reader", action="store_true", help="For reexport: recover completed sealed browser work rejected by the old Unicode JSONL reader")
    parser.add_argument("--workers", type=int, help="For easy/medium/hard: independent task workers (1–4, default: 4)")
    parser.add_argument("--start", type=int, help="For batch: first position in task-ID order, starting at 1 (default: 1)")
    parser.add_argument("--count", type=int, help="For batch: number of tasks (default: 10)")
    parser.add_argument("--resume", action="store_true", dest="batch_resume", help="For batch: explicitly resume paused/interrupted work")
    parser.add_argument("--dry-run", action="store_true", help="Preview batch selection or judge cache/pending work without model calls")
    parser.add_argument("--dedupe-images", action="store_true", help="For judge --attempt: when over 50 screenshots qualify, drop ones matching the last kept screenshot of the same size before upstream's first-50 cap")
    parser.add_argument("--root", type=Path, action="append", dest="roots", help="For judge scan: output tree to scan; repeat for multiple trees (default: campaigns/ and runs/)")
    args = parser.parse_args()
    allowed = {"campaign": campaign_commands, "pilot_only": ["pilot", "run", "resume"],
        "through_batch": ["run", "resume"],
        "browser_mode": ["task", "batch", "preflight", "resume"], "browser": ["task", "batch"], "retry_pilot": ["resume"], "task_id": ["task"],
        "viewport_screenshots": ["task"], "maximized_window": ["task"], "mcp_mode": ["task"], "search": ["tasks"], "level": ["tasks", "batch"], "json": ["tasks"], "attempt": ["judge", "reexport"], "output": ["task", "batch", "judge", "reexport"],
        "start": ["batch"], "count": ["batch"], "batch_resume": ["batch", "easy"], "dry_run": ["batch", "judge", "easy"], "roots": ["judge"], "dedupe_images": ["judge"], "recover_cleanup": ["reexport"], "recover_start_count": ["reexport"], "workers": ["easy"]}
    allowed["output"] += ["easy", "progress-easy"]
    allowed["output"] += ["medium", "progress-medium", "hard", "progress-hard", "report-html"]
    allowed["recover_jsonl_reader"] = ["reexport"]
    for option in ("batch_resume", "dry_run", "workers"):
        allowed[option] += ["medium", "hard"]
    for name, commands in allowed.items():
        if getattr(args, name) is not None and getattr(args, name) is not False and args.command not in commands:
            option = {"browser_mode": "--headful/--headless", "batch_resume": "--resume", "roots": "--root"}.get(name, "--" + name.replace("_", "-"))
            parser.error(f"{option} requires {' or '.join(commands)}")
    if args.through_batch is not None and (args.pilot_only or not 1 <= args.through_batch <= 10):
        parser.error("--through-batch requires a value from 1 to 10 without --pilot-only")
    if args.command == "task" and not args.task_id:
        parser.error("task requires --task-id; use tasks to list dataset IDs")
    if args.command == "batch" and not args.level:
        parser.error("batch requires --level")
    if args.command == "reexport" and not args.attempt:
        parser.error("reexport requires --attempt")
    if sum((args.recover_cleanup, args.recover_start_count, args.recover_jsonl_reader)) > 1:
        parser.error("Choose one evidence recovery option")
    if args.command == "judge":
        if args.attempt and (args.roots or args.dry_run):
            parser.error("--root and --dry-run apply to judge scans; omit --attempt")
        if args.output and not args.attempt:
            parser.error("judge --output requires --attempt; scan reports are saved under runs/judge-cache/")
        if args.dedupe_images and not args.attempt:
            parser.error("--dedupe-images requires --attempt")
    if args.command == "tasks":
        tasks = list_tasks(args.search, args.level)
        if args.json:
            print(json.dumps(tasks, indent=2, ensure_ascii=False))
        else:
            for task in tasks:
                print(f"{task['task_id']}  [{task['level']}]  {task['website']}\n  {task['confirmed_task']}\n")
            print(f"{len(tasks)} matching tasks")
        return 0
    if args.command == "task":
        options = {"full_page_screenshots": False} if args.viewport_screenshots else {}
        if args.browser:
            options["browser"] = args.browser
        if args.mcp_mode:
            options["mcp_mode"] = args.mcp_mode
        if args.maximized_window:
            options["window"] = "maximized"
        return run_task(args.task_id, args.output, args.browser_mode or "headful", **options)
    if args.command == "batch":
        options = {"browser": args.browser} if args.browser else {}
        return run_batch(args.level, args.start if args.start is not None else 1, args.count if args.count is not None else 10,
            args.output, args.browser_mode or "headful", args.batch_resume, args.dry_run, **options)
    if args.command == "judge":
        if args.attempt:
            judge_attempt(args.attempt, args.output, **({"dedupe": True} if args.dedupe_images else {}))
            return 0
        return judge_all(args.roots, args.dry_run)
    if args.command == "progress":
        return refresh_results()
    if args.command == "report-html":
        return generate_html_report(args.output)
    if args.command == "easy":
        return run_easy(args.output, args.workers if args.workers is not None else 4, args.batch_resume, args.dry_run)
    if args.command == "progress-easy":
        print(json.dumps(refresh_easy(args.output), indent=2))
        return 0
    if args.command == "medium":
        return run_medium(args.output, args.workers if args.workers is not None else 4, args.batch_resume, args.dry_run)
    if args.command == "progress-medium":
        print(json.dumps(refresh_medium(args.output), indent=2))
        return 0
    if args.command == "hard":
        return run_hard(args.output, args.workers if args.workers is not None else 4, args.batch_resume, args.dry_run)
    if args.command == "progress-hard":
        print(json.dumps(refresh_hard(args.output), indent=2))
        return 0
    if args.command == "reexport":
        options = {"recover_cleanup": True} if args.recover_cleanup else {}
        if args.recover_start_count:
            options["recover_start_count"] = True
        if args.recover_jsonl_reader:
            options["recover_jsonl_reader"] = True
        reexport_attempt(args.attempt, args.output, **options)
        return 0
    directory = (args.campaign or ROOT / "campaigns/sol-low-luna").resolve()
    if args.command == "status":
        state = read_json(directory / "state.json")
        print(json.dumps({"status": state["status"], "evaluated": len(state["completed"]), "pilot_passed": state["pilot_passed"], "active": state["active"], "pause": state["pause"]}, indent=2))
        return 0
    with campaign_lock(directory):
        manifest = prepare(directory)
        state = read_json(directory / "state.json")
        configure_resume(directory, manifest, state, args.browser_mode, args.retry_pilot)
        if args.command == "prepare":
            print(f"Prepared {directory}: 15 pilot tasks, batches {[len(b) for b in manifest['selection']['batches']]}")
        elif args.command == "report":
            report(directory, manifest, state)
            print(directory / "report.md")
        elif args.command == "preflight":
            try:
                preflight(directory, state)
            except BaseException as error:
                pause(directory, state, error)
                report(directory, manifest, state)
                return 2
        else:
            pilot_only = True if args.command == "pilot" or args.pilot_only else None if args.command == "resume" else False
            return run(directory, manifest, state, pilot_only=pilot_only, resuming=args.command == "resume", through_batch=args.through_batch)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except InfrastructureError as error:
        print(f"{error.category}: {error}")
        raise SystemExit(2)

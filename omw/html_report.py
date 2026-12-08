"""Browsable HTML report: overall results plus one page per task with its transcript, screenshots and verdict."""

from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import cache
from pathlib import Path

from PIL import Image

from .core import CONFIG, ROOT, read_json
from .results import collect_results, judge_thoughts, percent

THUMB_WIDTH = 360
THUMB_HEIGHT = 270
# WebP cannot encode images taller than this, so the tallest full-page screenshots are viewed as JPEG.
WEBP_MAX_SIZE = 16383
RESULT_PREVIEW = 4000
# Longer retrieved data is collapsed behind its first line.
GET_PREVIEW = 600
# The pinned WebJudge sends at most this many images scoring at or above the threshold to its final judgment.
JUDGE_MAX_IMAGES = 50
STATUS_LABELS = {"success": "Passed", "failure": "Failed"}


def shown_status(status):
    """The report counts a task passed with a minimally updated task text as passed."""
    return "success" if status == "updated" else status


def esc(value):
    return html.escape(str(value if value is not None else ""))


def text_block(value):
    return esc(value).replace("\n", "<br>")


def duration(seconds):
    if seconds is None:
        return "—"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


def tokens(value):
    if not value:
        return "—"
    return (f"{value / 1_000_000:.2f}M" if value >= 1_000_000 else f"{value / 1000:.1f}K" if value >= 1000 else f"{value:.0f}") + " tok"


def page_name(task):
    return f"{task['level']}-{task['position']:03}.html"


def alumnium_usage(attempt):
    files = sorted((attempt / "mcp").glob("*/token-stats.json"))
    return read_json(files[0]).get("total", {}) if files else {}


def evaluation_details(evaluation):
    if not evaluation or not (evaluation / "verdict.json").exists():
        return None
    verdict = read_json(evaluation / "verdict.json")
    summary = read_json(evaluation / "summary.json") if (evaluation / "summary.json").exists() else {}
    usage = {}
    if (evaluation / "requests/usage.json").exists():
        for request in read_json(evaluation / "requests/usage.json"):
            for key, value in (request.get("usage") or {}).items():
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
    scores = verdict.get("image_scores") if isinstance(verdict.get("image_scores"), list) else []
    return {"status": verdict.get("status"), "thoughts": judge_thoughts(evaluation), "key_points": (verdict.get("key_points") or "").strip(),
        "scores": [entry.get("Score") if isinstance(entry, dict) else None for entry in scores],
        "seconds": summary.get("evaluation_seconds"), "usage": usage, "model": (verdict.get("evaluator") or {}).get("model")}


def thumbnail(source, target):
    if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        image = image.convert("RGB")
        scale = THUMB_WIDTH / image.width
        image = image.resize((THUMB_WIDTH, max(1, round(image.height * scale))), Image.Resampling.LANCZOS)
        image.crop((0, 0, THUMB_WIDTH, min(image.height, THUMB_HEIGHT))).save(target, "WEBP", quality=70)


def full_image(source, directory):
    """The screenshot the viewer opens: published with the report, since the run's original PNGs are not."""
    with Image.open(source) as image:
        suffix = ".webp" if max(image.size) <= WEBP_MAX_SIZE else ".jpg"
    return directory / (source.stem + suffix)


def full_size(source, target):
    if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        image = image.convert("RGB")
        if target.suffix == ".webp":
            image.save(target, "WEBP", quality=60)
        else:
            image.save(target, "JPEG", quality=70, optimize=True, progressive=True)


def load_task(task, output):
    attempt = Path(task["attempt"])
    export = read_json(attempt / "export/result.json")
    frames = read_json(attempt / "export/evidence-map.json").get("frames", [])
    evaluation = evaluation_details(Path(task["evaluation"])) if task.get("evaluation") else None
    # The export calls each step's main capture "primary"; name it after the capture mode instead.
    views = {"primary": "full-page" if task.get("full_page_screenshots") else "viewport", "reused_previous": "reused"}
    screenshots = []
    for index, step in enumerate(export["action_history"]):
        frame = frames[index] if index < len(frames) else {}
        source = attempt / "export/trajectory" / step["screenshot"]
        thumb = output / "thumbs" / page_name(task).removesuffix(".html") / (Path(step["screenshot"]).stem + ".webp")
        full = full_image(source, output / "shots" / page_name(task).removesuffix(".html"))
        score = evaluation["scores"][index] if evaluation and index < len(evaluation["scores"]) else None
        screenshots.append({"step": step["step"], "action": step["action"], "url": step.get("url"), "source": source,
            "thumb": thumb, "full": full, "item": frame.get("codex_item_id"), "view": views.get(frame.get("view"), frame.get("view")),
            "frame": frame.get("frame"), "raw_view": frame.get("view"), "score": score})
    recorded = len(screenshots)
    # One capture after each step. Full-page runs also recorded a viewport image of the same state: it is
    # the thumbnail, since full-page thumbnails all crop to the same page top, and opens the full page.
    companions = {shot["frame"]: shot for shot in screenshots if shot["raw_view"] == "viewport"}
    steps = [{**shot, "thumb": companions[shot["frame"]]["thumb"]} if shot["raw_view"] == "primary" and shot["frame"] in companions else shot
        for shot in screenshots if shot["raw_view"] != "viewport"]
    if evaluation:
        threshold = CONFIG["evaluator"]["score_threshold"]
        screenshots = [shot for shot in screenshots if shot["score"] is not None and shot["score"] >= threshold][:JUDGE_MAX_IMAGES]
    events = [json.loads(line) for line in (attempt / "codex-events.jsonl").read_text().splitlines() if line.strip()]
    calls = {}
    for line in (attempt / "mcp/mcp-calls.jsonl").read_text().splitlines():
        entry = json.loads(line)
        calls.setdefault(entry.get("callId"), {})[entry.get("type")] = entry.get("timestamp")
    call_by_item = {frame.get("codex_item_id"): frame.get("call_id") for frame in frames if frame.get("codex_item_id")}
    execution = read_json(attempt / "execution.json")
    answer = (attempt / "final-answer.txt").read_text().strip() if (attempt / "final-answer.txt").exists() else None
    return {**task, "attempt_dir": attempt, "export": export, "screenshots": screenshots, "step_screenshots": steps, "recorded_screenshots": recorded,
        "events": events, "calls": calls,
        "call_by_item": call_by_item, "execution": execution, "answer": answer, "judge": evaluation,
        "prompt": (attempt / "prompt.txt").read_text() if (attempt / "prompt.txt").exists() else "",
        "started_at": read_json(attempt / "process.json").get("started_at") if (attempt / "process.json").exists() else None,
        "alumnium_usage": alumnium_usage(attempt),
        "codex_provider": read_json(attempt / "effective-config.json").get("codex", {}).get("model_provider")
            if (attempt / "effective-config.json").exists() else None}


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def call_time(task, item_id, phase):
    return timestamp(task["calls"].get(task["call_by_item"].get(item_id), {}).get(phase))


def relative(path, directory):
    return esc(os.path.relpath(path, directory))


def shots_html(shots, directory):
    cards = []
    for shot in shots:
        cards.append(f'<figure class="shot" data-full="{relative(shot["full"], directory)}" '
            f'data-caption="{esc(f"Step {shot['step']} · {shot['action']}")}" title="{esc(shot["action"])}">'
            f'<img src="{relative(shot["thumb"], directory)}" loading="lazy" alt="Step {shot["step"]}">'
            f'<figcaption><span>#{shot["step"]} {esc(shot["view"] or "")}</span></figcaption></figure>')
    return f'<div class="shots">{"".join(cards)}</div>' if cards else ""


HIDDEN_ARGUMENTS = {"id", "vision", "capabilities", "script", "save_cache"}


def collapsed(label, text):
    return f'<details><summary>{esc(label)} ({len(text):,} characters)</summary><pre>{esc(text)}</pre></details>'


def tool_calls(calls):
    """Alumnium's own tool calls, such as ClickTool(id='21'), collapsed like the accessibility tree."""
    return f'<details><summary>Tool calls ({len(calls)})</summary><pre class="tools">{esc(chr(10).join(calls))}</pre></details>'


def parsed(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def plain(value):
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return "\n".join(value)
    return value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False)


def pretty(value):
    """Indent JSON given as text or data; other text is shown as is."""
    value = parsed(value) if isinstance(value, str) else value
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def tool_headline(item):
    """A tool call as alumnium#tool(key=value, ...), e.g. alumnium#click(element_id=21)."""
    arguments = item.get("arguments") or {}
    shown = ", ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in arguments.items() if key not in HIDDEN_ARGUMENTS)
    return f'<span class="server">alumnium</span>#{esc(item.get("tool", ""))}(<span class="args">{esc(shown)}</span>)'


def tool_body(item):
    tool = item.get("tool")
    error = item.get("error")
    if error:
        return f'<pre class="error">{esc(error.get("message") if isinstance(error, dict) else error)}</pre>'
    parts = [content.get("text", "") for content in (item.get("result") or {}).get("content") or [] if content.get("type") == "text"]
    blocks = []
    if tool == "execute_javascript" and (item.get("arguments") or {}).get("script"):
        blocks.append(f'<pre class="script">{esc(item["arguments"]["script"])}</pre>')
    if tool == "start":
        capabilities = (item.get("arguments") or {}).get("capabilities")
        if capabilities is not None:
            blocks.append(collapsed("Input", pretty(capabilities)))
        if parts:
            blocks.append(collapsed("Output", pretty(parts[0])))
        return "".join(blocks)
    if tool == "stop" or not parts:
        return "".join(blocks)
    body = parsed(parts[0]) if len(parts) == 1 else None
    if tool == "do" and isinstance(body, dict):
        used = [name for step in body.get("performed_steps") or [] for name in step.get("tools") or []]
        if used:
            blocks.append(tool_calls(used))
        if body.get("changes"):
            blocks.append(f"<p>{text_block(body['changes'])}</p>")
        # The explanation is the model's own reasoning; it only matters when no tool ran.
        if not used and body.get("explanation"):
            blocks.append(f"<p>{text_block(body['explanation'])}</p>")
    elif tool == "check" and isinstance(body, dict):
        blocks.append(f'<p>{text_block(body.get("explanation"))}</p>')
    elif tool == "get" and body is not None:
        text = plain(body)
        blocks.append(collapsed(text[:100].splitlines()[0] + "…", text) if len(text) > GET_PREVIEW else f"<p>{text_block(text)}</p>")
    else:
        calls = [text for text in parts if re.match(r"\w+Tool\(", text) and not text.startswith("ExecuteJavascriptTool(")]
        if calls:
            blocks.append(tool_calls(calls))
        for text in parts:
            if re.match(r"\w+Tool\(", text):
                continue
            if text.lstrip().startswith("<RootWebArea") or len(text) > RESULT_PREVIEW:
                blocks.append(collapsed("Accessibility tree" if text.lstrip().startswith("<") else text[:100].splitlines()[0] + "…", text))
            elif tool != "execute_javascript" or not text.startswith("ExecuteJavascriptTool("):
                blocks.append(f'<div class="tools">{esc(text)}</div>' if len(parts) > 1 or "\n" not in text else f"<pre>{esc(text)}</pre>")
    return "".join(blocks)


def transcript_html(task, directory):
    """Session timeline: screenshot on the left, actor and elapsed time above a dot, message on the right."""
    shots_by_item = {}
    for shot in task["step_screenshots"]:
        shots_by_item.setdefault(shot["item"], []).append(shot)
    started = timestamp(task["started_at"]) or min((timestamp(times.get("started")) for times in task["calls"].values()
        if times.get("started")), default=None)
    last = started
    rows = []

    def elapsed(moment):
        return duration((moment - started).total_seconds()) if moment and started else ""

    def row(moment, message, shots="", kind=""):
        rows.append(f'<div class="entry {kind}"><div class="entry-shot">{shots}</div>'
            f'<div class="entry-mark"><span class="when">{elapsed(moment)}</span><span class="dot"></span></div>'
            f'<div class="entry-message">{message}</div></div>')

    codex = '<div class="headline">Codex</div>'

    for event in task["events"]:
        item = event.get("item") or {}
        if event.get("type") != "item.completed":
            continue
        kind = item.get("type")
        if kind == "agent_message":
            row(last, f"{codex}<p>{text_block(item.get('text'))}</p>", kind="codex")
        elif kind == "reasoning":
            row(last, f'{codex}<p class="thinking">{text_block(item.get("text"))}</p>', kind="codex")
        elif kind == "mcp_tool_call":
            moment = call_time(task, item.get("id"), "started")
            last = call_time(task, item.get("id"), "completed") or moment or last
            failed = item.get("error") or item.get("status") == "failed"
            row(moment, f'<div class="headline">{tool_headline(item)}</div>{tool_body(item)}',
                shots_html(shots_by_item.get(item.get("id"), []), directory), "alumnium failed" if failed else "alumnium")
        elif kind == "error" and "Under-development features" not in (item.get("message") or ""):
            row(last, f'{codex}<pre class="error">{esc(item.get("message"))}</pre>', kind="failed")
    if shots_by_item.get(None):
        row(last, '<div class="headline">Browser</div><p class="system">Captured outside tool calls</p>', shots_html(shots_by_item[None], directory), "system")
    prompt = f'<details class="prompt"><summary>Prompt</summary><pre>{esc(task["prompt"])}</pre></details>'
    return prompt + f'<div class="session">{"".join(rows)}</div>'


STYLE = """
@import url('https://fonts.googleapis.com/css2?family=Press+Start+2P&family=VT323&display=swap');
:root { --bg: #000; --bg2: #080808; --bg3: #101010; --text: #fff; --dim: #aaa; --accent: #00d4ff; --border-dim: #003344;
  --success: #00ff41; --failure: #ff0044; --warning: #ffaa00; --purple: #bf00ff; --info: #7eb8ff; }
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; background: var(--bg); color: var(--text);
  font-size: 14px; line-height: 1.55; padding: 20px 16px; }
a { color: var(--accent); }
.container { max-width: 1400px; margin: 0 auto; }
header { text-align: center; padding: 34px 16px 28px; background: var(--bg2); border: 1px solid var(--accent);
  box-shadow: 0 0 30px rgba(0,212,255,.15); margin-bottom: 24px; }
header h1 { font-family: 'Press Start 2P', monospace; font-size: 1.35em; line-height: 1.6; margin-bottom: 12px; }
header .subtitle { font-family: 'VT323', monospace; color: var(--dim); font-size: 1.35em; letter-spacing: 1px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 14px; margin-bottom: 20px; }
.card { background: var(--bg2); border: 1px solid var(--border-dim); padding: 16px 8px; text-align: center; display: flex; flex-direction: column; justify-content: center; }
.card .value { font-family: 'Press Start 2P', monospace; font-size: 1.05em; color: var(--accent); margin-bottom: 8px; }
.card .label { color: var(--dim); text-transform: uppercase; letter-spacing: 1px; font-size: .85em; }
td.config { white-space: nowrap; }
.icon { display: inline-flex; width: 18px; height: 18px; margin-right: 8px; vertical-align: middle; color: var(--text); cursor: help; }
.icon svg, .icon .mask { width: 100%; height: 100%; }
.icon .mask { background: currentColor; -webkit-mask-size: contain; mask-size: contain; -webkit-mask-repeat: no-repeat; mask-repeat: no-repeat;
  -webkit-mask-position: center; mask-position: center; }
.card .sub { color: var(--dim); font-size: .8em; margin-top: 4px; }
.card .value { white-space: nowrap; }
.help { display: inline-flex; align-items: center; justify-content: center; box-sizing: border-box; width: 1.4em; height: 1.4em; line-height: 1; padding: 0; border: 1px solid var(--dim); border-radius: 50%; cursor: help; margin-left: 4px; vertical-align: middle; letter-spacing: 0; text-indent: 0; }
.card.headline { border-color: var(--accent); }
.notes { color: var(--dim); background: var(--bg2); border-left: 2px solid var(--accent); padding: 12px 14px; margin-bottom: 20px; }
table { width: 100%; border-collapse: collapse; background: var(--bg2); margin-bottom: 22px; }
th, td { border-bottom: 1px solid var(--border-dim); padding: 7px 9px; text-align: left; vertical-align: top; }
th { color: var(--accent); font-weight: normal; text-transform: uppercase; letter-spacing: 1px; font-size: .8em; position: sticky; top: 0; background: var(--bg2); }
tr.total td { color: var(--accent); border-top: 1px solid var(--accent); }
td.num, th.num { text-align: right; white-space: nowrap; }
.table-wrap { overflow-x: auto; }
.diagram { display: grid; grid-template-columns: 1fr minmax(70px, 110px) 1fr minmax(70px, 110px) 1fr minmax(70px, 110px) 1fr; margin: 22px 0; }
.diagram .node { background: var(--bg2); border: 1px solid var(--border-dim); padding: 14px 12px; text-align: center; }
.diagram .role { color: var(--dim); font-size: .8em; text-transform: uppercase; letter-spacing: 1px; }
.diagram .name { font-family: 'Press Start 2P', monospace; font-size: 1.1em; color: var(--accent); margin: 10px 0; }
.diagram .detail { font-size: .92em; }
.diagram .link { display: flex; flex-direction: column; justify-content: center; text-align: center; color: var(--dim); }
.diagram .arrow { display: flex; align-items: center; color: var(--text); line-height: 1; }
.diagram .line { flex: 1; border-top: 1px solid var(--text); }
.diagram .label { font-size: .85em; margin-bottom: 4px; }
@media (max-width: 700px) { .diagram { grid-template-columns: 1fr; }
  .diagram .link { flex-direction: row-reverse; align-items: center; justify-content: center; gap: 10px; height: 64px; }
  .diagram .link .label { margin: 0; flex: 1; text-align: left; }
  .diagram .arrow { flex-direction: column; height: 100%; flex: 1; align-items: flex-end; }
  .diagram .line { border-top: 0; border-left: 1px solid var(--text); margin-right: 4px; }
  .diagram .head { transform: rotate(90deg); } }
tr.task-row { cursor: pointer; }
tr.task-row:hover td { background: var(--bg3); }
.badge { display: inline-block; padding: 1px 7px; border: 1px solid; font-size: .8em; text-transform: uppercase; letter-spacing: 1px; white-space: nowrap; }
.badge.success { color: var(--success); } .badge.failure { color: var(--failure); }
.badge.updated { color: var(--purple); }
.notes.updated { border-left-color: var(--purple); } .notes.updated b { color: var(--purple); font-weight: normal; }
.filters { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
.filters input, .filters select { background: var(--bg2); color: var(--text); border: 1px solid var(--border-dim); padding: 6px 8px; font: inherit; }
.filters input { flex: 1; min-width: 200px; }
h2 { font-family: 'Press Start 2P', monospace; font-size: .85em; color: var(--accent); margin: 26px 0 12px; letter-spacing: 1px; }
.meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 1px; background: var(--border-dim); border: 1px solid var(--border-dim); margin-bottom: 18px; }
.meta div { background: var(--bg2); padding: 9px 12px; }
.meta b { display: block; color: var(--dim); font-weight: normal; font-size: .8em; text-transform: uppercase; letter-spacing: 1px; }
.task-text { font-size: 1.15em; margin-bottom: 16px; }
header.task { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; text-align: left; padding: 22px 24px; }
header.task h1 { margin-bottom: 8px; }
header.task .subtitle { font-size: 1.15em; overflow-wrap: anywhere; }
header.task .task-text { margin: 14px 0 6px; }
header.task .task-url { font-size: 1.15em; margin-bottom: 12px; overflow-wrap: anywhere; }
header.task .configuration { display: flex; flex-wrap: wrap; gap: 8px; }
.chip { display: inline-flex; align-items: center; border: 1px solid var(--border-dim); padding: 3px 9px; color: var(--dim); font-size: .85em; }
.chip .icon { width: 15px; height: 15px; margin-right: 6px; }
header.task .result { text-align: right; color: var(--dim); white-space: nowrap; }
.cards.stats { grid-template-columns: repeat(6, 1fr); }
@media (max-width: 1100px) { .cards.stats { grid-template-columns: repeat(3, 1fr); } }
@media (max-width: 500px) { .cards.stats { grid-template-columns: repeat(2, 1fr); } }
header.task .result .badge { font-size: 1em; padding: 4px 12px; margin-bottom: 6px; }
.answer { background: var(--bg2); border: 1px solid var(--border-dim); padding: 12px 14px; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; font-size: .92em; }
.prompt { background: var(--bg2); border: 1px solid var(--border-dim); padding: 8px 12px; margin-bottom: 14px; }
.prompt summary, .entry summary { cursor: pointer; color: var(--dim); }
.session { position: relative; }
.entry { display: grid; grid-template-columns: 200px 80px minmax(0, 1fr); }
.entry-shot { padding: 6px 12px 14px 0; }
.entry-mark { position: relative; display: flex; flex-direction: column; align-items: center; padding-top: 4px; }
/* The line runs through every dot; the last entry's line stops at its dot (4px padding, a 14px label, 5px margin, half the dot). */
.entry-mark::before { content: ""; position: absolute; top: 0; bottom: 0; left: 50%; width: 2px; transform: translateX(-50%); background: var(--border-dim); }
.entry:last-child .entry-mark::before { bottom: auto; height: 28px; }
.entry-mark .when { position: relative; background: var(--bg); padding: 0 4px; font-size: 11px; color: var(--dim); line-height: 14px; }
.dot { position: relative; width: 11px; height: 11px; border-radius: 50%; margin-top: 5px; background: var(--dim); box-shadow: 0 0 0 4px var(--bg); }
.entry.codex .dot { background: var(--info); } .entry.alumnium .dot { background: var(--accent); }
.entry.failed .dot { background: var(--failure); } .entry.system .dot { background: #444; }
.entry-message { padding: 4px 0 18px 12px; overflow-wrap: anywhere; }
.entry-message p { margin-bottom: 6px; }
.entry .headline { margin-bottom: 4px; color: var(--dim); }
.entry.codex .headline { color: var(--info); } .entry.alumnium .headline { color: var(--accent); }
.headline .args { color: #ffe9a8; }
.tools { color: #ffe9a8; margin-bottom: 6px; }
.entry-message .label { color: var(--dim); font-size: .78em; text-transform: uppercase; letter-spacing: 1px; margin: 4px 0 2px; }
pre.json { background: var(--bg2); padding: 6px 8px; margin-bottom: 6px; max-height: 320px; overflow: auto; }
pre.script { color: #ffe9a8; background: var(--bg2); padding: 6px 8px; margin-bottom: 6px; max-height: 260px; overflow: auto; }
pre.error, .entry.failed .headline { color: var(--failure); }
.system, .thinking { color: var(--dim); }
.thinking { color: #d9b3ff; }
.entry-message details pre { max-height: 420px; overflow: auto; background: var(--bg2); padding: 6px 8px; margin-top: 4px; }
.shots { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.shot { width: 180px; cursor: zoom-in; background: var(--bg); border: 1px solid var(--border-dim); }
.shot img { display: block; width: 100%; height: 135px; object-fit: cover; object-position: top; }
.shot figcaption { display: flex; gap: 6px; align-items: center; padding: 3px 6px; color: var(--dim); font-size: .8em; }
.entry-shot .shots { flex-direction: column; } .entry-shot .shot { width: 100%; } .entry-shot .shot img { height: 140px; }
.judge { background: var(--bg2); border: 1px solid var(--border-dim); padding: 12px 14px; }
.judge h3 { color: var(--dim); font-weight: normal; text-transform: uppercase; letter-spacing: 1px; font-size: .8em; margin: 10px 0 4px; }
.nav { display: flex; justify-content: space-between; margin-bottom: 14px; gap: 12px; }
.modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.94); z-index: 10; }
.modal.active { display: block; }
html.modal-open { overflow: hidden; }
.modal .frame { width: fit-content; max-width: min(1280px, 96vw); max-height: calc(100vh - 72px); margin: 56px auto 16px; overflow: auto; overscroll-behavior: contain;
  border: 1px solid var(--border-dim); scrollbar-color: var(--dim) var(--bg2); }
.modal .frame::-webkit-scrollbar { width: 12px; height: 12px; background: var(--bg2); }
.modal .frame::-webkit-scrollbar-thumb { background: var(--dim); border: 3px solid var(--bg2); }
.modal img { display: block; max-width: 100%; }
.modal .bar { position: fixed; top: 0; left: 0; right: 0; display: flex; gap: 14px; align-items: center; padding: 10px 16px; background: #000c; }
.modal .bar span { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.modal button { background: none; border: 1px solid var(--border-dim); color: var(--text); padding: 4px 12px; font: inherit; cursor: pointer; }
@media (max-width: 700px) { header h1 { font-size: 1em; } header.task { flex-direction: column; align-items: flex-start; }
  header.task .result { text-align: left; } .entry { grid-template-columns: 110px 56px minmax(0, 1fr); } .entry-shot .shot img { height: 80px; } }
"""

MODAL = """
<div class="modal" id="modal"><div class="bar"><button onclick="step(-1)">‹</button><button onclick="step(1)">›</button>
<span id="modal-caption"></span><a id="modal-open" target="_blank">original</a><button onclick="closeModal()">×</button></div>
<div class="frame" id="modal-frame"><img id="modal-image" alt=""></div></div>
<script>
let shots = [];
let current = -1;
function open(shot) {
  shots = [...document.querySelectorAll('.shot')];
  show(shots.indexOf(shot));
}
function show(index) {
  current = Math.max(0, Math.min(shots.length - 1, index));
  const shot = shots[current];
  document.getElementById('modal-image').src = shot.dataset.full;
  document.getElementById('modal-open').href = shot.dataset.full;
  document.getElementById('modal-caption').textContent = `${current + 1}/${shots.length} · ${shot.dataset.caption}`;
  document.getElementById('modal').classList.add('active');
  document.documentElement.classList.add('modal-open');
  document.getElementById('modal-frame').scrollTo(0, 0);
}
function step(delta) { show(current + delta); }
function closeModal() {
  document.getElementById('modal').classList.remove('active');
  document.documentElement.classList.remove('modal-open');
  current = -1;
}
document.querySelectorAll('.shot').forEach(shot => shot.addEventListener('click', () => open(shot)));
// A click on the dark backdrop, outside the screenshot and its bar, closes the viewer.
document.getElementById('modal').addEventListener('click', event => { if (event.target.id === 'modal') closeModal(); });
document.addEventListener('keydown', event => {
  if (current < 0) return;
  if (event.key === 'Escape') closeModal();
  if (event.key === 'ArrowLeft') step(-1);
  if (event.key === 'ArrowRight') step(1);
});
</script>
"""


def page(title, body):
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="icon" href="/favicon.ico"><link rel="icon" type="image/svg+xml" href="/favicon.svg">'
        f'<title>{esc(title)}</title><style>{STYLE}</style></head><body><div class="container">{body}</div></body></html>\n')


def badge(status):
    title = ' title="Passed with a minimally updated task; the original cannot be completed as written"' if status == "updated" else ""
    return f'<span class="badge {shown_status(status)}"{title}>{STATUS_LABELS.get(shown_status(status), status)}</span>'


# OpenAI list prices in USD per 1M tokens (short context), from developers.openai.com/api/docs/pricing.
# Codex ran on Azure Foundry (billed per token) or a ChatGPT subscription, where the cost is the API equivalent.
PRICES = {"gpt-5.6-sol": {"input": 4.00, "cached": 0.40, "output": 20.00},
    "gpt-5.6-luna": {"input": 0.20, "cached": 0.02, "output": 1.20}}


def token_cost(model, input_tokens, cached_tokens, output_tokens):
    price = PRICES[model]
    return ((input_tokens - cached_tokens) * price["input"] + cached_tokens * price["cached"] + output_tokens * price["output"]) / 1_000_000


def task_cost(task):
    codex, alumnium = task.get("controller_usage") or {}, task["alumnium_usage"]
    return (token_cost("gpt-5.6-sol", codex.get("input_tokens", 0), codex.get("cached_input_tokens", 0), codex.get("output_tokens", 0))
        + token_cost("gpt-5.6-luna", alumnium.get("input_tokens", 0), alumnium.get("cache_read", 0), alumnium.get("output_tokens", 0)))


def codex_total(usage):
    return (usage or {}).get("input_tokens", 0) + (usage or {}).get("output_tokens", 0)


def codex_session_total(task):
    """Estimated distinct Codex tokens in the final session; reported usage counts re-sent context per request."""
    return (task.get("controller_session") or {}).get("total_tokens", 0)


def usage_help(input_tokens, cached_tokens, output_tokens):
    """A "?" marker whose tooltip lists input (cached) and output tokens; cached_tokens=None leaves cached out."""
    count = lambda value: tokens(value) if value else "0 tok"
    cached = "" if cached_tokens is None else f" ({count(cached_tokens)} cached)"
    return help_marker(f"Input: {count(input_tokens)}{cached}\nOutput: {count(output_tokens)}")


def help_marker(text):
    """A "?" marker that shows text as its tooltip."""
    return f'<span class="help" title="{esc(text)}">?</span>'


def codex_usage_help(tasks):
    """Codex token usage the API reported for all final sessions."""
    sent = lambda key: sum((task.get("controller_usage") or {}).get(key, 0) for task in tasks)
    return usage_help(sent("input_tokens"), sent("cached_input_tokens"), sent("output_tokens"))


def task_notes(task):
    """An updated task's upstream ticket and reasoning; other tasks show no notes."""
    if task["status"] == "updated":
        ticket = task["upstream_ticket"]
        name = "OSU-NLP-Group/Online-Mind2Web#" + ticket.rsplit("/", 1)[-1]
        return [f'<div class="notes updated"><b>Passed with an updated task.</b> The task above replaces the published task, which cannot be completed as written: '
            f'<i>{esc(task["original_task"])}</i><br><br>The change is proposed upstream in <a href="{esc(ticket)}" target="_blank">{esc(name)}</a>. '
            f'{esc(task["reason"])}</div>']
    return []


def task_page(task, previous, following, directory):
    usage, alumnium, judge = task.get("controller_usage") or {}, task["alumnium_usage"], task["judge"]
    links = []
    if previous:
        links.append(f'<a href="{page_name(previous)}">← {previous["level"]} #{previous["position"]}</a>')
    if following:
        links.append(f'<a href="{page_name(following)}">{following["level"]} #{following["position"]} →</a>')
    nav = f'<div class="nav"><a href="../index.html">← All tasks</a><span>{" · ".join(links)}</span></div>'
    browser, mode = BROWSERS[browser_family(task.get("browser"))], MODES[task.get("mcp_mode") or "agentic"]
    session = task.get("controller_session")
    configuration = "".join(f'<span class="chip">{icon(*choice, detail)}{esc(choice[1])}</span>'
        for choice, detail in ((browser, task.get("browser")), (mode, None), (SCREENSHOTS[bool(task.get("full_page_screenshots"))], None)))
    stats = [(duration(task["execution"].get("duration_seconds")), "Task duration", ""),
        (tokens(session["total_tokens"]) if session else tokens(codex_total(usage)),
            "Codex" + (usage_help(usage.get("input_tokens"), usage.get("cached_input_tokens"), usage.get("output_tokens")) if usage else ""), ""),
        (tokens(alumnium["total_tokens"]), "Alumnium" + usage_help(alumnium.get("input_tokens"), None, alumnium.get("output_tokens")), "")
            if alumnium.get("total_tokens") else ("0 tok", "Alumnium" + help_marker(
                "Direct mode: Codex calls browser actions directly, so Alumnium's model is not used."), "")]
    if judge:
        kept = sum(1 for score in judge["scores"] if score is not None and score >= 3)
        stats += [(duration(judge["seconds"]), "WebJudge duration", ""),
            (f'{kept}/{len(judge["scores"])}', "Screenshots 3+", ""),
            (tokens(judge["usage"].get("input_tokens", 0) + judge["usage"].get("output_tokens", 0)),
                "WebJudge" + usage_help(judge["usage"].get("input_tokens"), None, judge["usage"].get("output_tokens")), "")]
    cards = '<div class="cards stats">' + "".join(f'<div class="card"><div class="value">{value}</div><div class="label">{label}</div>'
        + (f'<div class="sub">{sub}</div>' if sub else "") + "</div>" for value, label, sub in stats) + "</div>"
    body = [nav, f'<header class="task"><div><h1>{esc(task["level"].upper())} #{task["position"]}</h1>'
        f'<div class="subtitle">{esc(task["task_id"])}</div>'
        f'<div class="task-text">{esc(task["task"])}</div>'
        f'<div class="task-url"><a href="{esc(task["website"])}" target="_blank">{esc(task["website"])}</a></div><div class="configuration">{configuration}</div></div>'
        f'<div class="result">{badge(task["status"])}</div></header>',
        *task_notes(task), cards]
    body += ["<h2>Final answer</h2>", f'<div class="answer">{text_block(task["answer"]) if task["answer"] else "<i>No final answer: the session reached the time limit.</i>"}</div>',
        "<h2>WebJudge</h2>"]
    if judge:
        body.append(f'<div class="judge">{badge("success" if judge["status"] == "success" else "failure")}'
            f'<h3>Key points</h3>{text_block(judge["key_points"])}<h3>Verdict</h3>{text_block(judge["thoughts"])}</div>')
    else:
        body.append('<div class="judge">No WebJudge verdict for this attempt.</div>')
    body += ["<h2>Session transcript</h2>", transcript_html(task, directory), MODAL]
    return page(f'{task["level"]} #{task["position"]} · Online-Mind2Web', "".join(body))


# Configuration icons in the task table: (icon, name, hover explanation).
BROWSERS = {"selenium": ("selenium.svg", "Selenium", "Browser: Selenium (Chrome via WebDriver)"),
    "playwright": ("playwright.svg", "Playwright", "Browser: Playwright (Chrome)"),
    "cloakbrowser": ("cloakbrowser-mask.png", "CloakBrowser", "Browser: CloakBrowser, a stealth Chromium build driven by Playwright")}
MODES = {"agentic": ("bot.svg", "Agentic", "Alumnium MCP agentic mode: Codex sends do/get/check goals and Alumnium's model performs them"),
    "direct": ("mouse-pointer-click.svg", "Direct", "Alumnium MCP direct mode: Codex calls click/type/scroll tools on accessibility tree elements itself")}
SCREENSHOTS = {True: ("scroll-text.svg", "Full-page", "Full-page screenshots: each screenshot captures the whole scrollable page"),
    False: ("monitor.svg", "Viewport", "Viewport screenshots: each screenshot captures only the visible browser window")}
ICONS = Path(__file__).parent / "icons"
# The official Playwright logo is colored; its darker shades keep the masks' outlines as a lighter tone.
SHADES = {"#2D4552": "0.45", "#1D8D22": "0.7", "#C04B41": "0.7"}


@cache
def icon_markup(filename):
    """Inline an icon in the text color (see icons/SOURCES.md)."""
    path = ICONS / filename
    if path.suffix == ".png":
        data = base64.b64encode(path.read_bytes()).decode()
        image = f"url('data:image/png;base64,{data}')"
        return f'<span class="mask" style="-webkit-mask-image: {image}; mask-image: {image}"></span>'
    svg = re.sub(r"<!--.*?-->|<title>.*?</title>", "", path.read_text(), flags=re.S).strip()
    # Size comes from CSS, so drop the root element's own size and class; inner shapes keep theirs.
    svg = re.sub(r"<svg[^>]*>", lambda tag: re.sub(r'\s(width|height|class)="[^"]*"', "", tag[0]), svg, count=1)
    svg = re.sub(r'fill="(#[0-9A-Fa-f]{6})"', lambda match: f'fill="currentColor" fill-opacity="{SHADES.get(match[1].upper(), "1")}"', svg)
    return svg if "currentColor" in svg else svg.replace("<svg ", '<svg fill="currentColor" ', 1)


def browser_family(browser):
    return "cloakbrowser" if (browser or "").startswith("cloakbrowser") else browser or "selenium"


def icon(filename, name, explanation, detail=None):
    title = explanation + (f" ({detail})" if detail and detail != browser_family(detail) else "")
    return f'<span class="icon" title="{esc(title)}" role="img" aria-label="{esc(title)}">{icon_markup(filename)}</span>'


def pass_rate(counts):
    """Passed and updated tasks over all tasks (the headline pass rate)."""
    return (counts["success"] + counts["updated"]) / counts["tasks"] if counts["tasks"] else None


def model_name(model):
    """A model id without its provider prefix, e.g. aws/us.openai.gpt-5.6-luna -> gpt-5.6-luna."""
    return model.rsplit("/", 1)[-1].removeprefix("us.openai.")


def configuration_diagram(result):
    """The benchmark's components in one row: Codex drives Alumnium, which drives the browser; WebJudge grades its screenshots."""
    controller = result["controller"]
    judges = sorted({(model_name(e["model"]), e["reasoning"]) for e in result["evaluators"].values()})
    # Alumnium's Azure OpenAI provider requests low reasoning (packages/typescript/azure/src/llm/azureProviders.ts).
    def box(role, name, *details):
        return (f'<div class="node"><div class="role">{esc(role)}</div><div class="name">{esc(name)}</div>'
            + "".join(f'<div class="detail">{esc(detail)}</div>' for detail in details) + "</div>")

    def arrow(label):
        return f'<div class="link"><div class="label">{esc(label)}</div><div class="arrow"><span class="line"></span><span class="head">▶</span></div></div>'

    return ('<div class="diagram">'
        + box("Agent", "Codex", f'{controller["model"]}, {controller["reasoning"]} reasoning')
        + arrow("goals")
        + box("MCP", "Alumnium", f'{model_name(result["alumnium"]["model"])}, low reasoning')
        + arrow("actions")
        + box("Browser", "Chrome", ", ".join(value[1] for value in BROWSERS.values()))
        + arrow("screenshots")
        + box("Judge", "WebJudge", *(f"{model}, {reasoning} reasoning" for model, reasoning in judges))
        + "</div>")


def index_page(result, tasks):
    overall = result["overall"]
    updated = datetime.fromisoformat(result["updated_at"])
    codex = sum(codex_session_total(task) for task in tasks)
    codex_help = codex_usage_help(tasks)
    alumnium = sum(task["alumnium_usage"].get("total_tokens", 0) for task in tasks)
    browser = sum(task["execution"].get("duration_seconds") or 0 for task in tasks)
    cost = sum(task_cost(task) for task in tasks)
    passed, count = overall["success"] + overall["updated"], len(tasks)
    cards = [("headline", percent(pass_rate(overall)), "pass rate", f"{passed}/{overall['tasks']}"),
        ("", duration(browser), "duration", f"{duration(browser / count)} per task"),
        ("", f"${cost:,.0f}", "cost", f"${cost / count:.2f} per task"),
        ("", tokens(codex), "Codex", f'{tokens(codex / count)} per task {codex_help}'),
        ("", tokens(alumnium), "Alumnium", f"{tokens(alumnium / count)} per task")]
    levels = "".join(f'<tr class="{"total" if level == "overall" else ""}"><td>{esc(level.capitalize())}</td><td class="num">{values["tasks"]}</td>'
        f'<td class="num">{values["success"] + values["updated"]}</td><td class="num">{values["failure"]}</td>'
        f'<td class="num">{percent(pass_rate(values))}</td></tr>'
        for level, values in [*result["by_difficulty"].items(), ("overall", overall)])
    rows = []
    for task in tasks:
        browser, mode = BROWSERS[browser_family(task.get("browser"))], MODES[task.get("mcp_mode") or "agentic"]
        site = re.sub(r"^https?://(?:www\.)?", "", task["website"]).rstrip("/")
        rows.append(f'<tr class="task-row" data-level="{task["level"]}" data-status="{shown_status(task["status"])}" '
            f'data-browser="{browser_family(task.get("browser"))}" data-mode="{esc(task.get("mcp_mode") or "agentic")}" '
            f'onclick="location.href=\'tasks/{page_name(task)}\'"><td class="num">{task["position"]}</td><td>{esc(task["level"])}</td>'
            f'<td><a href="tasks/{page_name(task)}">{esc(task["task"])}</a></td>'
            f'<td><a href="{esc(task["website"])}" target="_blank" onclick="event.stopPropagation()">{esc(site)}</a></td>'
            f'<td class="config">{icon(*browser, task.get("browser"))}{icon(*mode)}{icon(*SCREENSHOTS[bool(task.get("full_page_screenshots"))])}</td>'
            f'<td class="num">{duration(task["execution"].get("duration_seconds"))}</td><td>{badge(task["status"])}</td></tr>')
    options = lambda values: "".join(f'<option value="{esc(value)}">{esc(label)}</option>' for value, label in values)
    filters = (f'<div class="filters"><input id="search" placeholder="Search task, website or ID">'
        f'<select id="level"><option value="">All levels</option>{options([(l, l.capitalize()) for l in result["by_difficulty"]])}</select>'
        f'<select id="status"><option value="">All results</option>{options(STATUS_LABELS.items())}</select>'
        f'<select id="browser"><option value="">All drivers</option>{options((key, value[1]) for key, value in BROWSERS.items())}</select>'
        f'<select id="mode"><option value="">All modes</option>{options((key, value[1]) for key, value in MODES.items())}</select></div>')
    script = """<script>
const rows = [...document.querySelectorAll('.task-row')];
function filter() {
  const query = document.getElementById('search').value.toLowerCase();
  const pick = id => document.getElementById(id).value;
  rows.forEach(row => { row.style.display = (!query || row.textContent.toLowerCase().includes(query))
    && (!pick('level') || row.dataset.level === pick('level')) && (!pick('status') || row.dataset.status === pick('status'))
    && (!pick('browser') || row.dataset.browser === pick('browser')) && (!pick('mode') || row.dataset.mode === pick('mode')) ? '' : 'none'; });
}
document.querySelectorAll('.filters input, .filters select').forEach(el => el.addEventListener('input', filter));
</script>"""
    body = ['<header><h1>ALUMNIUM ONLINE-MIND2WEB</h1>',
        f'<div class="subtitle">{updated:%B} {updated.day}, {updated.year}</div></header>',
        "<h2>Stats</h2>",
        '<div class="cards">' + "".join(f'<div class="card {kind}"><div class="value">{value}</div><div class="label">{label}</div><div class="sub">{sub}</div></div>'
            for kind, value, label, sub in cards) + "</div>",
        '<div class="table-wrap"><table><tr><th>Level</th><th class="num">Tasks</th><th class="num">Passed</th>'
        f'<th class="num">Failed</th><th class="num">Pass rate</th></tr>{levels}</table></div>',
        "<h2>Design</h2>", configuration_diagram(result),
        "<h2>Tasks</h2>", filters,
        '<div class="table-wrap"><table><tr><th class="num">#</th><th>Level</th><th>Task</th><th>URL</th><th>Configuration</th><th class="num">Duration</th><th>Result</th></tr>'
        f'{"".join(rows)}</table></div>', script]
    return page("Alumnium Online-Mind2Web", "".join(body))


def generate_html_report(output=None, workers=8):
    output = Path(output or ROOT / "report").resolve()
    (output / "tasks").mkdir(parents=True, exist_ok=True)
    result = collect_results(ROOT)
    tasks = [load_task(task, output) for task in result["tasks"]]
    shots = [shot for task in tasks for shot in task["step_screenshots"]]
    wanted = {shot["thumb"] for shot in shots} | {shot["full"] for shot in shots}
    for stale in [*(output / "thumbs").glob("*/*"), *(output / "shots").glob("*/*")]:
        if stale not in wanted:
            stale.unlink()
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(lambda shot: (thumbnail(shot["source"], shot["thumb"]), full_size(shot["source"], shot["full"])), shots))
    for index, task in enumerate(tasks):
        previous = tasks[index - 1] if index else None
        following = tasks[index + 1] if index + 1 < len(tasks) else None
        (output / "tasks" / page_name(task)).write_text(task_page(task, previous, following, output / "tasks"))
    (output / "index.html").write_text(index_page(result, tasks))
    for favicon in ("favicon.ico", "favicon.svg"):
        shutil.copyfile(ICONS / favicon, output / favicon)
    print(f"Report: {output / 'index.html'} ({len(tasks)} task pages, {len(shots)} screenshots)")
    return 0

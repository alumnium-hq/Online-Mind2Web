"""Package each task's deciding attempt as an Online-Mind2Web leaderboard submission (schema v2, action Grammar A).

Reads only the sealed exports and transcripts under runs/; writes leaderboard/submission/<task_id>/ and a zip of it.
See https://github.com/OSU-NLP-Group/Online-Mind2Web/blob/main/data/schema_v2/README.md
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
LEVELS = ("easy", "medium", "hard")
SCHEMA = ROOT / "vendor/schema_v2.json"
VERBS = {
    "NAVIGATE",
    "CLICK",
    "TYPE",
    "SCROLL",
    "HOVER",
    "WAIT",
    "PRESS_KEY",
    "SELECT",
    "GO_BACK",
    "GO_FORWARD",
    "REFRESH",
}
GRAMMAR_A = re.compile(
    r"^(page|coords\(\d+, \d+\)|\[[^\]]+\]) -> ("
    + "|".join(VERBS)
    + r") -> \S.*?( \| (SUCCESS|FAILED))?$",
    re.S,
)
# What the agent asked Alumnium for; the controller's intent, so it goes in `thought`, never in the factual action.
INTENT = {"do": "goal", "get": "data", "check": "statement", "wait": "for"}
# Characters RFC 3986 allows unencoded in each URL component (brackets only in an IP-literal host).
SAFE = {
    "path": "/:@!$&'()*+,;=-._~%",
    "query": "/?:@!$&'()*+,;=-._~%",
    "fragment": "/?:@!$&'()*+,;=-._~%",
}
TREE_NODE = re.compile(r"<(\w+)((?:\s+[^>]*?)?)\s+id=(\d+)\b([^>]*)>([^<\n]*)")


def read_json(path):
    return json.loads(Path(path).read_text())


def clean_url(url):
    """Percent-encode characters that make a recorded page URL an invalid URI, such as [] in query strings."""
    if not url:
        return url
    parts = urlsplit(url)
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            quote(parts.path, SAFE["path"]),
            quote(parts.query, SAFE["query"]),
            quote(parts.fragment, SAFE["fragment"]),
        )
    )


def one_line(text, limit=300):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Elements:
    """Names of accessibility-tree elements the agent saw, keyed by the element ids direct-mode calls use."""

    def __init__(self):
        self.names = {}

    def learn(self, text):
        nodes = TREE_NODE.findall(text)
        if not nodes:
            return
        self.names = {}
        for role, before, element, after, content in nodes:
            name = re.search(r'\bname="([^"]*)"', before + after)
            label = (name.group(1) if name else content).strip()
            self.names[element] = f"{role} '{one_line(label, 80)}'" if label else role

    def describe(self, element):
        name = self.names.get(str(element))
        return f"{name} (element {element})" if name else f"element {element}"


def target(element):
    return f"[alumnium-id='{element}']"


def javascript_verb(script):
    if "selectedIndex" in script or re.search(r"\.value\s*=", script):
        return "SELECT"
    if re.search(r"click\(|mousedown|dispatchEvent|focus\(", script):
        return "CLICK"
    return "WAIT"


def tool_action(name, arguments, elements, direct):
    """Grammar A target, verb and description for one Alumnium actor tool call."""
    element = arguments.get("id")
    # Agentic-mode ids come from Alumnium's own tree, which the transcript does not hold.
    describe = elements.describe if direct else (lambda value: f"element {value}")
    if name == "ClickTool":
        return target(element), "CLICK", f"click {describe(element)}"
    if name == "TypeTool":
        return (
            target(element),
            "TYPE",
            f"type '{one_line(arguments.get('text', ''), 200)}' into {describe(element)}",
        )
    if name == "PressKeyTool":
        return "page", "PRESS_KEY", f"press {arguments.get('key')}"
    if name == "ScrollTool":
        return target(element), "SCROLL", f"scroll {describe(element)} into view"
    if name == "ScrollInDirectionTool":
        return (
            target(element),
            "SCROLL",
            f"scroll {arguments.get('direction')} within {describe(element)}",
        )
    if name == "HoverTool":
        return target(element), "HOVER", f"hover over {describe(element)}"
    if name == "DragSliderTool":
        return (
            target(element),
            "SELECT",
            f"set slider {describe(element)} to {arguments.get('value')}",
        )
    if name == "NavigateBackTool":
        return "page", "GO_BACK", "navigate back to the previous page"
    if name == "NavigateToUrlTool":
        return "page", "NAVIGATE", "direct navigation to a URL"
    if name == "SwitchToPreviousTabTool":
        return "page", "NAVIGATE", "switch to the previous browser tab"
    if name == "SwitchToNextTabTool":
        return "page", "NAVIGATE", "switch to the next browser tab"
    if name == "WaitTool":
        return "page", "WAIT", f"wait {arguments.get('seconds')} seconds"
    if name == "ExecuteJavascriptTool":
        script = arguments.get("script", "")
        return (
            "page",
            javascript_verb(script),
            f"run JavaScript in the page: {one_line(script)}",
        )
    raise ValueError(f"No Grammar A mapping for {name}")


# Direct-mode MCP tool names, as actor tools.
DIRECT_TOOLS = {
    "click": "ClickTool",
    "type": "TypeTool",
    "press_key": "PressKeyTool",
    "scroll": "ScrollTool",
    "hover": "HoverTool",
    "drag_slider": "DragSliderTool",
    "navigate_back": "NavigateBackTool",
    "navigate_to_url": "NavigateToUrlTool",
    "wait": "WaitTool",
    "execute_javascript": "ExecuteJavascriptTool",
    "switch_to_previous_tab": "SwitchToPreviousTabTool",
    "switch_to_next_tab": "SwitchToNextTabTool",
}


def mcp_action(tool, rest, arguments, elements):
    """Grammar A target, verb and description for an MCP call recorded without primitive actor tools."""
    if rest.startswith("rejected invalid arguments"):
        detail = ", ".join(
            f"{key}={value!r}" for key, value in arguments.items() if key != "id"
        )
        where, verb = (
            "[alumnium-id='{}']".format(arguments["element_id"])
            if "element_id" in arguments
            else "page",
            {
                "click": "CLICK",
                "type": "TYPE",
                "press_key": "PRESS_KEY",
                "scroll": "SCROLL",
                "hover": "HOVER",
                "navigate_to_url": "NAVIGATE",
            }.get(tool, "WAIT"),
        )
        return (
            where,
            verb,
            f"{tool}({detail}) rejected as invalid before execution; no browser action",
        )
    # Agentic wait takes a condition (`for`); the direct actor wait takes `seconds`.
    if tool in DIRECT_TOOLS and (tool != "wait" or "seconds" in arguments):
        converted = {
            ("id" if key == "element_id" else key): value
            for key, value in arguments.items()
            if key != "id"
        }
        where, verb, description = tool_action(
            DIRECT_TOOLS[tool], converted, elements, True
        )
        return (
            where,
            verb,
            description if rest == "completed" else f"{description}; {rest}",
        )
    if tool == "fetch_accessibility_tree":
        return "page", "WAIT", "read the page accessibility tree"
    if tool == "get":
        return (
            "page",
            "WAIT",
            "read data from the page" + ("" if rest == "completed" else f"; {rest}"),
        )
    if tool == "check":
        return (
            "page",
            "WAIT",
            f"check a statement about the page; {rest.replace('returned', 'Alumnium returned')}",
        )
    if tool == "wait":
        return "page", "WAIT", f"wait for a page condition; {rest}"
    if tool == "do":
        if rest.startswith("failed"):
            return (
                "page",
                "WAIT",
                "Alumnium action request failed; internal action details unavailable",
            )
        return "page", "WAIT", "Alumnium action request performed no browser action"
    return "page", "WAIT", f"Alumnium {tool} {rest}"


# Argument names of each actor tool, in the order Alumnium prints them.
TOOL_KEYS = {
    "ClickTool": ["id"],
    "TypeTool": ["id", "text"],
    "PressKeyTool": ["key"],
    "ScrollTool": ["id"],
    "ScrollInDirectionTool": ["id", "direction"],
    "HoverTool": ["id"],
    "DragSliderTool": ["id", "value"],
    "NavigateBackTool": [],
    "NavigateToUrlTool": ["url"],
    "SwitchToPreviousTabTool": [],
    "SwitchToNextTabTool": [],
    "WaitTool": ["seconds"],
    "ExecuteJavascriptTool": ["script"],
}


def unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        try:
            return ast.literal_eval(value)
        except (ValueError, SyntaxError):
            # Agentic tool strings quote values without escaping them, e.g. text='men's shoes'.
            return value[1:-1]
    return value


def split_tools(text):
    """Parse "ClickTool(id='44'); TypeTool(id='3', text='x')" into (name, arguments) pairs.

    Values are not reliably escaped, so arguments are split at the tool's known argument names, in order."""
    calls = []
    for call in re.split(r"(?<=\)); (?=[A-Z]\w*Tool\()", text):
        name, inner = call.split("(", 1)
        assert inner.endswith(")") and name in TOOL_KEYS, (
            f"Unrecognized tool call: {call[:120]}"
        )
        inner, keys, arguments, position = inner[:-1], TOOL_KEYS[name], {}, 0
        for index, key in enumerate(keys):
            start = inner.index(f"{key}=", position) + len(key) + 1
            end = (
                inner.index(f", {keys[index + 1]}=", start)
                if index + 1 < len(keys)
                else len(inner)
            )
            arguments[key] = unquote(inner[start:end])
            position = end
        calls.append((name, arguments))
    return calls


def transcript_items(attempt):
    items, trees = {}, {}
    elements = Elements()
    for line in (attempt / "codex-events.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        item = json.loads(line).get("item", {})
        if item.get("type") != "mcp_tool_call" or not item.get("id"):
            continue
        items[item["id"]] = item
        # The element names the agent could see when it made the next call.
        trees[item["id"]] = dict(elements.names)
        text = "\n".join(
            part.get("text", "")
            for part in (item.get("result") or {}).get("content", [])
            if isinstance(part, dict)
        )
        elements.learn(text)
    return items, trees


def convert(task_directory, output):
    state = read_json(task_directory / "state.json")
    attempt = task_directory / state["selected"]["attempt"]
    export = attempt / "export"
    result = read_json(export / "result.json")
    frames = read_json(export / "evidence-map.json")["frames"]
    items, trees = transcript_items(attempt)
    direct = (
        read_json(attempt / "session-policy.json")["environment"].get(
            "ALUMNIUM_MCP_MODE", "agentic"
        )
        == "direct"
    )
    rows = []  # (source screenshot, step without index)
    for step, frame in zip(result["action_history"], frames):
        assert (
            frame["step"] == step["step"]
            and frame["after_screenshot"] == step["screenshot"]
        )
        action, status = step["action"], step.get("action_status")
        item = items.get(frame.get("codex_item_id")) or {}
        arguments = item.get("arguments") or {}
        elements = Elements()
        elements.names = trees.get(item.get("id"), {})
        intent = arguments.get(INTENT.get(item.get("tool"), ""))
        thought = (
            one_line(intent, 1000)
            if isinstance(intent, str) and intent.strip()
            else None
        )
        source = export / "trajectory" / step["screenshot"]
        url = clean_url(step.get("url"))
        if action == "OBSERVE INITIAL":
            rows.append(
                (
                    source,
                    {
                        "url": url,
                        "action": "page -> NAVIGATE -> initial navigation to the task website",
                        "action_status": None,
                        "thought": None,
                    },
                )
            )
            continue
        if action == "OBSERVE VIEWPORT":
            rows.append(
                (
                    source,
                    {
                        "url": url,
                        "action": "page -> WAIT -> viewport screenshot of the page state shown in the previous full-page screenshot",
                        "action_status": None,
                        "thought": None,
                    },
                )
            )
            continue
        if action.startswith("TASK_COMPLETE"):
            rows.append(
                (
                    source,
                    {
                        "url": url,
                        "action": action,
                        "action_status": None,
                        "thought": None,
                    },
                )
            )
            continue
        body, suffix = action.rsplit(" | ", 1)
        assert suffix == status, (
            f"Status suffix disagrees in {task_directory.name} step {step['step']}"
        )
        if body.startswith("MCP "):
            tool, rest = body[4:].split(" ", 1)
            calls = [mcp_action(tool, rest, arguments, elements)]
        else:
            calls = [
                tool_action(name, values, elements, direct)
                for name, values in split_tools(body)
            ]
        for where, verb, description in calls:
            rows.append(
                (
                    source,
                    {
                        "url": url,
                        "action": f"{where} -> {verb} -> {description} | {status}",
                        "action_status": status,
                        "thought": thought,
                    },
                )
            )
    # Full-page runs record a viewport image of the final state after TASK_COMPLETE; the terminal step must come last.
    while rows and not rows[-1][1]["action"].startswith("TASK_COMPLETE"):
        index = next(
            i
            for i in range(len(rows) - 1, -1, -1)
            if rows[i][1]["action"].startswith("TASK_COMPLETE")
        )
        assert all(
            row[1]["action"].startswith("page -> WAIT -> viewport")
            for row in rows[index + 1 :]
        ), task_directory
        rows[index:] = rows[index + 1 :] + [rows[index]]
    task_id = task_directory.name.split("-", 1)[1]
    destination = output / task_id
    (destination / "trajectory").mkdir(parents=True)
    history = []
    for index, (source, step) in enumerate(rows):
        screenshot = f"{index:04}.png"
        shutil.copyfile(source, destination / "trajectory" / screenshot)
        history.append({"step": index, "screenshot": screenshot, **step})
    submission = {
        "schema_version": "online-mind2web-v2",
        "task": result["task"],
        "task_id": task_id,
        "agent_final_answer": result["agent_final_answer"],
        "reference_length": result["reference_length"],
        "action_history": history,
    }
    (destination / "result.json").write_text(
        json.dumps(submission, indent=2, ensure_ascii=False) + "\n"
    )
    return submission, state["status"]


def validate(directory, submission, upstream_task):
    """The schema plus the README §6 rules and a consistent Grammar A."""
    jsonschema.validate(
        submission, read_json(SCHEMA), format_checker=jsonschema.FormatChecker()
    )
    assert submission["task_id"] == upstream_task["task_id"] and re.fullmatch(
        r"[A-Za-z0-9_\-]+", submission["task_id"]
    )
    assert submission["reference_length"] == upstream_task["reference_length"]
    history = submission["action_history"]
    for index, step in enumerate(history):
        assert step["step"] == index and "thought" in step
        assert (directory / "trajectory" / step["screenshot"]).is_file()
        if index < len(history) - 1:
            match = GRAMMAR_A.match(step["action"])
            assert match, f"Not Grammar A: {step['action'][:120]}"
            assert step["action_status"] == match.group(4), (
                f"Status disagrees: {step['action'][:120]}"
            )
    final = history[-1]["action"]
    assert (
        final.startswith("TASK_COMPLETE -> ANSWER:")
        and history[-1]["action_status"] is None
    )
    if submission["agent_final_answer"] is not None:
        assert (
            final.removeprefix("TASK_COMPLETE -> ANSWER:").strip()
            == submission["agent_final_answer"].strip()
        )
    assert sorted(path.name for path in (directory / "trajectory").iterdir()) == [
        step["screenshot"] for step in history
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "leaderboard/submission")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    count, updated = 0, []
    for level in LEVELS:
        manifest = read_json(ROOT / "runs" / level / "manifest.json")
        upstream = {row["task"]["task_id"]: row["task"] for row in manifest["tasks"]}
        for task_directory in sorted((ROOT / "runs" / level / "tasks").iterdir()):
            submission, status = convert(task_directory, output)
            task = upstream[submission["task_id"]]
            validate(output / submission["task_id"], submission, task)
            if submission["task"] != task["confirmed_task"]:
                updated.append(submission["task_id"])
            count += 1
    archive = output.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(output.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(output))
    print(
        f"Wrote {count} tasks to {output} and {archive}; {len(updated)} ran an updated task text: {', '.join(updated)}"
    )


if __name__ == "__main__":
    sys.exit(main())

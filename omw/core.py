from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
REVISION = "eacad896a84dc5b65e29b0b06e4699ab0544d701"
DATA_SHA = "7dedf381531d423dc0fc48d21dc1d425655dd75f38b10211a880fa09102f257f"
UPSTREAM = "f0d805ee0e9e0b3ea70911e45e5264b72968f3dc"
LEVELS = ("easy", "medium", "hard")
BROWSERS = ("selenium", "playwright", "cloakbrowser-legacy")
MCP_MODES = ("agentic", "direct")
WINDOWS = ("default", "maximized")
CONTROLLER_MODEL = "gpt-5.6-sol"
CONTROLLER_REASONING = "low"
REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
ENVIRONMENT = {
    "ALUMNIUM_DRIVER": "selenium",
    "ALUMNIUM_MCP_MODE": "agentic",
    "ALUMNIUM_MODEL": "aws/us.openai.gpt-5.6-luna",
    "ALUMNIUM_EXCLUDE_ATTRIBUTES": "url",
    "ALUMNIUM_FULL_PAGE_SCREENSHOT": "true",
    "ALUMNIUM_PLANNER": "false",
    "ALUMNIUM_CACHE": "false",
    "ALUMNIUM_MCP_ACTION_RECORDING": "true",
    "ALUMNIUM_MODEL_RETRIES": "2",
    "ALUMNIUM_MODEL_TIMEOUT": "90",
    "ALUMNIUM_NO_RETRY": "true",
    "ALUMNIUM_PRUNE_LOGS": "false",
    "ALUMNIUM_LOG_LEVEL": "debug",
}
# Alumnium's model before (Azure) and after (Bedrock) the provider switch
ALUMNIUM_MODELS = ("azure_openai/gpt-5.6-luna", ENVIRONMENT["ALUMNIUM_MODEL"])
CONFIG = {
    "controller": {"provider": "chatgpt-subscription", "model": CONTROLLER_MODEL, "reasoning": CONTROLLER_REASONING},
    "alumnium": {"model": "aws/us.openai.gpt-5.6-luna", "mode": "agentic"},
    # WebJudge backbone recommended upstream: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/22
    "evaluator": {"provider": "AWS Bedrock Converse", "model": "us.openai.gpt-6-luna", "reasoning": "medium", "score_threshold": 3, "image_concurrency": 4},
    "environment": ENVIRONMENT,
    "limits": {"seconds": 1200, "primitive_actions": 100},
    "window": {"width": 1280, "height": 960},
}


class InfrastructureError(RuntimeError):
    def __init__(self, category: str, message: str):
        self.category = category
        super().__init__(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(Path(path).read_text())


def require_disk_space(path, minimum_bytes=1024 ** 3):
    path = Path(path).resolve()
    while not path.exists():
        path = path.parent
    available = shutil.disk_usage(path).free
    if available < minimum_bytes:
        raise InfrastructureError("disk_space", f"Only {available / 1024 ** 2:.0f} MiB free at {path}; "
            f"at least {minimum_bytes / 1024 ** 2:.0f} MiB is required to preserve browser evidence")


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def read_jsonl(path):
    try:
        # JSONL records are separated by LF. Unicode line separators inside
        # browser text are valid JSON string characters, not record boundaries.
        return [json.loads(line) for line in Path(path).read_text().split("\n") if line.strip()]
    except (ValueError, OSError) as error:
        raise InfrastructureError("invalid_artifact", f"Invalid JSONL: {path}: {error}") from error


def selection(tasks):
    rng = random.Random(42)
    buckets = {}
    for level in LEVELS:
        ids = sorted(t["task_id"] for t in tasks if t["level"] == level)
        rng.shuffle(ids)
        buckets[level] = ids
    pilot = [buckets[level][i] for i in range(5) for level in LEVELS]
    batches = [[] for _ in range(10)]
    index = 0
    for level in LEVELS:
        for task_id in buckets[level][5:]:
            batches[index % 10].append(task_id)
            index += 1
    return {"seed": 42, "shuffled_buckets": buckets, "pilot": pilot, "batches": batches}


def validate_dataset(tasks):
    if len(tasks) != 300 or len({t["task_id"] for t in tasks}) != 300:
        raise InfrastructureError("dataset", "Expected 300 unique tasks")
    counts = {level: sum(t["level"] == level for t in tasks) for level in LEVELS}
    if counts != {"easy": 80, "medium": 141, "hard": 79}:
        raise InfrastructureError("dataset", f"Unexpected published labels: {counts}")
    for task in tasks:
        for field in ("task_id", "confirmed_task", "website", "reference_length", "level"):
            if field not in task:
                raise InfrastructureError("dataset", f"Missing field {field}")


def run_configuration(full_page_screenshots=True, browser="selenium", mcp_mode="agentic", controller_model=CONTROLLER_MODEL,
                      controller_reasoning=CONTROLLER_REASONING, window="default"):
    if not isinstance(full_page_screenshots, bool):
        raise InfrastructureError("configuration_drift", "Screenshot mode must be a boolean")
    if browser not in BROWSERS:
        raise InfrastructureError("configuration_drift", f"Unknown browser launcher: {browser}")
    if mcp_mode not in MCP_MODES:
        raise InfrastructureError("configuration_drift", f"Unknown Alumnium MCP mode: {mcp_mode}")
    if not isinstance(controller_model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.\-]*", controller_model):
        raise InfrastructureError("configuration_drift", f"Invalid controller model: {controller_model!r}")
    if controller_reasoning not in REASONING_EFFORTS:
        raise InfrastructureError("configuration_drift", f"Invalid controller reasoning effort: {controller_reasoning!r}")
    if window not in WINDOWS:
        raise InfrastructureError("configuration_drift", f"Unknown window mode: {window}")
    if window != "default" and browser == "selenium":
        raise InfrastructureError("configuration_drift", "Maximized windows need the playwright or cloakbrowser-legacy launcher")
    environment = {**ENVIRONMENT, "ALUMNIUM_FULL_PAGE_SCREENSHOT": "true" if full_page_screenshots else "false",
        "ALUMNIUM_MCP_MODE": mcp_mode}
    # Direct mode exposes the actor tools to the controller; Alumnium's model is not called.
    configuration = {**CONFIG, "alumnium": {**CONFIG["alumnium"], "mode": mcp_mode}} if mcp_mode != "agentic" else CONFIG
    if controller_model != CONTROLLER_MODEL or controller_reasoning != CONTROLLER_REASONING:
        configuration = {**configuration, "controller": {**CONFIG["controller"], "model": controller_model,
            "reasoning": controller_reasoning}}
    if window != "default":
        # A per-task exception (e.g. sliders whose values need a wider track), recorded in the configuration.
        environment["OMW_WINDOW"] = window
        configuration = {**configuration, "window": {"mode": window}}
    if browser == "playwright":
        environment.update(ALUMNIUM_DRIVER="playwright", OMW_BROWSER=browser,
            ALUMNIUM_MCP_RECORD_VIDEOS="false")
        return {**configuration, "environment": environment, "browser": browser}
    if browser != "selenium":
        environment.update(ALUMNIUM_DRIVER="playwright", OMW_BROWSER=browser, CLOAKBROWSER_AUTO_UPDATE="false",
            CLOAKBROWSER_CACHE_DIR=str(ROOT / "data" / browser), ALUMNIUM_MCP_RECORD_VIDEOS="false")
        return {**configuration, "environment": environment, "browser": browser}
    return {**configuration, "environment": environment}


def policy_mcp_mode(policy):
    return policy.get("environment", {}).get("ALUMNIUM_MCP_MODE", "agentic")


def capabilities(website, headless=True, full_page_screenshots=True, profile=None, mcp_mode="agentic"):
    url = website if "://" in website else "https://" + website
    return {
        "platformName": "chrome",
        "goog:chromeOptions": {"args": ["--window-size=1280,960", "--force-device-scale-factor=1"]},
        "alumnium:options": {
            "baseUrl": url, "headless": headless, "excludeAttributes": ["url"],
            "fullPageScreenshot": full_page_screenshots, "planner": False,
            **({"profile": profile} if profile else {}),
            # Agentic mode completes tasks through native interactions only; direct mode exposes execute_javascript.
            **({"disabledTools": ["ExecuteJavascriptTool"]} if mcp_mode == "agentic" else {}),
        },
    }


def classify(message):
    text = message.lower()
    patterns = {
        "unexpected_tool": r"unexpected_tool",
        "disk_space": r"no.space.left.on.device|\benospc\b|disk.full|not.enough.space",
        "configuration_drift": r"configuration_drift|unknown field|unrecognized.*config|invalid.*configuration",
        "authentication": r"unauthorized|authentication|accessdeniedexception|unrecognizedclientexception|invalid.api.key|incorrect.api.key|(http|status|code)\D{0,4}(401|403)\b",
        "deployment": r"deploymentnotfound|resourcenotfoundexception|model.not.found|model.unavailable|deployment.*not.*exist|unsupported.model",
        "invalid_artifact": r"invalid_artifact|invalid.*png|missing.*screenshot",
        "browser_crash": r"invalid.session.id|session.deleted|chrome.not.reachable|disconnected.*devtools|tab.crashed|unable.to.obtain.driver|sessionnotcreated|session not created|browser.*crash|target.*browser.*closed",
        "usage_limit": r"hit your usage limit|purchase more credits",
        "provider_retries": r"retry.*exhaust|rate.limit|too.many.requests|throttlingexception|serviceunavailableexception|model is at capacity|(http|status|code)\D{0,4}(429|50[0234])\b|\b50[0234] (internal|bad gateway|service unavailable|gateway time)|apicallerror|api connection|stream disconnected",
        "mcp_crash": r"mcp.*(failed|crash)|transport.*closed|connection.*closed|failed.to.spawn|no.such.file.or.directory",
    }
    for category, pattern in patterns.items():
        if re.search(pattern, text):
            return category
    if "task_action_limit" in text:
        return "action_limit"
    if "task_time_limit" in text:
        return "time_limit"
    if re.search(r"captcha|verify.you.are.human|access.denied|blocked.by", text):
        return "blocked"
    if re.search(r"err_name_not_resolved|err_connection|navigation.*timeout|net::|timed.out", text):
        return "navigation_failure"
    return "task_failure"


ORDINARY = {"task_failure", "blocked", "navigation_failure", "action_limit", "time_limit"}


def source_revision():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    # Alumnium TypeScript workspace packages (packages/typescript/<package>/src), including agent prompts.
    sources = sorted(path for path in (REPO / "packages/typescript").glob("*/src") if path.parent.name != "node_modules")
    files = sorted(file for source in sources for file in source.rglob("*.ts") if "node_modules" not in file.parts)
    files += sorted(file for source in sources for file in source.rglob("*.md") if "node_modules" not in file.parts)
    files += sorted((ROOT / "omw").glob("*.py")) + sorted((ROOT / "vendor").glob("*"))
    files += sorted((ROOT / "mcp").glob("*.ts")) + sorted(ROOT.glob("*.ts"))
    files += [ROOT / "package.json", ROOT / "bun.lock", ROOT / "tsconfig.json", ROOT / "uv.lock", REPO / "bun.lock"]
    hashes = {str(p.relative_to(REPO)): digest(p) for p in files if p.is_file()}
    return {"git_head": revision, "files_sha256": hashes,
            "source_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def seal(directory):
    directory = Path(directory)
    files = {str(p.relative_to(directory)): digest(p) for p in sorted(directory.rglob("*")) if p.is_file() and p.name != "integrity.json"}
    atomic_json(directory / "integrity.json", files)


def verify_seal(directory):
    directory = Path(directory)
    for filename, checksum in read_json(directory / "integrity.json").items():
        path = directory / filename
        if not path.is_file() or digest(path) != checksum:
            raise InfrastructureError("invalid_artifact", f"Sealed evidence changed: {path}")

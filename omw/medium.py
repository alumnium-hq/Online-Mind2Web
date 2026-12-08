"""Selenium-first campaign for all 141 published medium tasks."""

import hashlib
import json

from .campaign import load_dataset
from .core import DATA_SHA, REVISION, ROOT, InfrastructureError
from .parallel import refresh_campaign, run_parallel_campaign

RETRY_POLICY = {
    "selenium_retries": 3,
    "playwright_retries": 1,
    "cloakbrowser_retries": 1,
    "judge_retries": 5,
}
BROWSER_SCHEDULE = ["selenium"] * 4 + ["playwright", "cloakbrowser-legacy"]
# Bot-protected sites use only CloakBrowser legacy,
# keeping the same six browser slots; oversized or crash-prone pages use viewport screenshots.
CLOAKBROWSER_ONLY = {
    "123e8c2fc453f55fadd1d0b9aaf94df4",  # 13 kbb.com: Access Denied
    "7c09c2c7c87cf6bb1138701eb54284ea",  # 78 phys.org: Cloudflare verification
    "7fff82864f21ddeccf4104a220892824",  # 80 google.com/shopping: verification
}
VIEWPORT_SCREENSHOTS = {
    "330cd04c773ac498f51afa4665461ec8",  # 32 craigslist.org
    "5d542a7ec1fa142ba73cc87d970caf39",  # 54 dblp.org
    "9d46ccb915eff39ee1ae1e7328f5f20d",  # 95 ups.com
    "a48e2f1ee8d87eaeea56fe5e730427e6",  # 97 chess.com
    "64345c365f544375357c7b67917f08a0_070826",  # 62 us-appliance.com
    "b1ce968a361e1088ce8d2ade6c2c9af0",  # 104 petfinder.com
    "733f1d8bf79d5bc2240c5357f928ffff",  # 71 tourradar.com
}
# Failed tasks retried on Playwright or CloakBrowser
RETRY_SCHEDULES = {
    "157f4a79d55e8fa3fd55ba772ba40fbc_070826": ["playwright"] * 3,  # 14 disney.com
    "59b7b990b4828bc305ab0d7ed6071b55": ["playwright"] * 3,  # 53 landwatch.com
    "64345c365f544375357c7b67917f08a0_070826": ["playwright"]
    * 3,  # 62 us-appliance.com
    "7fff82864f21ddeccf4104a220892824": ["cloakbrowser-legacy"]
    * 3,  # 80 google.com/shopping
    "d730f4ff450da1bd60a836163736ef6a_110325": ["cloakbrowser-legacy"]
    * 3,  # 128 backcountry.com
    "b1ce968a361e1088ce8d2ade6c2c9af0": ["cloakbrowser-legacy"]
    * 3,  # 104 petfinder.com
    "c073ac1bcf40f84c599affc97edbc396": ["cloakbrowser-legacy"]
    * 3,  # 116 apartments.com
    "c0fa2c0e622971955cabf5bcf7b777e8": ["cloakbrowser-legacy"]
    * 3,  # 117 apartments.com
    "c94551d2b18f9ad0ab31b0bd98ca42e3_121125": ["cloakbrowser-legacy"]
    * 3,  # 123 petfinder.com
}
# Tasks that cannot be completed or verified as published run with a minimally updated text.
# Each update's upstream ticket is in omw/results.py UPSTREAM_TICKETS.
UPDATED = {
    "62f1626ce249c31098854f8b38bdd6cf_110325": (  # 60: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/29
        "Micro Center has only ratings-only reviews for the PlayStation 5 Digital Edition, with nothing to sort by helpfulness."
    ),
    "255bf27c43fd3f9254d6b81a5f36d3a9": (  # 21: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/36
        "LandWatch has no Kansas High Plains hunting land at auction with mineral rights."
    ),
}
# Alumnium MCP mode; every other task uses the default agentic mode
MCP_MODES = {
    "a48e2f1ee8d87eaeea56fe5e730427e6": "direct",  # 97 chess.com
    "7e6993f2c5cd72c44809024f0bc85dc1": "direct",  # 79 imgur.com
    "0a0fa834ce41b5297c6474293383759d_110325": "direct",  # 8 carnival.com
    "6174e5ddd40cfbdc33ee1502f40bac39": "direct",  # 58 recreation.gov
    "aa4b5cb7114fcc138ade82b4b9716d24": "direct",  # 101 ign.com
    "da8f3823a827c7d3a492f383808e7912": "direct",  # 131 instructure.com
    "733f1d8bf79d5bc2240c5357f928ffff": "direct",  # 71 tourradar.com
}


def task_settings(position, task):
    schedule = (
        ["cloakbrowser-legacy"] * len(BROWSER_SCHEDULE)
        if task["task_id"] in CLOAKBROWSER_ONLY
        else list(BROWSER_SCHEDULE)
    )
    schedule = list(RETRY_SCHEDULES.get(task["task_id"], schedule))
    return {
        "position": position,
        "task": task,
        "browser": schedule[0],
        "browser_schedule": schedule,
        "browser_mode": "headful",
        "full_page_screenshots": task["task_id"] not in VIEWPORT_SCREENSHOTS,
        "classification": "updated" if task["task_id"] in UPDATED else "possible",
        "classification_reason": UPDATED.get(task["task_id"]),
        **(
            {"mcp_mode": MCP_MODES[task["task_id"]]}
            if task["task_id"] in MCP_MODES
            else {}
        ),
    }


def medium_settings():
    _, dataset = load_dataset()
    tasks = sorted(
        (task for task in dataset if task["level"] == "medium"),
        key=lambda task: task["task_id"],
    )
    if len(tasks) != 141:
        raise InfrastructureError(
            "selection", "Expected all 141 published medium tasks"
        )
    return {
        "level": "medium",
        "dataset_revision": REVISION,
        "dataset_sha256": DATA_SHA,
        "tasks": [
            task_settings(position, task) for position, task in enumerate(tasks, 1)
        ],
    }


def run_medium(output=None, workers=4, resuming=False, dry_run=False):
    settings = medium_settings()
    checksum = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    return run_parallel_campaign(
        settings,
        output or ROOT / "runs/medium",
        workers,
        resuming,
        dry_run,
        kind="medium",
        retry_policy=RETRY_POLICY,
        settings_sha256=checksum,
    )


def refresh_medium(output=None):
    return refresh_campaign(output or ROOT / "runs/medium")

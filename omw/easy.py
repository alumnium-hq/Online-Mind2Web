"""Selenium-first campaign for all 80 published easy tasks."""

import hashlib
import json

from .campaign import load_dataset
from .core import DATA_SHA, REVISION, ROOT, InfrastructureError
from .parallel import refresh_campaign, run_parallel_campaign

RETRY_POLICY = {"selenium_retries": 3, "playwright_retries": 1, "judge_retries": 5}
# Bot-protected sites start on CloakBrowser legacy, then follow the default schedule:
# three Selenium attempts and one Playwright attempt.
CLOAKBROWSER_FIRST = {
    "561693d6eec7bbfba3fefe9e4b26decb",  # 31 marriott.com
    "99daaed9a83c266341d28aa40067d376",  # 51 boardgamegeek.com
    "9bb63ad0e38d5691a618932a8b31c05a",  # 52 google.com/shopping
    "d7c955b47af68e01766fa86d0bee08a7",  # 73 apartments.com
    "db1ffb5e60578597d1c3aa3c389ac7b1",  # 74 google.com/shopping
}
# Pages too large or unstable for full-page capture use viewport screenshots.
VIEWPORT_SCREENSHOTS = {
    "246d654fab7c31d9651007e39e75f74f",  # 9 recreation.gov
    "47186fac8e7c7277af01144644eb4e0b_070826",  # 24 parkers.co.uk
    "4c572a627b53b0f9a734ab37f21819b8",  # 26 craigslist.org
    "662ae0f2d3ac851dbcdd245f908277e3",  # 35 wanderlog.com
    "bb518416a786fdb9b9bbf0c78515595e",  # 61 osu.edu
    "bd1e3770b7181f6fce9c35e18caa9785",  # 63 craigslist.org
    "d7c955b47af68e01766fa86d0bee08a7",  # 73 apartments.com
}
# Tasks that cannot be completed or verified as published run with a minimally updated text.
# Each update's upstream ticket is in omw/results.py UPSTREAM_TICKETS.
UPDATED = {
    "92160852a6bbbc165cee4e14ab0b1d59": (  # 47: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/32
        "ups.com publishes no FedEx or USPS prices, so the services can only be compared on features."
    ),
    "db1ffb5e60578597d1c3aa3c389ac7b1": (  # 74: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/33
        "Google Shopping's LED filter also returns OLED and QLED TVs."
    ),
    "f389398d2eeb29e5571e00439c57eb76": (  # 80: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/35
        "The Weather Network's Climate news page has no sort control and shows no dates on its stories."
    ),
}
# Alumnium MCP mode; every other task uses the default agentic mode
MCP_MODES = {
    "8f80e64e44e1fada018997b2fe869683_110325": "direct",  # 46 9gag.com
    "bb518416a786fdb9b9bbf0c78515595e": "direct",  # 61 osu.edu
    "9829f3087ab1f9c8eba6b6dd2b831d25_112325": "direct",  # 50 espn.com
}


def task_settings(position, task):
    return {
        "position": position,
        "task": task,
        "browser": "cloakbrowser-legacy"
        if task["task_id"] in CLOAKBROWSER_FIRST
        else "selenium",
        "full_page_screenshots": task["task_id"] not in VIEWPORT_SCREENSHOTS,
        "browser_mode": "headful",
        "classification": "updated" if task["task_id"] in UPDATED else "possible",
        "classification_reason": UPDATED.get(task["task_id"]),
        **(
            {"mcp_mode": MCP_MODES[task["task_id"]]}
            if task["task_id"] in MCP_MODES
            else {}
        ),
    }


def easy_settings():
    _, dataset = load_dataset()
    tasks = sorted(
        (task for task in dataset if task["level"] == "easy"),
        key=lambda task: task["task_id"],
    )
    if len(tasks) != 80:
        raise InfrastructureError("selection", "Expected all 80 published easy tasks")
    return {
        "level": "easy",
        "dataset_revision": REVISION,
        "dataset_sha256": DATA_SHA,
        "tasks": [
            task_settings(position, task) for position, task in enumerate(tasks, 1)
        ],
    }


def run_easy(output=None, workers=4, resuming=False, dry_run=False):
    settings = easy_settings()
    checksum = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    return run_parallel_campaign(
        settings,
        output or ROOT / "runs/easy",
        workers,
        resuming,
        dry_run,
        kind="easy",
        retry_policy=RETRY_POLICY,
        settings_sha256=checksum,
    )


def refresh_easy(output=None):
    return refresh_campaign(output or ROOT / "runs/easy")

"""Hard-task campaign: the first published hard tasks, with bot-block fallback to CloakBrowser."""

import hashlib
import json

from .campaign import load_dataset
from .core import DATA_SHA, REVISION, ROOT, InfrastructureError
from .parallel import refresh_campaign, run_parallel_campaign

HARD_TASKS = 79
RETRY_POLICY = {
    "selenium_retries": 1,
    "playwright_retries": 1,
    "cloakbrowser_retries": 1,
    "judge_retries": 5,
}
BLOCK_FALLBACK = "cloakbrowser-legacy"
BROWSER_SCHEDULE = ["selenium"] * 2 + ["playwright"] * 2 + [BLOCK_FALLBACK] * 2
# Bot-blocked tasks retried on CloakBrowser
RETRY_SCHEDULES = {
    "33bd2cdcea4fcc42a09a8a1e4e5841c6_110325": [BLOCK_FALLBACK]
    * 3,  # 14 raisingcanes.com: blocked, no order placed
    "79f0bd7df6e685f30f20025cc6755c0a_110325": [BLOCK_FALLBACK]
    * 3,  # 29 microcenter.com: stuck on homepage
    "b2f4fde2fce122a93c7b578086cb0585": [
        BLOCK_FALLBACK
    ],  # 47 booking.com: press-and-hold CAPTCHA
    "b64f938af842f6a1b4489d0e49a785a7_121125": [BLOCK_FALLBACK]
    * 3,  # 50 target.com: press-and-hold CAPTCHA
    "f707d765bca668830745d20807d7bee6": [BLOCK_FALLBACK]
    * 3,  # 76 petfinder.com: site temporarily unavailable
    "fe33894188d20d7469f37a9fd855e7ff_110325": [BLOCK_FALLBACK]
    * 3,  # 79 sourceforge.net: Cloudflare challenge
}
# Full-page capture fires a resize that closes Radix-style menus and dialogs between actions
VIEWPORT_SCREENSHOTS = {
    "824eb7bb0ef1ce40bfd49c12182d9428_070826",  # 32 us.speedo.com
    "c03ee2be3d73556ab789c0ad1cbd3451",  # 55 akc.org
    "dd44c665cec1e9c929a4c5f074e7844a_110325",  # 68 spothero.com
    "f707d765bca668830745d20807d7bee6",  # 76 petfinder.com
    "1c3b747ae12ccee895745f82e3f2ef8a",  # 11 kaggle.com
    "59912927c1fddee6ded8a49986896bc2_070826",  # 22 samsung.com
    "9d090a15c214eb070d9caa8a034d03c1_070826",  # 41 student.com
    "fe33894188d20d7469f37a9fd855e7ff_110325",  # 79 sourceforge.net
    "afcebfed28bea091d58f49ea6cb8194b",  # 46 cvs.com
    "fcf4952d2a1d80ea505c555c3c3b54e7",  # 78 cars.com
    "b2f4fde2fce122a93c7b578086cb0585",  # 47 booking.com
}
# Alumnium MCP mode; every other task uses the default agentic mode (do/get/check through Alumnium's model)
MCP_MODES = {
    "b3f8bd9198d9d157e0848109563c4b23": "direct",  # 48 ohiomeansjobs.ohio.gov
    "ec78d3a635e417bc2a80d03ca93d7165": "direct",  # 71 gov.uk
    "949dc965a6c23a95663b3bc2ca2c3a8a": "direct",  # 38 flightaware.com
    "b7a9a6b5d451164c09bbd27b670bc2ae": "direct",  # 51 uniqlo.com
    "c801d1c951f59297f526bab84fa86c6e": "direct",  # 60 store.steampowered
    "fe33894188d20d7469f37a9fd855e7ff_110325": "direct",  # 79 sourceforge.net
    "c8c1ff115879b3afd14280beb1559b13": "direct",  # 61 4shared.com
    "3443e9c3151fef19a3c3a45eb2c13640_070826": "direct",  # 15 webmd.com
    "fc53ddd3421411a41c1020a3fdc84ec4_070826": "direct",  # 77 bestbuy.com
    "afcebfed28bea091d58f49ea6cb8194b": "direct",  # 46 cvs.com
    "0b51b4fa0295ae80ccd176ebdad6fff6": "direct",  # 3 carmax.com
    "0e5536aaad9d3462b06cf725e6ed535a": "direct",  # 5 cbp.gov
    "824eb7bb0ef1ce40bfd49c12182d9428_070826": "direct",  # 32 us.speedo
    "a0a18ca6a3529f3e97c771aadd42d3a0_110325": "direct",  # 43 jcpenney.com
    "b2f4fde2fce122a93c7b578086cb0585": "direct",  # 47 booking.com
}

# Codex controller reasoning effort; every other task uses the campaign default (low)
CONTROLLER_REASONING = {}


# Tasks that cannot be completed or verified as published run with a minimally updated text.
# Each update's upstream ticket is in omw/results.py UPSTREAM_TICKETS.
UPDATED = {
    "9af05e392cf3f5a8ff17aa764ba5bda6": (  # 40: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/34
        "Getting a BBB quote means sending the request form with a real email and name, which the benchmark does not provide."
    ),
    "199be0b54a436daee74247971fc684ee_070826": (  # 7: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/31
        "Buying the eGift Card needs real billing and card details, and the benchmark stops before payment."
    ),
    "5dec0e6620849459f29e6465982c597e": (  # 23: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/30
        "Best Buy's screen-size filters cannot be combined into 33 to 49 inches, and Display Type has no QLED option."
    ),
    "d1970c16271496cbbe166ecbecc0a1d8": (  # 64: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/28
        "Macy's Wine Shop has no 2020 dry red wines from the United States."
    ),
    "1bc154377120ec15b18dbabdba49c741_051526": (  # 10: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/26
        "StubHub has no BTS shows near New York in the next six months."
    ),
    "c577a14301a725e09ccd269a3e0b271e_110325": (  # 58: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/27
        "Wine Access has no red or white Oregon wines under $40 that pair with fish or dessert."
    ),
    "fc53ddd3421411a41c1020a3fdc84ec4_070826": (  # 77: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/37
        "Best Buy has no open-box Galaxy S25 Plus in excellent condition."
    ),
    "dcd26e662a616d373ddd339747c6ce5b": (  # 67: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/38
        "Healthline's weight management quiz was removed, and its URL redirects to a topic page with no quiz."
    ),
}


def task_settings(position, task):
    schedule = list(RETRY_SCHEDULES.get(task["task_id"], BROWSER_SCHEDULE))
    return {
        "position": position,
        "task": task,
        "browser": schedule[0],
        "browser_schedule": schedule,
        "block_fallback": BLOCK_FALLBACK,
        "browser_mode": "headful",
        "full_page_screenshots": task["task_id"] not in VIEWPORT_SCREENSHOTS,
        "classification": "updated" if task["task_id"] in UPDATED else "possible",
        "classification_reason": UPDATED.get(task["task_id"]),
        **(
            {"mcp_mode": MCP_MODES[task["task_id"]]}
            if task["task_id"] in MCP_MODES
            else {}
        ),
        **(
            {"controller_reasoning": CONTROLLER_REASONING[task["task_id"]]}
            if task["task_id"] in CONTROLLER_REASONING
            else {}
        ),
    }


def hard_settings():
    _, dataset = load_dataset()
    tasks = sorted(
        (task for task in dataset if task["level"] == "hard"),
        key=lambda task: task["task_id"],
    )
    if len(tasks) != 79:
        raise InfrastructureError("selection", "Expected all 79 published hard tasks")
    return {
        "level": "hard",
        "dataset_revision": REVISION,
        "dataset_sha256": DATA_SHA,
        "tasks": [
            task_settings(position, task)
            for position, task in enumerate(tasks[:HARD_TASKS], 1)
        ],
    }


def run_hard(output=None, workers=4, resuming=False, dry_run=False):
    settings = hard_settings()
    checksum = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    return run_parallel_campaign(
        settings,
        output or ROOT / "runs/hard",
        workers,
        resuming,
        dry_run,
        kind="hard",
        retry_policy=RETRY_POLICY,
        settings_sha256=checksum,
    )


def refresh_hard(output=None):
    return refresh_campaign(output or ROOT / "runs/hard")

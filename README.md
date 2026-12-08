# Online-Mind2Web: Codex + Alumnium

[Codex](https://github.com/openai/codex) controls a real browser through the
[Alumnium](https://alumnium.ai) MCP server on all 300 tasks of
[Online-Mind2Web](https://github.com/OSU-NLP-Group/Online-Mind2Web), a benchmark of
live-website tasks. WebJudge, the benchmark's own evaluator, grades every saved trajectory.

## Results

**288/300 tasks pass (96.0%)**, and 12 fail.

| Difficulty | Tasks | Passed | Failed | Pass rate |
| --- | ---: | ---: | ---: | ---: |
| Easy | 80 | 80 | 0 | 100.0% |
| Medium | 141 | 134 | 7 | 95.0% |
| Hard | 79 | 74 | 5 | 93.7% |
| **All** | **300** | **288** | **12** | **96.0%** |

Each task is counted once, by its final attempt and the WebJudge evaluation that
decided it. Tasks could be retried (see [Retry policy](#retry-policy)), so this is a
best-of-retries rate, not a single-pass rate.

### Updated tasks

13 tasks use updated task text. As published, they cannot be completed on the current
websites (the event, product or filter no longer exists), or WebJudge cannot verify
them (for example, it requires a purchase the benchmark stops before). Each update is
a minimal change, proposed upstream in its own issue, and they are summarized in
[OSU-NLP-Group/Online-Mind2Web#23](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/23).

| Task | Website | Upstream issue |
| --- | --- | --- |
| Easy #47 | ups.com | [#32](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/32) |
| Easy #74 | google.com/shopping | [#33](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/33) |
| Easy #80 | theweathernetwork.com | [#35](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/35) |
| Medium #21 | landwatch.com | [#36](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/36) |
| Medium #60 | microcenter.com | [#29](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/29) |
| Hard #7 | dillards.com | [#31](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/31) |
| Hard #10 | stubhub.com | [#26](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/26) |
| Hard #23 | bestbuy.com | [#30](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/30) |
| Hard #40 | bbb.org | [#34](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/34) |
| Hard #58 | wineaccess.com | [#27](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/27) |
| Hard #64 | macyswineshop.com | [#28](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/28) |
| Hard #67 | healthline.com | [#38](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/38) |
| Hard #77 | bestbuy.com | [#37](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/37) |

### Failed tasks

| Task | Website | Why WebJudge failed it |
| --- | --- | --- |
| Medium #20 | healthline.com | No source recommends a gluten-free *weight-loss* diet during pregnancy |
| Medium #29 | healthline.com | Filtered search returned no recipes; cook time not verified |
| Medium #64 | healthline.com | Found a pescatarian vs. vegetarian/vegan article, not two pescatarian diets |
| Medium #79 | imgur.com | Imgur's canvas-only meme editor: wrong background and an extra caption |
| Medium #80 | google.com/shopping | No size, brand or IPS filter applied |
| Medium #97 | chess.com | The first trending puzzle was not shown to be solved |
| Medium #113 | smartasset.com | Calculator rejected the ZIP code and showed no result |
| Hard #21 | apartments.com | Bedroom filter was 3+, not exactly 3; search area expanded |
| Hard #29 | microcenter.com | Capacity filter "12TB and More" is stricter than requested |
| Hard #46 | cvs.com | Gluten-free only in the search query, not applied as a filter |
| Hard #50 | target.com | Press & Hold human verification after searching |
| Hard #55 | akc.org | Groomer profile shows no detailed service list |

## Configuration

| Component | Configuration |
| --- | --- |
| Agent | Codex CLI with `gpt-5.6-sol`, low reasoning |
| Browser tools | Alumnium MCP with `gpt-5.6-luna`, low reasoning |
| Browser | Local Chrome, 1280 × 960 window, fresh profile; Selenium, Playwright or [CloakBrowser](https://github.com/CloakHQ/cloakbrowser) (free legacy build) |
| Judge | WebJudge with the pinned upstream prompts, `gpt-6-luna`, medium reasoning |
| Limits | 1,200 seconds and 100 primitive browser actions per attempt |

WebJudge runs on `gpt-6-luna`, the backbone recommended for official evaluation
([OSU-NLP-Group/Online-Mind2Web#22](https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/22)),
with the unchanged prompts. A screenshot is shown to the judge when it scores 3 or
higher, up to 50 screenshots.

Codex runs in an empty workspace with its user configuration ignored. Shell, web
search, plugins and every tool other than Alumnium are disabled. Alumnium runs in
agentic mode (Codex sends goals like "click Search", and Alumnium's own model picks
the action) with its planner and caches off. In agentic mode Alumnium's JavaScript
tool is removed, so tasks are completed only through native browser interactions.

Final attempts by setting:

| Setting | Tasks |
| --- | ---: |
| Selenium | 212 |
| Playwright | 28 |
| CloakBrowser | 60 |


| Setting | Tasks |
| --- | ---: |
| Agentic mode | 273 |
| Direct mode | 27 |

Some tasks had per-task settings, such as viewport instead of full-page screenshots,
direct mode, or a maximized window for slider controls. These are recorded in each
campaign's `manifest.json`.

### Retry policy

Each task gets a fixed schedule of browser attempts and stops at the first attempt
WebJudge passes:

| Campaign | Browser attempts |
| --- | --- |
| Easy | 4 Selenium and 1 Playwright (bot-protected sites start on CloakBrowser instead of the first Selenium) |
| Medium | 4 Selenium, 1 Playwright and 1 CloakBrowser (bot-protected sites use 6 CloakBrowser attempts) |
| Hard | 2 Selenium, 2 Playwright and 2 CloakBrowser; after a bot block, only CloakBrowser |

- WebJudge evaluates each completed attempt up to 6 times (the first evaluation and
  5 retries of the same evidence). The first success ends judging; if all 6 fail, the
  next browser attempt starts.
- Attempts that reach the time or action limit are judged on the evidence they saved.
  An attempt without evidence WebJudge can evaluate, such as a bot block or a browser
  crash, moves on to the next browser attempt.
- The task fails when its last scheduled attempt fails.
- Infrastructure errors (model provider outages, browser launch failures) pause the
  campaign and do not use up an attempt.
- A few tasks have their own schedules, and some were re-run outside the schedule,
  for example on updated task text. Both are recorded in each campaign's
  `manifest.json` and each task's `state.json`.

## How it works

1. `omw/` (Python) selects the task, prepares an empty workspace and starts Codex
   with a single MCP server.
2. `mcp/bootstrap.ts` serves Alumnium's MCP tools, taken from this Alumnium checkout,
   with benchmark additions:
   - recording one screenshot and page state per MCP call for WebJudge;
   - guards that refuse to start if the browser, model or settings drift from the
     approved configuration;
   - the CloakBrowser launcher;
   - bounded retries for model-provider transport errors.
3. After the run, the exporter matches the MCP call ledger to the Codex transcript and
   writes the trajectory in WebJudge's input format. Only executed actions and
   screenshots go in; Codex's narration and final claims are excluded.
4. WebJudge (`vendor/`, the unmodified upstream script) grades the trajectory. Its
   prompts, image selection and threshold are kept as published.

Every attempt is sealed with file checksums and records the Git revision and source
hashes it ran with. Campaigns pause on infrastructure errors, rather than counting
them as task failures.

## Repository layout

| Path | Contents |
| --- | --- |
| `omw/` | Harness: campaigns, Codex controller, evidence export, WebJudge adapter, results and HTML report |
| `omw/easy.py`, `omw/medium.py`, `omw/hard.py` | Per-task settings for each campaign |
| `mcp/` | Alumnium MCP entry point, evidence recorder, browser launchers and preflight check |
| `vendor/` | Pinned upstream WebJudge script, schema and license, with checksums in `provenance.json` |
| `diagnostics/` | Campaign audit: verifies saved evidence, seals and verdicts without browser or model calls |
| `runs/` | Campaign evidence, one directory per level (not in this repository; published at [online-mind2web.alumnium.ai](https://online-mind2web.alumnium.ai)) |

Each task directory in `runs/<level>/tasks/` holds `state.json` with its full retry
history, and its final attempt:

```text
attempts/<NN>-<browser>-<id>/
  attempt/
    codex-events.jsonl      raw Codex session
    final-answer.txt        agent's final answer (not shown to the judge)
    execution.json          duration, outcome and token usage
    mcp/mcp-calls.jsonl     MCP call ledger
    mcp/<driver>/           screenshots, frames and Alumnium token usage
    export/                 WebJudge input: result.json and trajectory screenshots
    integrity.json          checksums sealing the attempt
  evaluations/<NN>-<id>/
    requests/               judge requests, responses and token usage
    verdict.json            verdict, key points and per-screenshot scores
```

## Reproducing

The harness lives in the Alumnium repository under `benchmarks/online-mind2web` and
runs against that checkout's Alumnium source. You need macOS or Linux, Chrome,
Python 3.11+, [uv](https://docs.astral.sh/uv/), [Bun](https://bun.sh),
[fnox](https://github.com/jdx/fnox) and the Codex CLI signed in to ChatGPT.

```bash
# From the Alumnium repository root.
bun install --frozen-lockfile
cd benchmarks/online-mind2web
uv sync --locked
bun install --frozen-lockfile
```

Credentials:

- `run.sh` loads secrets through the repository's `fnox.toml`.
- Alumnium and WebJudge call AWS Bedrock with `AWS_ACCESS_KEY`, `AWS_SECRET_KEY` and
  `AWS_REGION_NAME` (default `us-east-1`).
- Codex uses its ChatGPT login and receives no API keys.
- The dataset is gated: accept access to
  [osunlp/Online-Mind2Web](https://huggingface.co/datasets/osunlp/Online-Mind2Web),
  then sign in with `hf auth login` or set `HF_TOKEN`.

The pinned dataset is revision `eacad896a84dc5b65e29b0b06e4699ab0544d701`.

### Run tasks

```bash
./run.sh tasks --level easy --search stubhub   # find a task ID
./run.sh task --task-id <id>                   # run one task, then WebJudge
./run.sh task --task-id <id> --browser cloakbrowser-legacy
./run.sh batch --level easy --start 1 --count 10   # run a range of tasks
./run.sh judge --root runs/batches/<batch>         # evaluate saved evidence
```

The full campaigns, with up to four tasks in parallel (add `--resume` to continue
after a stop):

```bash
./run.sh easy --workers 4
./run.sh medium --workers 4
./run.sh hard --workers 4
```

`./run.sh --help` lists every command and option.

### Rebuild the results

Both commands read only saved evidence under `runs/`, with no browser or model calls:

```bash
./run.sh progress      # RESULTS.md, RESULTS.json and per-level ledgers
./run.sh report-html   # browsable report in report/
```

The report has one page per task: the Codex session with every tool call, a
screenshot timeline with WebJudge's scores, and the verdict. Full-size screenshots
link into `runs/`, so serve it from this directory:

```bash
python3 -m http.server 8765
```

Then open http://127.0.0.1:8765/report/.

## License

WebJudge and its schema in `vendor/` are MIT-licensed by OSU-NLP-Group. The
Online-Mind2Web dataset is CC-BY-4.0 and is not redistributed here.

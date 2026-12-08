"""Write the leaderboard auto-eval results file from each task's deciding WebJudge verdict.

Matches the JSON-lines file upstream src/run.py writes in WebJudge_Online_Mind2Web_eval mode: one line per task, the
evaluated result.json plus image_judge_record, key_points, input_text, system_msg, evaluation_details and
predicted_label. Saved verdicts are reused; no model is called.

WebJudge judged each attempt's own export (Alumnium action strings), so each line carries that export, not the
Grammar A rewrite in leaderboard/submission/.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEVELS = ("easy", "medium", "hard")
OUTCOME_SYSTEM = (
    "You are an expert in evaluating the performance of a web navigation agent."
)


def read_json(path):
    return json.loads(Path(path).read_text())


def outcome_request(evaluation):
    """The final WebJudge call: the outcome judgment over task, key points, action history and key screenshots."""
    requests = [
        read_json(path)
        for path in sorted((evaluation / "requests").glob("*-request.json"))
    ]
    outcome = [
        request
        for request in requests
        if "".join(
            part.get("text", "") for part in request.get("system", [])
        ).startswith(OUTCOME_SYSTEM)
    ]
    assert len(outcome) == 1, (
        f"Expected one outcome request in {evaluation}, found {len(outcome)}"
    )
    request = outcome[0]
    text = "\n".join(
        part["text"]
        for message in request["messages"]
        for part in message["content"]
        if "text" in part
    )
    return text, "".join(part["text"] for part in request["system"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT
        / "leaderboard/WebJudge_Online_Mind2Web_eval_gpt-6-luna_score_threshold_3_auto_eval_results.json",
    )
    args = parser.parse_args()
    lines, passed = [], 0
    for level in LEVELS:
        for task in sorted((ROOT / "runs" / level / "tasks").iterdir()):
            selected = read_json(task / "state.json")["selected"]
            attempt, evaluation = (
                task / selected["attempt"],
                task / selected["evaluation"],
            )
            verdict = read_json(evaluation / "verdict.json")
            assert verdict["status"] == selected["webjudge"] and verdict["status"] in {
                "success",
                "failure",
            }
            evaluator = (
                verdict["evaluator"]
                if isinstance(verdict["evaluator"], dict)
                else ast.literal_eval(verdict["evaluator"])
            )
            assert (
                evaluator["model"].endswith("gpt-6-luna")
                and evaluator["score_threshold"] == 3
            )
            record = (
                verdict["image_scores"]
                if isinstance(verdict["image_scores"], list)
                else ast.literal_eval(verdict["image_scores"])
            )
            input_text, system_msg = outcome_request(evaluation)
            label = 1 if verdict["status"] == "success" else 0
            passed += label
            result = read_json(attempt / "export/result.json")
            lines.append(
                {
                    **result,
                    "task_id": task.name.split("-", 1)[1],
                    "image_judge_record": record,
                    "key_points": verdict["key_points"],
                    "input_text": input_text,
                    "system_msg": system_msg,
                    "evaluation_details": {
                        "response": verdict["response"],
                        "predicted_label": label,
                    },
                    "predicted_label": label,
                }
            )
    args.output.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    )
    print(f"Wrote {len(lines)} tasks ({passed} predicted success) to {args.output}")


if __name__ == "__main__":
    main()

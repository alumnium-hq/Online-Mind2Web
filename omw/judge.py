from __future__ import annotations

import asyncio
import ast
import fcntl
import importlib.util
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import jsonschema
from PIL import Image, ImageChops
from .core import CONFIG, ROOT, UPSTREAM, InfrastructureError, atomic_json, digest, now, read_json, read_jsonl, require_disk_space, verify_seal
from .evidence import validate_judge_images, verify_screenshot


def evaluation_identity():
    # Bump protocol when judgment semantics change (prompts, history, or parsing).
    # Unrelated runner edits must not invalidate paid evaluations.
    return {"protocol": 1, "evaluator": CONFIG["evaluator"], "upstream_revision": UPSTREAM,
        "vendor_sha256": {name: digest(ROOT / "vendor" / name) for name in read_json(ROOT / "vendor/provenance.json")["sha256"]}}


def image_policy_refusal(document):
    """Recognize only the provider's explicit image-policy or prompt content-filter refusal."""
    try:
        body = json.loads(document["body"])
        error = body["error"]
        if document["status"] != 400:
            return False
        if error["code"] == "content_filter":
            return (error.get("innererror") or {}).get("code") == "ContentFiltered"
        return (error["code"] == "content_policy_violation"
                and error.get("param") == "input"
                and "Image processing blocked" in error.get("message", ""))
    except (KeyError, TypeError, ValueError):
        return False


def validate_policy_block(attempt, evaluation):
    """Verify a sealed refusal without altering or resubmitting its evidence."""
    attempt, evaluation = Path(attempt), Path(evaluation)
    verify_seal(attempt)
    verify_seal(evaluation)
    metadata = read_json(evaluation / "input.json")
    if (metadata["attempt_seal_sha256"] != digest(attempt / "integrity.json")
            or metadata["evaluation_identity"] != evaluation_identity()
            or Path(metadata["attempt"]).resolve() != attempt.resolve()):
        raise InfrastructureError("invalid_artifact", "Policy refusal does not match its saved browser evidence")
    if (evaluation / "verdict.json").exists():
        raise InfrastructureError("invalid_artifact", "A policy-blocked evaluation cannot have a verdict")
    error = read_json(evaluation / "error.json")
    if error["category"] not in {"evaluation", "evaluation_blocked"}:
        raise InfrastructureError("invalid_artifact", "Evaluation was not rejected by the image policy")
    for path in evaluation.glob("requests/*-error-*.json"):
        if not image_policy_refusal(read_json(path)):
            continue
        request = read_json(path.with_name(path.name.split("-error-")[0] + "-request.json"))
        if any(part.get("type") == "input_image" for item in request["input"] for part in item["content"]):
            return
    raise InfrastructureError("invalid_artifact", "No explicit image-policy refusal in saved evaluation")


def bedrock_client():
    # Same credential names as Alumnium's AWS provider, loaded through fnox.
    missing = [name for name in ("AWS_ACCESS_KEY", "AWS_SECRET_KEY") if not os.environ.get(name)]
    if missing:
        raise InfrastructureError("authentication", f"Missing {', '.join(missing)}; run through fnox")
    import boto3
    from botocore.config import Config
    return boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION_NAME", "us-east-1"),
        aws_access_key_id=os.environ["AWS_ACCESS_KEY"], aws_secret_access_key=os.environ["AWS_SECRET_KEY"],
        config=Config(read_timeout=180, retries={"total_max_attempts": 3, "mode": "standard"}))


def converse_input(messages):
    """Translate upstream chat messages to Converse; images stay base64 so requests are saved as JSON."""
    system, result = [], []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        parts = []
        for part in content:
            if part["type"] == "text":
                parts.append({"text": part["text"]})
            elif part["type"] == "image_url":
                # Upstream encodes JPEG but labels the final request's images as PNG.
                parts.append({"image": {"format": "jpeg", "source": {"bytes": part["image_url"]["url"].split(",", 1)[1]}}})
            else:
                raise InfrastructureError("evaluation", f"Unexpected content type {part['type']}")
        if message["role"] == "system":
            system += parts
        else:
            result.append({"role": message["role"], "content": parts})
    return system, result


def decoded_messages(messages):
    import base64
    return [{**message, "content": [{"image": {**part["image"], "source": {"bytes": base64.b64decode(part["image"]["source"]["bytes"])}}}
        if "image" in part else part for part in message["content"]]} for message in messages]


def jsonable(value):
    import base64
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items() if key != "ResponseMetadata"}
    if isinstance(value, list):
        return [jsonable(item) for item in value]
    return value


def output_text(response):
    if response.get("stopReason") != "end_turn":
        raise InfrastructureError("evaluation", f"Incomplete Converse result: {response.get('stopReason')}")
    text = "\n".join(part["text"] for part in response["output"]["message"]["content"] if "text" in part)
    if not text.strip():
        raise InfrastructureError("evaluation", "Empty Converse output")
    return text


def converse_usage(usage):
    # Bedrock's inputTokens omits image and cached tokens for OpenAI models; totalTokens counts them.
    return {"input_tokens": usage.get("totalTokens", 0) - usage.get("outputTokens", 0),
        "cached_input_tokens": usage.get("cacheReadInputTokens", 0),
        "output_tokens": usage.get("outputTokens"), "total_tokens": usage.get("totalTokens")}


def parse_score(text):
    # gpt-6-luna may write the score out of 5 or follow it with a dash and a short justification; upstream reads the same digit.
    scores = re.findall(r"^\s*(?:\d+[.)]\s*)?(?:[-*]\s+)?(?:\*\*)?Score(?:\*\*)?\s*:\s*(?:\*\*)?\s*\[?([1-5])\]?(?:\s*/\s*5)?(?:\*\*)?\s*(?:[—–-]\s.*)?$", text, re.MULTILINE)
    if not scores:
        # Or in bold ("**Score: N**", "**Score**: **N**") ending the reasoning paragraph.
        scores = re.findall(r"\*\*Score(?:\*\*)?:\s*(?:\*\*)?([1-5])(?:\s*/\s*5)?\*\*\.?\s*$", text, re.MULTILINE)
    if len(scores) != 1:
        raise InfrastructureError("evaluation", "Malformed image score")
    return int(scores[0])


def parse_status(text):
    statuses = re.findall(r'^Status:\s*["\']?(success|failure)["\']?\s*$', text, re.MULTILINE | re.IGNORECASE)
    if len(statuses) != 1 or not re.search(r"^Thoughts:\s*\S", text, re.MULTILINE):
        raise InfrastructureError("evaluation", "Malformed WebJudge verdict")
    return statuses[0].lower()


def validate_key_points(text):
    # The requested numbered list may start at the first character, with no heading.
    if not re.search(r"^\s*(?:\*\*)?1[.)](?:\*\*)?\s+\S", text, re.MULTILINE):
        raise InfrastructureError("evaluation", "Malformed key points")


@contextmanager
def shared_judge_slot():
    """Cap requests across the four campaign worker processes, not per worker."""
    root = os.environ.get("OMW_JUDGE_SLOTS_DIR")
    if not root:
        yield
        return
    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True)
    streams = [open(directory / f"{index}.lock", "a") for index in range(4)]
    selected = None
    try:
        while selected is None:
            for stream in streams:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    selected = stream
                    break
                except BlockingIOError:
                    continue
            if selected is None:
                time.sleep(0.1)
        yield
    finally:
        if selected is not None:
            fcntl.flock(selected, fcntl.LOCK_UN)
        for stream in streams:
            stream.close()


class BedrockConverse:
    # gpt-6-luna on Bedrock, the WebJudge backbone recommended upstream: https://github.com/OSU-NLP-Group/Online-Mind2Web/issues/22
    def __init__(self, directory, model=None, reasoning=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.client = bedrock_client()
        self.model = model or CONFIG["evaluator"]["model"]
        self.reasoning = reasoning or CONFIG["evaluator"]["reasoning"]
        self.semaphore = threading.BoundedSemaphore(4)
        self.lock = threading.Lock()
        self.counter = 0
        self.usage = []

    def generate(self, messages, retry=None):
        with self.semaphore, shared_judge_slot():
            require_disk_space(self.directory, minimum_bytes=256 * 1024 ** 2)
            with self.lock:
                self.counter += 1
                index = self.counter
            system, conversation = converse_input(messages)
            payload = {"modelId": self.model, "messages": conversation, "inferenceConfig": {"maxTokens": 32000},
                       "additionalModelRequestFields": {"reasoning": {"effort": self.reasoning}}}
            if system:
                payload["system"] = system
            # A media-budget retry repeats the first request minus some images; record only the difference.
            atomic_json(self.directory / f"{index:04}-request.json", retry or payload)
            started = time.monotonic()
            images = sum("image" in part for message in conversation for part in message["content"])
            response = self._request(payload, index, multi_image=images > 1)
            atomic_json(self.directory / f"{index:04}-response.json", response)
            text = output_text(response)
            with self.lock:
                self.usage.append({"request": index, "usage": converse_usage(response.get("usage") or {}), "model": self.model, "seconds": time.monotonic() - started})
                atomic_json(self.directory / "usage.json", self.usage)
            system = messages[0]["content"]
            if "Assign a score" in system:
                parse_score(text)
            elif "Key Points" in system:
                validate_key_points(text)
            return [text]

    def _request(self, payload, index, multi_image=False):
        from botocore.exceptions import BotoCoreError, ClientError
        # botocore retries throttling, 5xx and transport errors itself.
        try:
            return jsonable(self.client.converse(**{**payload, "messages": decoded_messages(payload["messages"])}))
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            atomic_json(self.directory / f"{index:04}-error-0.json", {"status": status, "code": code, "body": str(error)})
            if code in ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException"):
                raise InfrastructureError("authentication", f"Bedrock {code}") from error
            if code == "ResourceNotFoundException":
                raise InfrastructureError("deployment", f"Bedrock model unavailable: {self.model}") from error
            if code in ("ThrottlingException", "ServiceUnavailableException", "InternalServerException", "ModelNotReadyException"):
                raise InfrastructureError("provider_retries", f"Bedrock retries exhausted: {code}") from error
            # Bedrock may reject an oversized multi-image request (WebJudge's final request) with a generic message
            # instead of "encoded media budget"; single-image scoring requests keep the generic rejection as an evaluation error.
            if code == "ValidationException" and ("encoded media budget" in str(error) or "Input is too long" in str(error)
                    or (multi_image and "The provided request is not valid" in str(error))):
                raise InfrastructureError("media_budget", "Bedrock media budget exceeded; see saved diagnostic") from error
            raise InfrastructureError("evaluation", f"Bedrock {code}; see saved diagnostic") from error
        except BotoCoreError as error:
            raise InfrastructureError("provider_retries", str(error)) from error


def export_attempt(task, attempt):
    import shutil
    attempt = Path(attempt)
    frames = list((attempt / "mcp").glob("*/frames.jsonl"))
    if frames:
        from .transcript import export_transcript_attempt
        if len(frames) != 1:
            raise InfrastructureError("invalid_artifact", "Expected one MCP-call frame stream")
        return export_transcript_attempt(task, attempt, frames[0])
    evidence = list((attempt / "mcp").glob("*/actions/actions.jsonl"))
    if len(evidence) != 1:
        raise InfrastructureError("invalid_artifact", f"Expected one recorder stream, got {len(evidence)}")
    records = read_jsonl(evidence[0])
    if not records or records[0]["kind"] != "initial" or records[-1]["kind"] != "final":
        raise InfrastructureError("invalid_artifact", "Initial/final evidence missing")
    answer_path = attempt / "final-answer.txt"
    answer = answer_path.read_text() if answer_path.exists() else None
    trajectory = attempt / "export/trajectory"
    trajectory.mkdir(parents=True, exist_ok=True)
    steps = []
    for index, record in enumerate(records):
        if record["step"] != index or not record["screenshot"] or record["evidenceError"]:
            raise InfrastructureError("invalid_artifact", f"Incomplete evidence step {index}")
        source = evidence[0].parent / record["screenshot"]
        verify_screenshot(source)
        shutil.copyfile(source, trajectory / record["screenshot"])
        if record["call"]:
            call = record["call"]
            action = f"{call['name']}({json.dumps(call['args'], sort_keys=True, ensure_ascii=False)}) | {record['status']}"
        elif record["kind"] == "final" and answer is not None:
            action = "TASK_COMPLETE -> ANSWER: " + answer
        else:
            action = "OBSERVE " + record["kind"].upper()
        steps.append({"step": index, "screenshot": record["screenshot"], "action": action,
                      "thought": None, "url": record["url"], "action_status": record["status"]})
    result = {"schema_version": "online-mind2web-v2", "task": task["confirmed_task"], "task_id": task["task_id"],
              "reference_length": task["reference_length"], "agent_final_answer": answer, "action_history": steps}
    jsonschema.validate(result, read_json(ROOT / "vendor/schema_v2.json"), format_checker=jsonschema.FormatChecker())
    atomic_json(attempt / "export/result.json", result)
    return result


def factual_history(result):
    return [f"{step['action']} [URL: {step['url']}]" for step in result["action_history"]
            if not step["action"].startswith(("TASK_COMPLETE", "OBSERVE"))]


MAX_IMAGES = 50  # upstream MAX_IMAGE
DUPLICATE_WIDTH = 640  # screenshots are compared at this width
DUPLICATE_TOLERANCE = 32  # grayscale difference (0-255) a pixel may show and still count as unchanged


def judge_steps(records, images, dedupe=False):
    """Return the steps whose images the final request carries, and the duplicate steps removed to make room.

    Upstream keeps the first 50 images scoring at least the threshold, so long trajectories lose their ending.
    With dedupe, when more than 50 qualify, a screenshot showing no change from the last kept screenshot of the
    same size (e.g. repeated attempts at one action) replaces it, so each unchanged run keeps only its latest
    screenshot before the cap applies.
    """
    threshold = CONFIG["evaluator"]["score_threshold"]
    steps = [step for step, record in enumerate(records) if record["Score"] >= threshold]
    removed = []
    if dedupe and len(steps) > MAX_IMAGES:
        kept, last = [], {}
        for step in steps:
            with Image.open(images[step]) as image:
                size = image.size
                width = min(DUPLICATE_WIDTH, image.width)
                thumbnail = image.convert("L").resize((width, max(1, round(width * image.height / image.width))))
            previous = last.get(size)
            if previous is not None and ImageChops.difference(thumbnail, previous[1]).point(
                    lambda value: 255 if value > DUPLICATE_TOLERANCE else 0).getbbox() is None:
                kept.remove(previous[0])
                removed.append(previous[0])
            kept.append(step)
            last[size] = (step, thumbnail)
        steps = kept
    return steps[:MAX_IMAGES], sorted(removed)


def upstream_selection(dedupe=False, selection=None):
    """Replace upstream's first-50 truncation of the qualifying images and their thoughts with judge_steps."""
    def select(images, thoughts, record, paths):
        threshold = CONFIG["evaluator"]["score_threshold"]
        qualifying = {step: index for index, step in enumerate(s for s, r in enumerate(record) if r["Score"] >= threshold)}
        steps, removed = judge_steps(record, paths, dedupe)
        if selection is not None:
            selection.update(steps=steps, removed=removed)
        chosen = [images[qualifying[step]] for step in steps]
        # Upstream skips empty thoughts, so they align with images only when none were skipped.
        kept_thoughts = [thoughts[qualifying[step]] for step in steps] if len(thoughts) == len(images) else thoughts[:len(steps)]
        return chosen, kept_thoughts
    return select


def upstream_module():
    # Keep the pinned prompts and selection algorithm verbatim. Replace only
    # the upstream parser, which mistakes "Scores" in reasoning for the field.
    sys.path.insert(0, str(ROOT / "vendor"))
    spec = importlib.util.spec_from_file_location("pinned_webjudge", ROOT / "vendor/webjudge_online_mind2web.py")
    module = importlib.util.module_from_spec(spec)
    source = ast.parse(Path(spec.origin).read_text(), filename=spec.origin)
    replaced = 0
    for node in ast.walk(source):
        if isinstance(node, ast.Try) and isinstance(node.body[0], ast.Assign):
            targets = node.body[0].targets
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == "score_text":
                node.body = ast.parse('''score = _parse_score(response)
thought = response.split("**Reasoning**:")[-1].strip().lstrip("\\n").split("\\n\\n")[0].replace("\\n", " ")
record.append({"Response": response, "Score": score})''').body
                # Malformed responses must stop evaluation, never become score 0.
                node.handlers = [ast.ExceptHandler(type=None, name=None, body=[ast.Raise()])]
                replaced += 1
    if replaced != 1:
        raise InfrastructureError("configuration_drift", "Pinned WebJudge score parser could not be located uniquely")
    # Route upstream's `whole_content_img = whole_content_img[:MAX_IMAGE]` and the matching thoughts cap through
    # _select_images; by default it keeps the same first 50.
    capped = 0
    for node in ast.walk(source):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for index, statement in enumerate(body):
            if (isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name)
                    and statement.targets[0].id == "whole_content_img" and isinstance(statement.value, ast.Subscript)):
                following = body[index + 1]
                if not (isinstance(following, ast.Assign) and isinstance(following.targets[0], ast.Name)
                        and following.targets[0].id == "whole_thoughts" and isinstance(following.value, ast.Subscript)):
                    break
                body[index:index + 2] = ast.parse(
                    "whole_content_img, whole_thoughts = _select_images(whole_content_img, whole_thoughts, record, images_path)").body
                capped += 1
                break
    if capped != 1:
        raise InfrastructureError("configuration_drift", "Pinned WebJudge image cap could not be located uniquely")
    module._select_images = upstream_selection()
    module._parse_score = parse_score
    exec(compile(ast.fix_missing_locations(source), spec.origin, "exec"), module.__dict__)
    return module


def validate_export(attempt):
    attempt = Path(attempt)
    try:
        result = read_json(attempt / "export/result.json")
        jsonschema.validate(result, read_json(ROOT / "vendor/schema_v2.json"), format_checker=jsonschema.FormatChecker())
        for index, step in enumerate(result["action_history"]):
            if step["step"] != index or step["thought"] is not None:
                raise InfrastructureError("invalid_artifact", f"Invalid exported step {index}")
            verify_screenshot(attempt / "export/trajectory" / step["screenshot"])
        return result
    except (OSError, ValueError, jsonschema.ValidationError) as error:
        raise InfrastructureError("invalid_artifact", f"Invalid export at {attempt}: {error}") from error


def final_response(model, messages, records, steps=None):
    """Send the final request, dropping the lowest-scoring images while Bedrock rejects its media budget or length.

    Upstream sends the first 50 images scoring at least 3, in trajectory order; ties drop the earliest image.
    """
    if steps is None:
        steps = [step for step, record in enumerate(records) if record["Score"] >= 3][:MAX_IMAGES]
    steps = list(steps)
    dropped = []
    retry = None
    while True:
        try:
            return model.generate(messages, retry)[0], dropped
        except InfrastructureError as error:
            # Bedrock sometimes closes the connection or answers HTTP 500 instead of rejecting an oversized request.
            oversized = error.category == "media_budget" or (error.category == "provider_retries"
                and any(sign in str(error) for sign in ("Connection was closed", "InternalServerException")))
            if not oversized or not steps:
                raise
        content = messages[-1]["content"]
        images = [index for index, part in enumerate(content) if part["type"] == "image_url"]
        position = min(range(len(steps)), key=lambda index: records[steps[index]]["Score"])
        dropped.append({"step": steps[position], "score": records[steps[position]]["Score"]})
        del steps[position]
        retry = {"retry_of_first_final_request": True, "dropped_images": list(dropped)}
        messages = [*messages[:-1], {**messages[-1], "content": [part for index, part in enumerate(content) if index != images[position]]}]


def evaluate(attempt, directory, dedupe=False):
    attempt, directory = Path(attempt), Path(directory)
    result = validate_export(attempt)
    images = [str(attempt / "export/trajectory" / step["screenshot"]) for step in result["action_history"]]
    validate_judge_images(images)
    model = BedrockConverse(directory / "requests")
    upstream = upstream_module()
    selection = {}
    upstream._select_images = upstream_selection(dedupe, selection)
    messages, text, system, records, key_points = asyncio.run(upstream.WebJudge_Online_Mind2Web_eval(
        result["task"], factual_history(result), images, model, 3))
    for record in records:
        if record["Score"] != parse_score(record["Response"]):
            raise InfrastructureError("evaluation", "Upstream score parsing disagrees with strict validation")
    response, dropped = final_response(model, messages, records, selection.get("steps"))
    verdict = {"status": parse_status(response), "response": response, "key_points": key_points,
               "image_scores": records, "evaluator": CONFIG["evaluator"], "completed_at": now()}
    if dropped:
        verdict["dropped_images"] = dropped
    if dedupe:
        verdict["image_selection"] = {"dedupe": True, "width": DUPLICATE_WIDTH, "tolerance": DUPLICATE_TOLERANCE,
            "duplicates_removed": selection.get("removed", []), "sent_steps": selection.get("steps", [])}
    atomic_json(directory / "verdict.json", verdict)
    return verdict

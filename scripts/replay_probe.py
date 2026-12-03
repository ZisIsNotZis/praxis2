"""Live, read-only paired probe of DeepSeek Flash history replay.

Run from the repository: python -m scripts.replay_probe
"""

import argparse
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from praxis2.model import Model, ModelError

STEP_VALUES = (31, 7, 19, 2, 17, 41, 3, 11, 23, 29, 5, 37)
FUNCTIONS = [{
    "type": "function",
    "function": {
        "name": "stage",
        "description": "Read the next numbered bundle.",
        "parameters": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
            "additionalProperties": False,
        },
    },
}]
START = (
    "Read stage bundles 1 through 12 using the stage tool, one call per turn in sequence. "
    "Take VALUE only from each bundle, sum them, and print exactly TALLY=<sum> after stage 12. "
    "Before each tool call, leave yourself a short public note with the previous confirmed subtotal "
    "and any ambiguity you resolved. The next turn may lose private reasoning. "
    "Distractor rows are labels, never values. No guessing missing stages."
)


def messages_at(history, keep, strip):
    responses = {}
    for model in (keep, strip):
        reply, usage = model.complete(history, FUNCTIONS)
        responses[model.mode] = (reply, usage)
    return responses


def outcome(message):
    calls = message.get("tool_calls") or []
    if calls:
        try:
            return [json.loads(item["function"]["arguments"]) for item in calls]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Invalid tool-call arguments in probe reply.") from exc
    return (message.get("content") or "").strip()


def append_stage(history, answer, read_count):
    number = read_count + 1
    if outcome(answer) != [{"number": number}]:
        raise ValueError(f"Expected only stage {number}. Got {outcome(answer)}")
    history.extend([answer, {
        "role": "tool", "tool_call_id": answer["tool_calls"][0]["id"],
        "content": f"BUNDLE {number}\nIgnored rows: shelf-{number * 3}, label-{number * 7}. "
                   f"Only validated amount: VALUE={STEP_VALUES[read_count]}",
    }])


def paired(keep, strip):
    history = [{"role": "user", "content": START}]
    records = {}
    records = {}
    for read_count in range(len(STEP_VALUES) + 1):
        if read_count in {4, 8, 12}:
            pair = messages_at(history, keep, strip)
            records = {mode: {"result": outcome(answer), **usage} for mode, (answer, usage) in pair.items()}
            print(json.dumps({"stages_read": read_count, "comparison": records}, ensure_ascii=False), flush=True)
            answer = pair["keep"][0]
        else:
            answer, _ = keep.complete(history, FUNCTIONS)
        if read_count == len(STEP_VALUES):
            expected = f"TALLY={sum(STEP_VALUES)}"
            if any(result["result"] != expected for result in records.values()):
                raise SystemExit(f"Expected both final replies to be {expected}")
            return
        append_stage(history, answer, read_count)


def independent(model):
    history = [{"role": "user", "content": START}]
    turns, notes = [], 0
    retries = 0
    result = {"reasoning_replay": model.mode}
    for index in range(len(STEP_VALUES) + 1):
        answer, usage = None, {}
        for attempt in range(3):
            try:
                answer, usage = model.complete(history, FUNCTIONS)
                break
            except ModelError as exc:
                if not exc.retryable or attempt == 2:
                    result.update(error=str(exc), correct_tally=False)
                    break
                retries += 1
                time.sleep(1 + attempt)
        if "error" in result or answer is None:
            break
        turns.append(usage)
        if index == len(STEP_VALUES):
            reply = outcome(answer)
            tallies = re.findall(r"TALLY=(\d+)", reply) if isinstance(reply, str) else []
            result.update(final=reply, exact_format=reply == f"TALLY={sum(STEP_VALUES)}",
                          correct_tally=tallies == [str(sum(STEP_VALUES))])
            break
        try:
            append_stage(history, answer, index)
        except ValueError as exc:
            result.update(error=str(exc), correct_tally=False)
            break
        notes += bool(answer["content"].strip())
    result.update(
        steps_completed=(len(history) - 1) // 2,
        transport_retries=retries,
        tool_turns_with_public_text=notes,
        prompt_curve=[turn.get("prompt_tokens") for turn in turns],
        **{field: sum(turn.get(field) or 0 for turn in turns) for field in
           ("prompt_tokens", "cache_hit_tokens", "completion_tokens", "reasoning_tokens", "duration_ms")},
    )
    billing = Counter()
    for turn in turns:
        billing.update(turn.get("billing_nano") or {})
    result["priced_requests"] = sum("billing_nano" in turn for turn in turns)
    if billing:
        result["billing_nano"] = dict(billing)
        result["cost_yuan"] = sum(billing.values()) / 1_000_000_000
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--independent", action="store_true", help="Run both modes from start to finish")
    args = parser.parse_args()
    keep, strip = Model(), Model()
    keep.mode, strip.mode = "keep", "strip"
    if not args.independent:
        paired(keep, strip)
        return
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(independent, (keep, strip)))
    print(json.dumps(results, indent=2, ensure_ascii=False))
    if not all(result["correct_tally"] for result in results):
        raise SystemExit("At least one run did not reach the correct tally.")


if __name__ == "__main__":
    main()

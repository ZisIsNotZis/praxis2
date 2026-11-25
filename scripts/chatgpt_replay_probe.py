"""Compare independent native and strip runs with a read-only tool fixture."""

import argparse
import json

from praxis2.chatgpt_auth import ChatGPTAuth
from praxis2.model import ModelError, RESPONSES_REPLAY
from praxis2.responses import ResponsesModel
from scripts.replay_probe import FUNCTIONS, STEP_VALUES


def summarize(receipts):
    attempts = []
    for receipt in receipts:
        usage = receipt["usage"] or {}
        if usage.get("native_replay_retried") or usage.get("native_replay_fallback"):
            attempts.append(usage.get("native_replay_rejected_usage") or {})
        attempts.append(usage)
    measured = {}
    for key in ("prompt_tokens", "cache_hit_tokens", "cache_miss_tokens",
                "completion_tokens", "reasoning_tokens"):
        values = [attempt[key] for attempt in attempts if type(attempt.get(key)) is int]
        measured[key] = {"reported": sum(values) if values else None,
                         "missing_attempts": len(attempts) - len(values)}
    return {"recorded_attempts": len(attempts), "tokens": measured}


def trial(model, mode, values):
    model.replay = mode
    history = [{"role": "user", "content": (
        f"Read stages 1 through {len(values)} using stage exactly once per stage in order. "
        "Sum only each stage's VALUE, ignoring canceled rows and other numbers. "
        "After the last stage, reply exactly TALLY=<sum> without calling any more tools."
    )}]
    receipts = []
    result = {"mode": mode, "receipts": receipts, "passed": False, "confirmed_steps": 0}
    for step in range(len(values) + 1):
        try:
            reply, usage = model.complete(history, FUNCTIONS)
        except ModelError as error:
            receipts.append({"usage": error.usage, "error_type": type(error).__name__})
            result["failure"] = {"step": step + 1, "reason": "model_error"}
            break
        native = usage.pop(RESPONSES_REPLAY, None)
        receipts.append({"usage": usage})
        if native:
            reply[RESPONSES_REPLAY] = native
        calls = reply.get("tool_calls") or []
        if step == len(values):
            result["passed"] = not calls and reply["content"].strip() == f"TALLY={sum(values)}"
            if not result["passed"]:
                result["failure"] = {"step": step + 1,
                                     "reason": "extra_tool_call" if calls else "wrong_tally"}
            break
        if len(calls) != 1 or calls[0]["function"]["name"] != "stage":
            result["failure"] = {"step": step + 1, "reason": "unexpected_tool_calls"}
            break
        call = calls[0]
        try:
            args = json.loads(call["function"]["arguments"])
        except (ValueError, TypeError):
            result["failure"] = {"step": step + 1, "reason": "invalid_tool_arguments"}
            break
        if args != {"number": step + 1} or type(args["number"]) is not int:
            result["failure"] = {"step": step + 1, "reason": "unexpected_stage"}
            break
        history.extend((reply, {"role": "tool", "tool_call_id": call["id"], "content": (
            f"Stage {step + 1}. Canceled: {values[step] * 3}. VALUE={values[step]}. "
            f"Inventory reference {step + 117}."
        )}))
        result["confirmed_steps"] += 1
    result["total"] = summarize(receipts)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, choices=range(2, len(STEP_VALUES) + 1), default=4)
    parser.add_argument("--first", choices=("native", "strip"), default="native")
    args = parser.parse_args()
    model = ResponsesModel(ChatGPTAuth())
    modes = ("native", "strip") if args.first == "native" else ("strip", "native")
    results = []
    for mode in modes:
        result = trial(model, mode, STEP_VALUES[:args.steps])
        results.append(result)
        print(json.dumps(result), flush=True)
    if not all(result["passed"] for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

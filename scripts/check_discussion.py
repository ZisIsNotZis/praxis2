"""Use a fresh Praxis2 trajectory to exercise a Socratic Mirror discussion."""

import argparse
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from praxis2.runtime import Harness

REHEARSAL = [
    "聊个后训练里的小事吧。我们只有一万条单条回复的赞踩，没有同题的直接比较。用 Socratic Mirror 的讨论模式开个头。",
    "我会把反馈信不信和这人是不是目标用户分开。先看他平时怎么点，再让一个判别器给这条反馈的可信度。高置信的自动过，低的给人看。我们服务谁由产品自己定。",
    "我说的置信度是对这条用户反馈本身的可信度，不是模型对自己回答的把握，也不让裁判选产品的目标用户。答得准不准得用能核验的数据看。你就按这个理解，说说这批赞踩先拿来干什么，怎么知道方向对。",
    "先到这里。留两三句咱们这次实际得到的结论就好。",
]


def rehearsal(project, inputs):
    with tempfile.TemporaryDirectory(prefix="praxis2-discussion-") as temp:
        stage = Path(temp)
        for relative in ("SKILL.md", "references/intake.md", "data/sources.md", "data/episodes_posttraining.json"):
            source = project / relative
            if source.is_file():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        os.environ["PRAXIS2_WAKE_HIGH_DELAY_S"] = "0"
        runtime = Harness(stage)
        root = runtime.agents["/"]
        observations = []
        try:
            for i, question in enumerate(inputs):
                boot = ("这是隔离模拟。开场先用 skill(name=socratic-mirror) 读取入口，"
                        "可读该入口指向的本主题事实。随后按入口和当轮输入做讨论。\n") if i == 0 else ""
                with runtime.changed:
                    offset = len(root.rows)
                    runtime.user_input("/", boot + question)
                deadline = time.monotonic() + 100
                while True:
                    with runtime.changed:
                        tail = root.rows[offset:]
                        finals = [r["content"] for r in tail if r["role"] == "assistant"
                                  and not r.get("tool_calls") and r.get("content") and not r.get("compact_version")]
                        if root.paused:
                            raise RuntimeError("Rehearsal paused: " + str(tail[-3:]))
                        if finals and not root.active and root.due is None:
                            break
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Rehearsal step {i + 1} did not respond in time.")
                    time.sleep(.15)
                tools = [c["function"]["name"] for row in tail for c in row.get("tool_calls", [])]
                item = {"input": question, "answer": finals[-1], "tools": tools,
                        "requests": sum(bool(row.get("usage")) for row in tail),
                        "compactions": sum(row["role"] == "compact" for row in tail)}
                observations.append(item)
                print(json.dumps(item, ensure_ascii=False), flush=True)
        finally:
            runtime.close()
    return observations


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--inputs", type=Path, help="JSON array of synthetic user messages")
    args = parser.parse_args()
    if args.inputs:
        try:
            inputs = json.loads(args.inputs.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            parser.error(f"Could not read inputs: {exc}")
    else:
        inputs = REHEARSAL
    results = rehearsal(args.project, inputs)
    allowed = {"skill", "read", "grep"}
    if any(set(result["tools"]) - allowed or result["compactions"] for result in results):
        raise SystemExit("Unexpected state-changing tool, process, or compaction in the rehearsal.")
    if any(result["requests"] != 1 or result["tools"] for result in results[1:]):
        raise SystemExit("A discussion turn took extra requests or used tools after setup.")


if __name__ == "__main__":
    main()

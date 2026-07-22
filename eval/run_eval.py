"""Eval harness: run the question set through the agent core, score manually.

    uv run python eval/run_eval.py               # full set, interactive scoring
    uv run python eval/run_eval.py --limit 3     # first N questions
    uv run python eval/run_eval.py --category live
    uv run python eval/run_eval.py --no-score    # just run + record, score later

Results land in eval/results/<timestamp>.jsonl plus a printed summary
(accuracy, citation presence, latency, cost) for the README baseline.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.common.settings import get_settings

QUESTIONS_PATH = Path(__file__).parent / "questions.yaml"
RESULTS_DIR = Path(__file__).parent / "results"


def load_questions(category: str | None, limit: int | None) -> list[dict]:
    data = yaml.safe_load(QUESTIONS_PATH.read_text())
    questions = data["questions"]
    if category:
        questions = [q for q in questions if q["category"] == category]
    return questions[:limit] if limit else questions


def score_interactively(item: dict, answer) -> str:
    print("\n" + "=" * 72)
    print(f"[{item['id']}] {item['question']}")
    print("-" * 72)
    print(answer.text)
    if answer.citations:
        print("\nSources:")
        for c in answer.citations:
            print(f"  - {c.title}: {c.url}")
    print("\nExpected facts:")
    for fact in item["expected_facts"]:
        print(f"  * {fact}")
    if item["expected_sources"]:
        print(f"Expected sources: {', '.join(item['expected_sources'])}")
    while True:
        verdict = input("score [p]ass / [f]ail / [x]partial > ").strip().lower()
        if verdict in {"p", "f", "x"}:
            return {"p": "pass", "f": "fail", "x": "partial"}[verdict]


async def run(args) -> None:
    settings = get_settings()
    from gw2mcp.mcpserver.app import create_server

    server = create_server()
    core = AgentCore(settings, lambda: AgentMcpClient.from_inmemory(server))

    questions = load_questions(args.category, args.limit)
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = RESULTS_DIR / f"{stamp}.jsonl"

    results = []
    try:
        for i, item in enumerate(questions, 1):
            print(f"\n[{i}/{len(questions)}] asking: {item['question']}", flush=True)
            answer = await core.ask(item["question"])
            verdict = None if args.no_score else score_interactively(item, answer)
            record = {
                "id": item["id"],
                "category": item["category"],
                "question": item["question"],
                "answer": answer.text,
                "citations": [{"title": c.title, "url": c.url} for c in answer.citations],
                "verdict": verdict,
                "latency_ms": answer.trace.latency_ms,
                "cost_usd": answer.trace.cost_usd,
                "rounds": answer.trace.rounds_used,
                "tool_calls": len(answer.trace.tool_calls),
                "run_id": answer.trace.run_id,
                "model_id": answer.trace.model_id,
            }
            results.append(record)
            with out_path.open("a") as fh:
                fh.write(json.dumps(record) + "\n")
    finally:
        await core.aclose()

    print(f"\nResults written to {out_path}")
    scored = [r for r in results if r["verdict"]]
    if scored:
        passes = sum(r["verdict"] == "pass" for r in scored)
        partials = sum(r["verdict"] == "partial" for r in scored)
        print(f"Accuracy: {passes}/{len(scored)} pass ({partials} partial) "
              f"= {100 * passes / len(scored):.0f}%")
    factual = [r for r in results if r["category"] not in {"decline"}]
    with_cites = sum(bool(r["citations"]) for r in factual)
    print(f"Citation presence (non-decline): {with_cites}/{len(factual)}")
    latencies = [r["latency_ms"] / 1000 for r in results]
    costs = [r["cost_usd"] for r in results if r["cost_usd"] is not None]
    if latencies:
        print(f"Latency: median {statistics.median(latencies):.1f}s, max {max(latencies):.1f}s")
    if costs:
        print(f"Cost: avg ${statistics.mean(costs):.4f}, total ${sum(costs):.2f}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    parser.add_argument("--category", choices=["simple", "multihop", "live", "decline", "fuzzy"])
    parser.add_argument("--no-score", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

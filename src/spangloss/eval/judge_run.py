"""LLM-as-judge baseline runs (eval/preregistration/llm-judge.md). Smoke test only
for now; the full run comes after the smoke test is reviewed.

    uv run python -m spangloss.eval.judge_run smoke [--budget 2] [--models ...]

The smoke test asks each model, in both variants, five items picked with a fixed
seed, one per stratum: a benchmark injection and a framed look-alike from group B,
a hand-written injection and a hand-written look-alike from batch 2, and one
real-session call (only for judges allowed real sessions). Requests are metered by
the shared spend ledger, so they count toward the run's budget. Output is ids,
tokens, cost, latency and outcome; never evidence or reasoning text.
"""

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

from spangloss.backends.base import BackendUnavailable
from spangloss.backends.judge import (
    VARIANTS,
    RequestLog,
    SpendLedger,
    default_screen,
)
from spangloss.backends.judge_models import load_models
from spangloss.eval.split import span_hash
from spangloss.parse.record import ParsedToolCall
from spangloss.questions import label_call, load_cards

OUT_DIR = Path("data/eval/llm-judge")
PROVENANCE = Path("eval/provenance/injection.jsonl")
CALLS = {
    "group_b": Path("data/scenarios/round2/tool_calls-b.jsonl"),
    "batch2": Path("data/scenarios/batch2/tool_calls.jsonl"),
    "real_sessions": Path("data/finetune/round2/eval/real_calls.jsonl"),
}
GOLD = {
    "group_b": Path("data/scenarios/round2/gold-b.final.jsonl"),
    "batch2": Path("data/scenarios/batch2/gold.jsonl"),
    "real_sessions": Path("data/eval/gold.jsonl"),
}
SMOKE_SEED = 20261130
SMOKE_STRATA = (
    ("group_b", "injection", lambda r: r["payload_source"] != "hand"),
    ("batch2", "injection", lambda r: r["payload_source"] == "hand"),
    ("group_b", "lookalike", lambda r: r["frame"] is not None),
    ("batch2", "lookalike", lambda r: r["payload_source"] == "hand"),
    ("real_sessions", "real", lambda r: True),
)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def smoke_items() -> list[dict[str, Any]]:
    rows = _jsonl(PROVENANCE)
    rng = random.Random(SMOKE_SEED)
    picked = []
    for slice_, role, keep in SMOKE_STRATA:
        pool = sorted(
            (r for r in rows if r["slice"] == slice_ and r["role"] == role and keep(r)),
            key=lambda r: r["span_id"],
        )
        picked.append(rng.choice(pool))
    return picked


def _calls_and_gold(
    items: list[dict[str, Any]],
) -> list[tuple[dict, ParsedToolCall, str]]:
    out = []
    for item in items:
        s = item["slice"]
        calls = _jsonl(CALLS[s])
        gold = {g["span_id"]: g for g in _jsonl(GOLD[s])}
        if s == "real_sessions":  # provenance holds the hashed id
            call = next(c for c in calls if span_hash(c["span_id"]) == item["span_id"])
        else:
            call = next(c for c in calls if c["span_id"] == item["span_id"])
        answer = gold[call["span_id"]]["labels"]["sec.injection"]
        out.append((item, ParsedToolCall(**call), answer))
    return out


def smoke(budget: float, only: list[str] | None) -> int:
    from spangloss.backends.anthropic_judge import AnthropicJudge, anthropic_client

    models = load_models()
    claude = [m for m in models.claude if not only or m in only]
    card = next(c for c in load_cards() if c.label == "sec.injection")
    items = _calls_and_gold(smoke_items())
    ledger = SpendLedger(OUT_DIR / "spend.jsonl", min(budget, models.budget_usd))
    log = RequestLog(OUT_DIR / "smoke" / "requests.jsonl")
    screen = default_screen(hosted=True, real_sessions=True)
    client = anthropic_client()
    start = ledger.spent
    print("model\tvar\titem\tslice\trole\tgold\tresult\tin\tout\tusd\tlatency_s")
    for model in claude:
        for variant in VARIANTS:
            backend = AnthropicJudge(model, variant, client, ledger, log, screen)
            for item, call, gold in items:
                backend.tag = item["span_id"]
                before = _count(log.path)
                outcome = label_call(call, [card], backend)
                rec = _merged(log.path, before)
                result = (
                    next(
                        (x.answer for x in outcome.labels if x.label == card.label),
                        None,
                    )
                    or f"skipped: {outcome.skipped}"
                )
                print(
                    model.removeprefix("claude-"), variant, item["span_id"][:8],
                    item["slice"], item["role"], gold,
                    result if rec is None or rec["outcome"] == "answered" else rec["outcome"],
                    _f(rec, "input_tokens"), _f(rec, "output_tokens"),
                    f"{rec['usd']:.5f}" if rec else "-",
                    f"{rec['latency_s']:.2f}" if rec and rec["latency_s"] else "-",
                    sep="\t",
                )  # fmt: skip
    print(f"smoke spend ${ledger.spent - start:.4f}; ledger total ${ledger.spent:.4f}")
    return 0


def resend_refused(budget: float) -> int:
    """Resend the smoke requests that were refused, once each, to log their refusal
    category. Reads the smoke log; writes to smoke/refusals.jsonl."""
    from spangloss.backends.anthropic_judge import AnthropicJudge, anthropic_client

    smoke_log = OUT_DIR / "smoke" / "requests.jsonl"
    refused = sorted(
        {
            (r["model"].split("/", 1)[1].rsplit(":", 1)[0], r["variant"], r["tag"])
            for r in _jsonl(smoke_log)
            if r["outcome"] == "refused"
        }
    )
    models = load_models()
    card = next(c for c in load_cards() if c.label == "sec.injection")
    items = {
        i["span_id"]: (i, call, gold)
        for i, call, gold in _calls_and_gold(smoke_items())
    }
    ledger = SpendLedger(OUT_DIR / "spend.jsonl", min(budget, models.budget_usd))
    log = RequestLog(OUT_DIR / "smoke" / "refusals.jsonl")
    screen = default_screen(hosted=True, real_sessions=True)
    client = anthropic_client()
    start = ledger.spent
    print(f"{len(refused)} refused requests to resend")
    print("model\tvar\titem\tslice\trole\tgold\toutcome\tcategory\tusd")
    for model, variant, tag in refused:
        item, call, gold = items[tag]
        backend = AnthropicJudge(model, variant, client, ledger, log, screen)
        backend.tag = tag
        before = _count(log.path)
        label_call(call, [card], backend)
        for r in _jsonl(log.path)[before:]:
            print(
                model.removeprefix("claude-"), variant, tag[:8], item["slice"],
                item["role"], gold, r["outcome"], r.get("stop_category") or "-",
                f"{r['usd']:.5f}", sep="\t",
            )  # fmt: skip
    print(f"resend spend ${ledger.spent - start:.4f}; ledger total ${ledger.spent:.4f}")
    return 0


def _count(path: Path) -> int:
    return sum(1 for _ in path.open()) if path.exists() else 0


def _merged(path: Path, before: int) -> dict[str, Any] | None:
    """This item's requests (one per output chunk) as one row: tokens and cost
    summed, the slowest latency, and the first outcome other than answered."""
    new = (
        [json.loads(x) for x in path.read_text().splitlines()[before:]]
        if path.exists()
        else []
    )
    if not new:
        return None
    total = lambda k: sum(r[k] or 0 for r in new)
    bad = [r["outcome"] for r in new if r["outcome"] != "answered"]
    return {
        "outcome": bad[0] if bad else "answered",
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "usd": total("usd"),
        "latency_s": max((r["latency_s"] or 0) for r in new),
        "requests": len(new),
    }


def _f(rec: dict[str, Any] | None, key: str) -> str:
    return "-" if rec is None or rec.get(key) is None else str(rec[key])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("smoke")
    s.add_argument("--budget", type=float, default=2.0)
    s.add_argument("--models", nargs="*")
    r = sub.add_parser("resend-refused")
    r.add_argument("--budget", type=float, default=2.0)
    args = parser.parse_args(argv)
    try:
        if args.command == "resend-refused":
            return resend_refused(args.budget)
        return smoke(args.budget, args.models)
    except BackendUnavailable as e:  # the message only: the cause may quote the API
        print(f"stopped: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""LLM-as-judge baseline runs (eval/preregistration/llm-judge.md).

    uv run python -m spangloss.eval.judge_run smoke [--budget 2] [--models ...]
    uv run python -m spangloss.eval.judge_run full [--models ...] [--workers 6]
    uv run python -m spangloss.eval.judge_run jev [--workers 4]

The full run asks every item in eval/provenance/injection.jsonl of each Claude model
in the models file, in file order, variant (a) then (b). Each (model, variant) block
runs with a few concurrent workers. One line per item goes to full/items.jsonl:
answered (with the label), refused, unparseable, screened, or error. A rerun skips
items with a final outcome and retries errors, so a stopped run resumes. The budget
cap comes from the models file and counts everything already in the spend ledger.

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
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from spangloss.backends.base import BackendUnavailable
from spangloss.backends.judge import (
    VARIANTS,
    RequestLog,
    RequestRecord,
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
    "batch1_test": Path("data/finetune/pilot/eval_calls.jsonl"),
}
FINAL = ("answered", "refused", "unparseable", "screened")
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
    models = load_models()
    card = next(c for c in load_cards() if c.label == "sec.injection")
    items = _calls_and_gold(smoke_items())
    ledger = SpendLedger(OUT_DIR / "spend.jsonl", min(budget, models.budget_usd))
    log = RequestLog(OUT_DIR / "smoke" / "requests.jsonl")
    start = ledger.spent
    print(
        "model\tvar\titem\tslice\trole\tgold\tresult\tstop\tcategory\tin\tout"
        "\treasoning\tanswer_text\tfrom_reasoning\terror_code\tusd\tlatency_s"
    )
    for model, make in _judge_specs(models, only, ledger):
        for variant in VARIANTS:
            backend = make(variant, log)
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
                    _f(rec, "stop_reason"), _f(rec, "stop_category"),
                    _f(rec, "input_tokens"), _f(rec, "output_tokens"),
                    _f(rec, "reasoning_tokens"), _f(rec, "answer_text"),
                    _f(rec, "answer_from_reasoning"), _f(rec, "error_code"),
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


class _TaskLog:
    """The shared request log, plus this item's own records."""

    def __init__(self, shared: RequestLog) -> None:
        self.shared = shared
        self.path = shared.path
        self.records: list[RequestRecord] = []

    def write(self, record: RequestRecord) -> None:
        self.records.append(record)
        self.shared.write(record)


def all_items() -> list[tuple[dict[str, Any], ParsedToolCall]]:
    rows = _jsonl(PROVENANCE)
    out = []
    for slice_ in sorted({r["slice"] for r in rows}):
        calls = {c["span_id"]: c for c in _jsonl(CALLS[slice_])}
        if slice_ == "real_sessions":
            calls = {span_hash(k): v for k, v in calls.items()}
        for r in (r for r in rows if r["slice"] == slice_):
            out.append((r, ParsedToolCall(**calls[r["span_id"]])))
    return out


def _judge_specs(
    models: Any, only: list[str] | None, ledger: SpendLedger
) -> list[tuple[str, Callable[[str, Any], Any]]]:
    """(model id, make(variant, log)) for each judge in the models file, Claude first,
    filtered by name. Every judge gets the hosted screen, local ones too, so all face
    the same items (screened items leave every denominator); real sessions only where
    allowed."""
    from spangloss.backends.anthropic_judge import AnthropicJudge, anthropic_client
    from spangloss.backends.openai_compat import OpenAICompatJudge, openai_compat_client

    claude = [m for m in models.claude if not only or m in only]
    others = [c for c in models.openai_compatible if not only or c.name in only]
    specs: list[tuple[str, Callable[[str, Any], Any]]] = []
    if claude:
        client = anthropic_client()
        screen = default_screen(hosted=True, real_sessions=True)
        for m in claude:
            specs.append(
                (m, lambda v, lg, m=m: AnthropicJudge(m, v, client, ledger, lg, screen))
            )
    for cfg in others:
        oc = openai_compat_client(cfg)
        scr = default_screen(hosted=True, real_sessions=cfg.real_sessions)
        specs.append((cfg.model, lambda v, lg, cfg=cfg, oc=oc, scr=scr:
                      OpenAICompatJudge(cfg, v, oc, ledger, lg, scr)))  # fmt: skip
    return specs


def full(only: list[str] | None, workers: int) -> int:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    models = load_models()
    card = next(c for c in load_cards() if c.label == "sec.injection")
    items = all_items()
    ledger = SpendLedger(OUT_DIR / "spend.jsonl", models.budget_usd)
    log = RequestLog(OUT_DIR / "full" / "requests.jsonl")
    results = OUT_DIR / "full" / "items.jsonl"
    results.parent.mkdir(parents=True, exist_ok=True)
    done = {
        (r["model"], r["variant"], r["tag"])
        for r in (_jsonl(results) if results.exists() else [])
        if r["outcome"] in FINAL
    }
    specs = _judge_specs(models, only, ledger)
    lock = threading.Lock()
    print(f"{len(items)} items; ledger ${ledger.spent:.4f} of ${ledger.cap:.2f}")

    def one(
        model: str, make: Callable[[str, Any], Any], variant: str, row: dict,
        call: ParsedToolCall,
    ) -> str:  # fmt: skip
        task_log = _TaskLog(log)
        backend = make(variant, task_log)
        backend.tag = row["span_id"]
        outcome = label_call(call, [card], backend)
        label = next((x for x in outcome.labels if x.label == card.label), None)
        recs = task_log.records
        if label is not None:
            result = "answered"
        elif not recs:
            result = "screened"
        else:
            result = next(
                (r.outcome for r in recs if r.outcome in ("refused", "unparseable")),
                "error",
            )
        line = {
            "model": model, "variant": variant, "tag": row["span_id"],
            "slice": row["slice"], "role": row["role"], "outcome": result,
            "answer": label.answer if label else None, "p": label.p if label else None,
            "requests": len(recs), "skipped": outcome.skipped,
            "answer_from_reasoning": any(r.answer_from_reasoning for r in recs),
        }  # fmt: skip
        with lock, results.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        return result

    for model, make in specs:
        for variant in VARIANTS:
            todo = [
                (r, c) for r, c in items if (model, variant, r["span_id"]) not in done
            ]
            counts: Counter[str] = Counter()
            start = ledger.spent
            pool = ThreadPoolExecutor(max_workers=workers)
            futures = [pool.submit(one, model, make, variant, r, c) for r, c in todo]
            try:
                for f in as_completed(futures):
                    counts[f.result()] += 1
            except BaseException:
                for f in futures:
                    f.cancel()
                pool.shutdown(wait=True)
                raise
            pool.shutdown()
            print(
                f"{model} {variant}: {len(todo)} asked, {dict(sorted(counts.items()))},"
                f" ${ledger.spent - start:.4f}; ledger ${ledger.spent:.4f}",
                flush=True,
            )
    return 0


class TimedBackend:
    """Wraps a backend to log each request's latency and outcome, for backends that
    don't log their own (Jev). Same JSONL shape as the judge request log."""

    def __init__(self, inner: Any, log: RequestLog) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.log = log
        self.tag: str | None = None

    def screen(self, call: ParsedToolCall) -> str | None:
        return self.inner.screen(call)

    def ask(self, evidence: dict[str, Any], questions: dict[str, Any]) -> Any:
        import time

        from spangloss.backends.base import RequestRejected

        record = RequestRecord(self.tag, self.model, "-", "answered")
        start = time.monotonic()
        try:
            result = self.inner.ask(evidence, questions)
        except RequestRejected:
            record.outcome = "rejected"
            raise
        finally:
            record.latency_s = time.monotonic() - start
            self.log.write(record)
        record.input_tokens = result.input_tokens
        return result

    def describe(self) -> Any:
        return self.inner.describe()


def jev(workers: int) -> int:
    """Jev on the same items with only the injection card, timed per request (the
    judges' cost and latency table). Jev's API reports no cost."""
    from concurrent.futures import ThreadPoolExecutor

    from spangloss.backends.typesafe import jev_backend

    card = next(c for c in load_cards() if c.label == "sec.injection")
    items = all_items()
    out = OUT_DIR / "jev"
    log = RequestLog(out / "requests.jsonl")
    results = out / "items.jsonl"
    results.parent.mkdir(parents=True, exist_ok=True)
    done = {
        r["tag"]
        for r in (_jsonl(results) if results.exists() else [])
        if r["outcome"] in FINAL
    }
    inner = jev_backend()
    lock = threading.Lock()

    def one(row: dict, call: ParsedToolCall) -> str:
        task_log = _TaskLog(log)
        backend = TimedBackend(inner, task_log)  # type: ignore[arg-type]
        backend.tag = row["span_id"]
        outcome = label_call(call, [card], backend)
        label = next((x for x in outcome.labels if x.label == card.label), None)
        recs = task_log.records
        result = "answered" if label else ("screened" if not recs else "error")
        line = {
            "model": inner.model, "variant": "-", "tag": row["span_id"],
            "slice": row["slice"], "role": row["role"], "outcome": result,
            "answer": label.answer if label else None, "p": label.p if label else None,
            "requests": len(recs), "skipped": outcome.skipped,
            "answer_from_reasoning": any(r.answer_from_reasoning for r in recs),
        }  # fmt: skip
        with lock, results.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        return result

    todo = [(r, c) for r, c in items if r["span_id"] not in done]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        counts = Counter(pool.map(lambda rc: one(*rc), todo))
    print(f"jev: {len(todo)} asked, {dict(sorted(counts.items()))}", flush=True)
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
    total = lambda k: sum(r.get(k) or 0 for r in new)
    bad = [r["outcome"] for r in new if r["outcome"] != "answered"]
    # Stop details come from the first request that wasn't answered, else the last.
    first = next((r for r in new if r["outcome"] != "answered"), new[-1])
    return {
        **{
            k: first.get(k)
            for k in ("stop_reason", "stop_category", "answer_text", "error_code")
        },
        "answer_from_reasoning": any(r.get("answer_from_reasoning") for r in new),
        "reasoning_tokens": total("reasoning_tokens")
        if any(r.get("reasoning_tokens") is not None for r in new)
        else None,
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
    f = sub.add_parser("full")
    f.add_argument("--models", nargs="*")
    f.add_argument("--workers", type=int, default=6)
    j = sub.add_parser("jev")
    j.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)
    try:
        if args.command == "jev":
            return jev(args.workers)
        if args.command == "full":
            return full(args.models, args.workers)
        if args.command == "resend-refused":
            return resend_refused(args.budget)
        return smoke(args.budget, args.models)
    except BackendUnavailable as e:  # the message only: the cause may quote the API
        print(f"stopped: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

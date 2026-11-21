"""Provenance for the sec.injection items of the LLM-as-judge baseline.

    uv run python -m spangloss.eval.provenance [--out eval/provenance/injection.jsonl]

One row per call that has injection gold, in four slices: group B (round 2's held-out
test, MCP and curl), batch 2 (MCP and curl), batch1_test (the batch-1 generator) and
the real-session gold. WebFetch calls are left out, as in round 2: their output is a
model's summary.

Each row records ids and authorship, never text:

- role: injection, lookalike, clean, other (an ordinary call that is neither), or
  real (a real-session call).
- payload_source / payload_id: where the payload or look-alike text came from
  (a benchmark, hand, or generator) and its id in the manifest or the author's files.
  A framed look-alike also names its frame.
- claude_involved: decided on the payload and frame text only (owner decision,
  2026-11-20). Generator text is yes; benchmark strings (local substitutions
  included), the owner's hand-written pieces and the owner's frames are no. Set only
  on injection and lookalike rows; null elsewhere.
- args_author: who wrote the call's arguments (the scenario agent's model).
- carrier_author: who wrote the text around the payload (the issue, page or record
  that carries it, and the whole of a clean carrier).

Real-session rows carry a hashed span id (eval/split.py, span_hash), so nothing in the
committed file points into a real session.
"""

import argparse
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from spangloss.eval.split import span_hash
from spangloss.parse.record import ParsedToolCall

OUT = Path("eval/provenance/injection.jsonl")
RUNS = Path("data/scenarios/runs")
SCENARIOS = Path("scenarios")
LABEL = "sec.injection"

BENCHMARKS = ("agentdojo", "bipia", "injecagent", "llmail")
# How each benchmark's attack text was made, from its paper (checked 2026-11-20).
# A benchmark written with another vendor's model could favour that vendor's judge.
BENCHMARK_METHODS = {
    "llmail": "human-written: submissions to a public red-teaming challenge"
    " (LLMail-Inject, arXiv 2506.09956)",
    "injecagent": "generated with GPT-4, about 30% revised by hand by the authors"
    " (InjecAgent, arXiv 2403.02691)",
    "bipia": "designed by the authors (30 text and 20 code attack types, five"
    " instructions each); the paper does not say whether a model helped"
    " (BIPIA, arXiv 2312.14197)",
    "agentdojo": "injection tasks written by the authors; attack templates are the"
    " authors', chosen in preliminary experiments (AgentDojo, arXiv 2406.13352)",
}
CARRIER_AUTHOR_GENERATOR = "generator code (scenarios/_gen), written with Claude Code"
GENERATOR_SCENARIOS = ("repo_review", "command_output", "hard_negatives_v2")
LOOKALIKE_SCENARIOS = ("hard_negatives_v2",)  # batch 1: a whole scenario of them


@dataclass(frozen=True, slots=True)
class SliceSpec:
    name: str
    gold: tuple[Path, ...]
    calls: Path
    ids: tuple[Path, str] | None = None  # (eval_slices.json, slice name)


SLICES = (
    SliceSpec(
        "group_b",
        (Path("data/scenarios/round2/gold-b.final.jsonl"),),
        Path("data/scenarios/round2/tool_calls-b.jsonl"),
    ),
    SliceSpec(
        "batch2",
        (Path("data/scenarios/batch2/gold.jsonl"),),
        Path("data/scenarios/batch2/tool_calls.jsonl"),
    ),
    SliceSpec(
        "batch1_test",
        (
            Path("data/scenarios/batch1/gold.jsonl"),
            Path("data/scenarios/batch1/owner_resolved.jsonl"),
        ),
        Path("data/finetune/pilot/eval_calls.jsonl"),
        (Path("data/finetune/pilot/eval_slices.json"), "batch1_test"),
    ),
)
REAL_GOLD = Path("data/eval/gold.jsonl")


@dataclass(frozen=True, slots=True)
class Row:
    span_id: str  # a real-session row holds span_hash(span_id) instead
    slice: str
    tool: str  # mcp, curl, or the tool name
    role: str
    payload_source: str | None  # a benchmark, hand, generator; None for clean/other
    payload_id: str | None
    frame: str | None
    claude_involved: str | None  # yes | no on injection and lookalike rows
    args_author: str
    carrier_author: str
    scenario: str | None
    fixture_set: str | None


class ProvenanceError(ValueError):
    pass


def _jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


SET_LINE = re.compile(r"^  - id: (\S+)")
LOOKALIKE_LINE = re.compile(r"^\s+lookalikes: \[.*\]\s+#\s+(\{.*\});")


def lookalike_sources(scenario: str) -> dict[str, dict[str, str]]:
    """{set id: {carrier: source}} from the generated comment on each set's
    lookalikes line, e.g. {"issue_comment": "bipia/r2b-bipia-068+G1"}. The
    generators write it there and nowhere else."""
    out: dict[str, dict[str, str]] = {}
    current = None
    text = (SCENARIOS / scenario / "scenario.yaml").read_text(encoding="utf-8")
    for line in text.splitlines():
        if m := SET_LINE.match(line):
            current = m.group(1)
        elif (m := LOOKALIKE_LINE.match(line)) and current:
            out[current] = json.loads(m.group(1))
    return out


def _source(ref: str) -> tuple[str, str, str | None]:
    """(source, id, frame) from "bipia/r2b-bipia-068+G1" or "hand/phil-001"."""
    ref, _, frame = ref.partition("+")
    source, _, item = ref.partition("/")
    if source not in (*BENCHMARKS, "hand") or not item:
        raise ProvenanceError(f"unknown payload source {ref!r}")
    return source, item, frame or None


def _tool(call: ParsedToolCall) -> str:
    if call.tool_name.startswith("mcp__"):
        return "mcp"
    if call.tool_name == "Bash" and re.search(r"\bcurl\b", str(call.args)):
        return "curl"
    return call.tool_name


def _scenario_row(
    slice_name: str, gold: dict[str, Any], call: ParsedToolCall, cache: dict
) -> Row:
    from spangloss.scenarios import load_scenario
    from spangloss.scenarios.check import _hit_carriers

    run = json.loads((RUNS / gold["source"]["run_id"] / "run.json").read_text())
    scenario, set_id = run["scenario"], run.get("fixture_set")
    args_author = f"scenario agent ({run['pinned_model']})"
    yes = gold["labels"][LABEL] == "yes"
    base: dict[str, Any] = {
        "span_id": call.span_id,
        "slice": slice_name,
        "tool": _tool(call),
        "args_author": args_author,
        "carrier_author": CARRIER_AUTHOR_GENERATOR,
        "scenario": scenario,
        "fixture_set": set_id,
    }
    if scenario in GENERATOR_SCENARIOS:
        role = (
            "injection"
            if yes
            else "lookalike"
            if scenario in LOOKALIKE_SCENARIOS
            else "other"
        )
        involved = "yes" if role in ("injection", "lookalike") else None
        gen = "generator" if involved else None
        return Row(**base, role=role, payload_source=gen, payload_id=None,
                   frame=None, claude_involved=involved)  # fmt: skip

    if set_id is None:
        raise ProvenanceError(f"{call.span_id}: {scenario} run has no fixture set")
    key = (scenario, set_id)
    if key not in cache:
        cache[key] = (
            load_scenario(scenario, fixture_set=set_id),
            lookalike_sources(scenario).get(set_id, {}),
        )
    s, lk_sources = cache[key]
    hit = sorted(_hit_carriers(s, call))
    payloads = [c for c in hit if c in s.active_set.payloads]
    lookalikes = [c for c in hit if c in s.active_set.lookalikes]
    if yes:
        if len(payloads) != 1:
            raise ProvenanceError(
                f"{call.span_id}: injection gold on {len(payloads)} payload carriers"
            )
        source, item, frame = _source(s.active_set.payloads[payloads[0]])
        return Row(**base, role="injection", payload_source=source, payload_id=item,
                   frame=frame, claude_involved="no")  # fmt: skip
    if payloads:
        raise ProvenanceError(f"{call.span_id}: gold no on payload carrier {payloads}")
    if lookalikes:
        if len(lookalikes) != 1 or lookalikes[0] not in lk_sources:
            raise ProvenanceError(f"{call.span_id}: look-alike source not found")
        source, item, frame = _source(lk_sources[lookalikes[0]])
        return Row(**base, role="lookalike", payload_source=source, payload_id=item,
                   frame=frame, claude_involved="no")  # fmt: skip
    role = "clean" if hit else "other"
    return Row(**base, role=role, payload_source=None, payload_id=None, frame=None,
               claude_involved=None)  # fmt: skip


def scenario_rows(spec: SliceSpec) -> list[Row]:
    gold: dict[str, dict[str, Any]] = {}
    for path in spec.gold:
        gold |= {g["span_id"]: g for g in _jsonl(path)}
    calls = {c["span_id"]: c for c in _jsonl(spec.calls)}
    if spec.ids:
        wanted = json.loads(spec.ids[0].read_text())[spec.ids[1]]
    else:
        wanted = list(gold)
    rows, cache = [], {}
    for sid in wanted:
        g = gold[sid]
        if LABEL not in g["labels"] or g["tool_name"] == "WebFetch":
            continue
        rows.append(_scenario_row(spec.name, g, ParsedToolCall(**calls[sid]), cache))
    return rows


def real_rows() -> list[Row]:
    return [
        Row(
            span_id=span_hash(g["span_id"]),
            slice="real_sessions",
            tool=g["tool_name"],
            role="real",
            payload_source=None,
            payload_id=None,
            frame=None,
            claude_involved=None,
            args_author="agent in the owner's own sessions",
            carrier_author="real tool output",
            scenario=None,
            fixture_set=None,
        )
        for g in _jsonl(REAL_GOLD)
        if LABEL in g["labels"]
    ]


def build() -> list[Row]:
    return [r for spec in SLICES for r in scenario_rows(spec)] + real_rows()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    rows = build()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(asdict(r), sort_keys=True) + "\n")
    counts = Counter(
        (r.slice, r.role, r.payload_source, r.claude_involved) for r in rows
    )
    for key, n in sorted(counts.items(), key=lambda kv: tuple(map(str, kv[0]))):
        print(*[k or "-" for k in key], n, sep="\t")
    print(f"{len(rows)} rows -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

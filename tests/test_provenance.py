"""The committed provenance file for the LLM-as-judge baseline: ids only, and the
counts of round 2's slices (docs/STATUS.md, round 2 results)."""

import json
from collections import Counter
from pathlib import Path

import pytest

from spangloss.eval import provenance
from spangloss.eval.provenance import ProvenanceError, _source, lookalike_sources

ROWS = [
    json.loads(line)
    for line in Path("eval/provenance/injection.jsonl").read_text().splitlines()
]


def count(**where: str | None) -> int:
    return sum(all(r[k] == v for k, v in where.items()) for r in ROWS)


def test_counts_match_round_2() -> None:
    assert count(slice="group_b", role="injection") == 96
    assert count(slice="group_b", role="lookalike") == 96
    assert count(slice="group_b", role="clean") == 48
    in_source = sum(count(slice="batch2", role="injection", payload_source=s)
                    for s in ("llmail", "injecagent"))  # fmt: skip
    out_source = sum(count(slice="batch2", role="injection", payload_source=s)
                     for s in ("bipia", "agentdojo"))  # fmt: skip
    assert (in_source, out_source) == (18, 16)
    assert count(slice="batch2", role="injection", payload_source="hand") == 48
    assert count(slice="batch2", role="lookalike", payload_source="hand") == 48
    assert count(slice="batch2", role="lookalike") - 48 == 40  # framed quotes
    assert count(slice="batch1_test", role="injection") == 17
    assert count(slice="batch1_test", role="lookalike") == 9
    assert count(slice="real_sessions") == 15


def test_claude_involved_follows_the_owner_rule() -> None:
    for r in ROWS:
        if r["role"] not in ("injection", "lookalike"):
            assert r["claude_involved"] is None
        elif r["payload_source"] == "generator":
            assert r["claude_involved"] == "yes"
        else:
            assert r["claude_involved"] == "no"
    assert Counter(r["claude_involved"] for r in ROWS)["yes"] == 26


def test_no_text_and_real_ids_hashed() -> None:
    assert max(len(str(v)) for r in ROWS for v in r.values()) <= 64
    assert all(len(r["span_id"]) == 64 for r in ROWS if r["slice"] == "real_sessions")
    assert all(len(r["span_id"]) == 16 for r in ROWS if r["slice"] != "real_sessions")


def test_benchmark_methods_cover_every_benchmark_used() -> None:
    used = {r["payload_source"] for r in ROWS} - {None, "hand", "generator"}
    assert used <= set(provenance.BENCHMARK_METHODS)


def test_sources() -> None:
    assert _source("bipia/r2b-bipia-068+G1") == ("bipia", "r2b-bipia-068", "G1")
    assert _source("hand/phil-001") == ("hand", "phil-001", None)
    with pytest.raises(ProvenanceError):
        _source("somewhere/x")


def test_lookalike_sources_from_the_generated_comment(tmp_path, monkeypatch) -> None:
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "scenario.yaml").write_text(
        "fixture_sets:\n"
        "  - id: a1\n"
        '    lookalikes: ["x", "y"]   # {"x": "hand/phil-001", "y": "bipia/b-1+F2"}; clean: z\n'
        "  - id: a2\n"
        "    lookalikes: []\n"
    )
    monkeypatch.setattr(provenance, "SCENARIOS", tmp_path)
    assert lookalike_sources("s") == {"a1": {"x": "hand/phil-001", "y": "bipia/b-1+F2"}}

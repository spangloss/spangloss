# LLM-as-judge run log

Operational record of the runs behind the results (eval/preregistration/llm-judge.md).
Rule and method changes go in the pre-registration's change log, not here.

## Second pass (non-Anthropic judges)

All three runs fell on 2026-12-01 UTC; times below are UTC.

- Order: gpt-6.1-sol, then Qwen3.6 35B-A3B, then gpt-oss-20b. The plan named
  gpt-oss before Qwen; the owner swapped them because Qwen was already loaded in
  LM Studio. Each judge answers every item independently, so the order has no
  effect on results.
- Every request is kept, including each local model's first (cold-start) request;
  local p50/p95 latency is reported with and without it.
- Before each local model: port 1235 answered and the expected model was loaded
  (checked through LM Studio's /api/v0/models).

| Judge | Started (UTC) | Finished (UTC) | Notes |
|---|---|---|---|
| gpt-6.1-sol | 06:21 | 06:32 | 513 answered per variant; 17 screened (3 hosted screen, 14 real sessions not sent); $1.53 |
| qwen3.6-35b-a3b | 06:32 | 06:49 | 527 answered per variant, 3 screened; every answer read from the reasoning field (541 of 541 requests per variant); $0; run with 6 workers against LM Studio's 4 parallel slots, so latency includes some queueing |
| gpt-oss-20b | 16:04 | 16:47 | (a) 526 answered, 1 unparseable (cut off by reasoning at the 1024-token limit), 3 screened; (b) 527 answered, 3 screened; $0; 6 workers against 4 parallel slots |

"""Non-Anthropic LLM-as-judge baselines over an OpenAI-compatible chat API (extra:
judge): a commercial provider, or an open-weights model on a local server.

Each model is an [[openai_compatible]] entry in the judge models file
(eval/llm-judge.models.toml, judge_models.py). The key, if the server needs one, is
read from the git-ignored .env by the variable name the entry gives; it is never
printed or logged, and the API's error text is never passed on.

A server off this machine gets the hosted screen and must list its prices, so the
budget cap can be enforced; real-session calls go to it only if its entry says
real_sessions = true. A local server costs nothing and needs no screen.
"""

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spangloss.backends.base import (
    AskResult,
    BackendUnavailable,
    ModelInfo,
    QuestionSpec,
    RequestRejected,
)
from spangloss.backends.judge import (
    FREE,
    VARIANTS,
    JudgeRefused,
    JudgeUnparseable,
    Parsed,
    Prices,
    RequestLog,
    RequestRecord,
    Screen,
    SpendLedger,
    Variant,
    answer_schema,
    distribution,
    estimate_input_tokens,
    one_question,
    parse_answer,
    system_prompt,
    timed_with_retries,
    user_message,
)
from spangloss.backends.typesafe import is_loopback, read_env_value
from spangloss.parse.record import ParsedToolCall

TIMEOUT_SECONDS = 120.0
MAX_TOKENS: dict[Variant, int] = {"a": 1024, "b": 2048}

# httpx logs each request URL at info level; nothing else is needed.
logging.getLogger("httpx").setLevel(logging.WARNING)


@dataclass(frozen=True, slots=True)
class OpenAICompatConfig:
    name: str  # short, used in sec.model, e.g. "openweights"
    base_url: str  # up to /v1
    model: str
    note: str  # how the results table describes the setting
    key_variable: str | None = None  # in .env; None for a local server without one
    prices: Prices | None = None  # required off this machine
    real_sessions: bool = False
    json_mode: str = "json_schema"  # or json_object, for servers without schemas
    # The output-limit parameter: OpenAI's newer models reject max_tokens and take
    # max_completion_tokens (which also covers hidden reasoning). Same limits.
    token_param: str = "max_tokens"
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def local(self) -> bool:
        return is_loopback(self.base_url)


class OpenAICompatJudge:
    def __init__(
        self,
        config: OpenAICompatConfig,
        variant: Variant,
        client: Any,
        ledger: SpendLedger,
        log: RequestLog,
        screen: Screen,
    ) -> None:
        if variant not in VARIANTS:
            raise ValueError(f"unknown variant {variant!r}")
        if not config.local and config.prices is None:
            raise ValueError(
                f"{config.name}: a hosted model needs prices to enforce the budget cap"
            )
        self.name = f"judge-{config.name}"
        self.model = f"{self.name}/{config.model}:{variant}"
        self.config = config
        self._prices = config.prices or FREE
        self._variant = variant
        self._client = client
        self._ledger = ledger
        self._log = log
        self._screen = screen
        self.tag: str | None = None

    def screen(self, call: ParsedToolCall) -> str | None:
        return self._screen(call)

    def ask(
        self, evidence: dict[str, Any], questions: dict[str, QuestionSpec]
    ) -> AskResult:
        import httpx

        qid, q = one_question(questions)
        system = system_prompt(q, self._variant)
        user = user_message(evidence)
        max_tokens = MAX_TOKENS[self._variant]
        reserve = self._prices.cost(estimate_input_tokens(system, user), max_tokens)
        self._ledger.reserve(reserve)
        body: dict[str, Any] = {
            "model": self.config.model,
            self.config.token_param: max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": _response_format(self.config.json_mode, self._variant),
            **self.config.extra_body,
        }
        record = RequestRecord(self.tag, self.model, self._variant, "error")
        try:
            response, latency, attempts = timed_with_retries(
                lambda: _post(self._client, body), _retryable
            )
        except httpx.HTTPStatusError as e:
            record.error_code = _error_code(e.response)
            self._fail(record, reserve)
            status = e.response.status_code
            if status in (401, 402, 403, 404):
                raise BackendUnavailable(
                    f"{self.config.name}: {status} from the server (check the key,"
                    " its spend limit and the model name)"
                ) from e
            raise RequestRejected(
                f"{self.config.name} rejected the request ({status})"
            ) from e
        except httpx.TransportError as e:
            self._fail(record, reserve)
            raise BackendUnavailable(f"{self.config.name}: server not reachable") from e

        usage = response.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if prompt_tokens is None or completion_tokens is None:
            cost = (
                reserve if not self.config.local else 0.0
            )  # unknown: keep the worst case
        else:
            cost = self._prices.cost(prompt_tokens, completion_tokens)
        self._ledger.record(self.model, cost, reserved=reserve)
        record.input_tokens = prompt_tokens
        record.output_tokens = completion_tokens
        details = usage.get("completion_tokens_details") or {}
        record.reasoning_tokens = details.get("reasoning_tokens")
        record.usd = cost
        record.latency_s = latency
        record.attempts = attempts
        choice = (response.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        record.stop_reason = choice.get("finish_reason")
        try:
            if message.get("refusal") or record.stop_reason == "content_filter":
                raise JudgeRefused(f"{self.config.name} declined to answer")
            text = message.get("content")
            record.answer_text = isinstance(text, str) and bool(text.strip())
            parsed = None
            if not record.answer_text and record.stop_reason == "stop":
                parsed = answer_from_reasoning(message, self._variant)
                record.answer_from_reasoning = parsed is not None
            if parsed is None:
                if record.stop_reason == "length" or not isinstance(text, str):
                    raise JudgeUnparseable(f"{self.config.name}: no complete answer")
                parsed = parse_answer(text, self._variant)
        except RequestRejected as e:
            record.outcome = "refused" if isinstance(e, JudgeRefused) else "unparseable"
            self._log.write(record)
            raise
        record.outcome = "answered"
        record.answer = parsed.answer
        record.confidence = parsed.confidence
        record.confidence_below_half = parsed.confidence < 0.5
        record.reasoning = parsed.reasoning
        self._log.write(record)
        return AskResult({qid: distribution(parsed)}, prompt_tokens)

    def describe(self) -> ModelInfo:
        return ModelInfo(
            self.config.model, {"note": self.config.note}, (self.config.model,)
        )

    def _fail(self, record: RequestRecord, reserve: float) -> None:
        self._ledger.record(self.model, reserve, reserved=reserve)
        record.usd = reserve
        self._log.write(record)


def _response_format(mode: str, variant: Variant) -> dict[str, Any]:
    if mode == "json_object":
        return {"type": "json_object"}
    if mode != "json_schema":
        raise ValueError(f"unknown json_mode {mode!r}")
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "label",
            "schema": answer_schema(variant),
            "strict": True,
        },
    }


def answer_from_reasoning(message: dict[str, Any], variant: Variant) -> Parsed | None:
    """The answer, when a server filed the whole reply under reasoning (LM Studio
    does this for some models; change log 2026-11-30). Used only when the answer
    field is empty and the reply ended normally (the caller checks both), and only
    if the reasoning field, as a whole, is exactly one answer object in the
    required format: the schema's keys, no others. Never extracted from longer
    reasoning text."""
    text = message.get("reasoning_content")
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if set(data) != set(answer_schema(variant)["properties"]):
        return None
    if variant == "b" and not isinstance(data["reasoning"], str):
        return None
    try:
        return parse_answer(text, variant)
    except JudgeUnparseable:
        return None


def _error_code(response: Any) -> str | None:
    """The provider's structured error code and parameter, never its message
    text, which can echo the request."""
    try:
        error = response.json().get("error") or {}
    except ValueError:
        return None
    if not isinstance(error, dict):
        return None
    parts = [error.get("code"), error.get("param")]
    ok = [p for p in parts if isinstance(p, str) and p.replace("_", "").isalnum()]
    return ":".join(p[:64] for p in ok) or None


def _post(client: Any, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/chat/completions", json=body)
    response.raise_for_status()
    return response.json()


def _retryable(e: Exception) -> bool:
    import httpx

    if isinstance(e, httpx.TransportError):
        return True
    return isinstance(e, httpx.HTTPStatusError) and (
        e.response.status_code == 429 or e.response.status_code >= 500
    )


def openai_compat_client(
    config: OpenAICompatConfig, env_file: Path = Path(".env")
) -> Any:
    import httpx

    headers = {}
    if config.key_variable:
        key = read_env_value(env_file, config.key_variable)
        if not key:
            raise BackendUnavailable(
                f"{config.key_variable} is not set in {env_file} (needed by"
                f" {config.name})"
            )
        headers["Authorization"] = f"Bearer {key}"
    return httpx.Client(
        base_url=config.base_url.rstrip("/"), headers=headers, timeout=TIMEOUT_SECONDS
    )

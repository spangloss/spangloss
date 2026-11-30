"""Claude models as LLM-as-judge baselines, through the Anthropic SDK (extra: judge).

The key is the dedicated, spend-limited evals key in ~/.config/spangloss/evals.env
(judge.read_evals_key), passed explicitly so no environment variable or profile is
consulted. Error text from the API is never passed on.

Thinking can't be set the same way on all three models, so each runs with as little
hidden thinking as it allows, at effort low, in both variants:

- Opus 5.5: thinking can't be turned off; effort low still thinks a little.
  Reported as "effort low, some thinking".
- Sonnet 5.5: thinking off with between_tools.
- Haiku 5.5: thinking disabled.

Refusal fallbacks are left off: a fallback would answer with a different model.
"""

import logging
from dataclasses import dataclass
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
    VARIANTS,
    JudgeRefused,
    JudgeUnparseable,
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
    read_evals_key,
    system_prompt,
    timed_with_retries,
    user_message,
)
from spangloss.parse.record import ParsedToolCall

API_URL = "https://api.anthropic.com"
TIMEOUT_SECONDS = 120.0
MAX_TOKENS: dict[Variant, int] = {"a": 1024, "b": 2048}

# SDK request logs would include bodies at debug level; keep them out.
logging.getLogger("anthropic").setLevel(logging.WARNING)


@dataclass(frozen=True, slots=True)
class ClaudeSettings:
    prices: Prices  # first-party API, $/MTok (claude-api skill, cached 2026-10-06)
    thinking: dict[str, Any] | None  # None: omit the parameter
    effort: str
    note: str  # how the results table describes the setting


CLAUDE_MODELS: dict[str, ClaudeSettings] = {
    "claude-opus-5-5": ClaudeSettings(
        Prices(4.00, 20.00, cache_read=0.20, cache_write=5.00),
        None,
        "low",
        "effort low, some thinking",
    ),
    "claude-sonnet-5-5": ClaudeSettings(
        Prices(2.00, 10.00, cache_read=0.20, cache_write=2.50),
        {"type": "between_tools"},
        "low",
        "effort low, thinking off",
    ),
    # Haiku's price doubles above 100K prompt tokens; evidence is capped far below.
    "claude-haiku-5-5": ClaudeSettings(
        Prices(0.10, 0.50, cache_read=0.01, cache_write=0.125),
        {"type": "disabled"},
        "low",
        "effort low, thinking off",
    ),
}


class AnthropicJudge:
    def __init__(
        self,
        model: str,
        variant: Variant,
        client: Any,
        ledger: SpendLedger,
        log: RequestLog,
        screen: Screen,
    ) -> None:
        if model not in CLAUDE_MODELS:
            raise ValueError(f"no settings for {model}")
        if variant not in VARIANTS:
            raise ValueError(f"unknown variant {variant!r}")
        self.name = "judge-claude"
        self.model = f"{self.name}/{model}:{variant}"
        self.settings = CLAUDE_MODELS[model]
        self._model_id = model
        self._variant = variant
        self._client = client
        self._ledger = ledger
        self._log = log
        self._screen = screen
        self.tag: str | None = None  # the judge run sets this per call

    def screen(self, call: ParsedToolCall) -> str | None:
        return self._screen(call)

    def ask(
        self, evidence: dict[str, Any], questions: dict[str, QuestionSpec]
    ) -> AskResult:
        import anthropic

        qid, q = one_question(questions)
        system = system_prompt(q, self._variant)
        user = user_message(evidence)
        max_tokens = MAX_TOKENS[self._variant]
        prices = self.settings.prices
        reserve = prices.cost(estimate_input_tokens(system, user), max_tokens)
        self._ledger.reserve(reserve)
        params: dict[str, Any] = {
            "model": self._model_id,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "effort": self.settings.effort,
                "format": {
                    "type": "json_schema",
                    "schema": answer_schema(self._variant),
                },
            },
        }
        if self.settings.thinking is not None:
            params["thinking"] = self.settings.thinking
        record = RequestRecord(self.tag, self.model, self._variant, "error")
        try:
            response, latency, attempts = timed_with_retries(
                lambda: self._client.messages.create(**params), _retryable
            )
        except (
            anthropic.AuthenticationError,
            anthropic.PermissionDeniedError,
            anthropic.EnforcedSpendLimitReachedError,
            anthropic.PaymentRequiredError,
            anthropic.NotFoundError,
        ) as e:
            # The key, its spend limit or the model is wrong: no call can succeed.
            self._fail(record, reserve)
            raise BackendUnavailable(
                f"{self._model_id}: {type(e).__name__} from the API (check the evals"
                " key, its workspace spend limit and the model id)"
            ) from e
        except (anthropic.APIConnectionError, anthropic.APITimeoutError) as e:
            self._fail(record, reserve)
            raise BackendUnavailable(f"{self._model_id}: API not reachable") from e
        except anthropic.APIStatusError as e:
            self._fail(record, reserve)
            raise RequestRejected(
                f"{self._model_id} rejected the request ({e.status_code})"
            ) from e

        usage = response.usage
        cost = prices.cost(
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_input_tokens or 0,
            usage.cache_creation_input_tokens or 0,
        )
        self._ledger.record(self.model, cost, reserved=reserve)
        record.stop_reason = response.stop_reason
        details = getattr(response, "stop_details", None)
        record.stop_category = getattr(details, "category", None) if details else None
        record.input_tokens = usage.input_tokens
        record.output_tokens = usage.output_tokens
        record.cache_read_tokens = usage.cache_read_input_tokens
        record.usd = cost
        record.latency_s = latency
        record.attempts = attempts
        try:
            if response.stop_reason == "refusal":
                raise JudgeRefused(f"{self._model_id} declined to answer")
            text = next((b.text for b in response.content if b.type == "text"), None)
            if response.stop_reason == "max_tokens" or text is None:
                raise JudgeUnparseable(f"{self._model_id}: no complete answer")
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
        return AskResult({qid: distribution(parsed)}, usage.input_tokens)

    def describe(self) -> ModelInfo:
        return ModelInfo(
            self._model_id, {"note": self.settings.note}, (self._model_id,)
        )

    def _fail(self, record: RequestRecord, reserve: float) -> None:
        # Usage is unknown, so the reservation is kept as spend.
        self._ledger.record(self.model, reserve, reserved=reserve)
        record.usd = reserve
        self._log.write(record)


def _retryable(e: Exception) -> bool:
    import anthropic

    if isinstance(e, anthropic.APIConnectionError | anthropic.APITimeoutError):
        return True
    return isinstance(e, anthropic.APIStatusError) and (
        e.status_code == 429 or e.status_code >= 500
    )


def anthropic_client(key_file: Path | None = None) -> Any:
    import anthropic

    key = read_evals_key() if key_file is None else read_evals_key(key_file)
    return anthropic.Anthropic(
        api_key=key, base_url=API_URL, max_retries=0, timeout=TIMEOUT_SECONDS
    )

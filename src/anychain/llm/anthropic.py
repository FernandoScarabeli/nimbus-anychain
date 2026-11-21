"""Claude through the official Anthropic SDK."""

from __future__ import annotations

import time
from typing import Literal

import anthropic
from anthropic.types.beta import (
    BetaAssistantMessageParam,
    BetaOutputConfigParam,
    BetaUserMessageParam,
)

from anychain.llm.base import Completion, LLMError, Message

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        effort: Effort = "medium",
        timeout_seconds: float = 120.0,
    ) -> None:
        self.model = model
        self._effort = effort
        # api_key=None lets the SDK resolve ANTHROPIC_API_KEY or a stored `ant auth` profile.
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout_seconds)

    def complete(self, system: str, messages: list[Message]) -> Completion:
        turns: list[BetaUserMessageParam | BetaAssistantMessageParam] = [
            BetaUserMessageParam(role="user", content=m.content)
            if m.role == "user"
            else BetaAssistantMessageParam(role="assistant", content=m.content)
            for m in messages
        ]
        output_config: BetaOutputConfigParam = {"effort": self._effort}
        started = time.perf_counter()
        try:
            # Server-side fallback: if a safety classifier declines, the API reruns the request
            # on a fallback model chosen by refusal category inside the same call.
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=turns,
                output_config=output_config,
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as exc:
            raise LLMError("Anthropic rejected the credentials (check ANTHROPIC_API_KEY)") from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Anthropic rate limit reached; retry later") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError(f"cannot reach the Anthropic API: {exc}") from exc

        if response.stop_reason == "refusal":
            raise LLMError("the model declined to answer this request")
        text = "".join(block.text for block in response.content if block.type == "text").strip()
        if not text:
            raise LLMError(f"model {self.model} returned an empty answer")
        notes = []
        if response.stop_reason == "max_tokens":
            notes.append("answer truncated at the output token limit")
        if response.model != self.model:
            notes.append(f"served by fallback model {response.model}")
        return Completion(
            text=text,
            provider=self.provider,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            notes=notes,
        )

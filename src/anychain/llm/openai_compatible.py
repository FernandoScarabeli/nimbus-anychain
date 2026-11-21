"""Any OpenAI-compatible chat completions endpoint (OpenAI, Groq, OpenRouter, vLLM, ...)."""

from __future__ import annotations

import time

from anychain.errors import UpstreamError
from anychain.http import HttpClient
from anychain.llm.base import Completion, LLMError, Message


class OpenAICompatibleClient:
    provider = "openai"

    def __init__(
        self,
        http: HttpClient,
        model: str,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        temperature: float = 0.2,
    ) -> None:
        self.model = model
        self._http = http
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._temperature = temperature

    def complete(self, system: str, messages: list[Message]) -> Completion:
        payload = {
            "model": self.model,
            "temperature": self._temperature,
            "messages": [{"role": "system", "content": system}]
            + [{"role": m.role, "content": m.content} for m in messages],
        }
        started = time.perf_counter()
        try:
            data = self._http.post_json("llm", self._url, payload, headers=self._headers)
        except UpstreamError as exc:
            raise LLMError(f"chat completion failed: {exc}") from exc
        choices = data.get("choices") or []
        text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
        if not text:
            raise LLMError(f"model {self.model} returned an empty answer")
        usage = data.get("usage") or {}
        return Completion(
            text=text,
            provider=self.provider,
            model=data.get("model", self.model),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )

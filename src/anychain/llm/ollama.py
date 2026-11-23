"""Local models through Ollama's native chat API (the default provider)."""

from __future__ import annotations

import re
import time

from anychain.errors import UpstreamError
from anychain.http import HttpClient, public_url
from anychain.llm.base import Completion, LLMError, Message

# Reasoning models such as qwen3 may emit their chain of thought inline.
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)


class OllamaClient:
    provider = "ollama"

    def __init__(
        self,
        http: HttpClient,
        model: str = "qwen3:14b",
        base_url: str = "http://localhost:11434",
        temperature: float = 0.2,
        context_tokens: int = 16384,
    ) -> None:
        self.model = model
        self._http = http
        self._url = f"{base_url.rstrip('/')}/api/chat"
        self._options = {"temperature": temperature, "num_ctx": context_tokens}

    def complete(self, system: str, messages: list[Message]) -> Completion:
        payload = {
            "model": self.model,
            "stream": False,
            "think": False,  # the facts are already worked out; we want a direct answer
            "options": self._options,
            "messages": [{"role": "system", "content": system}]
            + [{"role": m.role, "content": m.content} for m in messages],
        }
        started = time.perf_counter()
        try:
            data = self._http.post_json("llm", self._url, payload)
        except UpstreamError as exc:
            raise LLMError(
                f"Ollama is not reachable at {public_url(self._url)} ({exc}). Start it with "
                "'sudo systemctl start ollama' and pull the model with "
                f"'ollama pull {self.model}'."
            ) from exc
        text = _THINK_BLOCK.sub("", (data.get("message") or {}).get("content") or "").strip()
        if not text:
            raise LLMError(f"Ollama model {self.model} returned an empty answer")
        return Completion(
            text=text,
            provider=self.provider,
            model=self.model,
            input_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )

"""Build the configured LLM client from environment variables.

LLM_PROVIDER   ollama (default) | anthropic | openai
LLM_MODEL      model name; each provider has a sensible default
LLM_BASE_URL   override the endpoint (Ollama host, Groq/OpenRouter/vLLM URL)
LLM_TIMEOUT_SECONDS  request timeout (local models can be slow on long prompts)
ANTHROPIC_API_KEY / OPENAI_API_KEY  credentials for the hosted providers
"""

from __future__ import annotations

import os

from anychain.config import ConfigError
from anychain.http import HttpClient
from anychain.llm.base import LLMClient

DEFAULT_TIMEOUT_SECONDS = 300.0


def llm_from_env(env: dict[str, str] | None = None) -> LLMClient:
    env = dict(os.environ) if env is None else env
    provider = (env.get("LLM_PROVIDER") or "ollama").strip().lower()
    model = env.get("LLM_MODEL") or None
    base_url = env.get("LLM_BASE_URL") or None
    timeout = float(env.get("LLM_TIMEOUT_SECONDS") or DEFAULT_TIMEOUT_SECONDS)

    if provider == "ollama":
        from anychain.llm.ollama import OllamaClient

        http = HttpClient(timeout_seconds=timeout, max_retries=1)
        return OllamaClient(
            http, model=model or "qwen3:14b", base_url=base_url or "http://localhost:11434"
        )
    if provider == "anthropic":
        from anychain.llm.anthropic import DEFAULT_MODEL, AnthropicClient

        return AnthropicClient(
            model=model or DEFAULT_MODEL,
            api_key=env.get("ANTHROPIC_API_KEY") or None,
            timeout_seconds=timeout,
        )
    if provider == "openai":
        from anychain.llm.openai_compatible import OpenAICompatibleClient

        api_key = env.get("OPENAI_API_KEY")
        if not api_key:
            raise ConfigError("LLM_PROVIDER=openai needs OPENAI_API_KEY")
        http = HttpClient(timeout_seconds=timeout, max_retries=2)
        return OpenAICompatibleClient(
            http,
            model=model or "gpt-4o-mini",
            api_key=api_key,
            base_url=base_url or "https://api.openai.com/v1",
        )
    raise ConfigError(f"unknown LLM_PROVIDER {provider!r} (use ollama, anthropic or openai)")

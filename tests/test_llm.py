import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from anychain.config import ConfigError
from anychain.http import HttpClient
from anychain.llm.anthropic import AnthropicClient
from anychain.llm.base import LLMError, Message
from anychain.llm.factory import llm_from_env
from anychain.llm.ollama import OllamaClient
from anychain.llm.openai_compatible import OpenAICompatibleClient


def http_answering(payload: dict[str, Any], seen: list[dict[str, Any]]) -> HttpClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(200, json=payload)

    return HttpClient(transport=httpx.MockTransport(handler), max_retries=0)


def test_ollama_sends_system_and_strips_thinking() -> None:
    seen: list[dict[str, Any]] = []
    http = http_answering(
        {
            "message": {"content": "<think>hmm</think>\nIt is a transfer [S1]."},
            "prompt_eval_count": 10,
            "eval_count": 5,
        },
        seen,
    )
    completion = OllamaClient(http).complete("rules", [Message("user", "hi")])
    assert completion.text == "It is a transfer [S1]."
    assert (completion.input_tokens, completion.output_tokens) == (10, 5)
    body = seen[0]["body"]
    assert body["model"] == "qwen3:14b" and body["stream"] is False
    assert body["messages"][0] == {"role": "system", "content": "rules"}


def test_ollama_unreachable_explains_how_to_start_it() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = OllamaClient(HttpClient(transport=httpx.MockTransport(handler), max_retries=0))
    with pytest.raises(LLMError, match="systemctl start ollama"):
        client.complete("rules", [Message("user", "hi")])


def test_openai_compatible_uses_bearer_and_parses_usage() -> None:
    seen: list[dict[str, Any]] = []
    http = http_answering(
        {
            "model": "m",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        },
        seen,
    )
    client = OpenAICompatibleClient(
        http, model="m", api_key="k", base_url="https://api.groq.test/v1"
    )
    completion = client.complete("rules", [Message("user", "hi")])
    assert completion.text == "ok" and completion.input_tokens == 3
    assert seen[0]["url"] == "https://api.groq.test/v1/chat/completions"
    assert seen[0]["headers"]["authorization"] == "Bearer k"


def test_empty_answers_are_errors() -> None:
    http = http_answering({"choices": []}, [])
    with pytest.raises(LLMError, match="empty"):
        OpenAICompatibleClient(http, model="m", api_key="k").complete("s", [Message("user", "q")])


def fake_anthropic_response(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "stop_reason": "end_turn",
        "model": "claude-opus-5-5",
        "content": [
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="Done [S1]."),
        ],
        "usage": SimpleNamespace(input_tokens=100, output_tokens=20),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_anthropic_client_reads_text_and_flags_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AnthropicClient(api_key="test")
    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return fake_anthropic_response(model="claude-opus-4-8")

    monkeypatch.setattr(client._client.beta.messages, "create", create)
    completion = client.complete("rules", [Message("user", "hi")])
    assert completion.text == "Done [S1]."
    assert completion.notes == ["served by fallback model claude-opus-4-8"]
    assert calls[0]["model"] == "claude-opus-5-5"
    assert calls[0]["fallbacks"] == "default"
    assert calls[0]["system"] == "rules"


def test_anthropic_refusal_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AnthropicClient(api_key="test")
    monkeypatch.setattr(
        client._client.beta.messages,
        "create",
        lambda **_: fake_anthropic_response(stop_reason="refusal"),
    )
    with pytest.raises(LLMError, match="declined"):
        client.complete("rules", [Message("user", "hi")])


def test_factory_selects_provider_from_env() -> None:
    assert llm_from_env({}).provider == "ollama"
    assert llm_from_env({"LLM_PROVIDER": "ollama", "LLM_MODEL": "llama3.1"}).model == "llama3.1"
    assert (
        llm_from_env({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "x"}).model
        == "claude-opus-5-5"
    )
    openai = llm_from_env(
        {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "x", "LLM_MODEL": "llama-3.3-70b"}
    )
    assert openai.provider == "openai"
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        llm_from_env({"LLM_PROVIDER": "openai"})
    with pytest.raises(ConfigError, match="unknown LLM_PROVIDER"):
        llm_from_env({"LLM_PROVIDER": "gemini"})

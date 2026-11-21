"""Provider-neutral LLM interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

from anychain.errors import AnychainError

Role = Literal["user", "assistant"]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True)
class Completion:
    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float | None = None
    notes: list[str] = field(default_factory=list)


class LLMError(AnychainError):
    """The LLM provider failed, refused, or returned nothing usable."""


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(self, system: str, messages: list[Message]) -> Completion:
        """One chat completion. Raises LLMError on failure."""
        ...

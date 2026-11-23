"""Structured, verifiable facts about one transaction.

This is the contract between the deterministic data layer and the AI layer: the LLM receives
exactly this (serialized) and nothing else about the chain. Every fact points to the sources it
came from, and everything that could not be established is listed as a gap.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from anychain.abi.decoder import AbiOrigin, DecodedRevert, json_safe


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class SourceKind(StrEnum):
    EXPLORER = "explorer"
    RPC = "rpc"
    ABI = "abi"
    REPOSITORY = "repository"


class Source(_Model):
    id: str  # "S1", "S2", ... referenced by facts and by the LLM's citations
    kind: SourceKind
    title: str
    url: str
    # Code found by text or selector match only, not confirmed to be what executed.
    candidate: bool = False


class Gap(_Model):
    """Something the assistant could not establish, and what would be needed to do it."""

    topic: str
    detail: str


class Amount(_Model):
    raw: int  # serialized to JSON as a decimal string: uint256 does not fit a JS number
    decimals: int | None
    symbol: str | None
    formatted: str

    @field_serializer("raw", when_used="json")
    def _raw_as_text(self, raw: int) -> str:
        return str(raw)


class Party(_Model):
    address: str
    label: str | None = None
    is_contract: bool | None = None
    verified: bool | None = None
    implementation: str | None = None
    implementation_label: str | None = None
    third_party_tags: list[str] = Field(default_factory=list)
    flagged_as_scam: bool = False
    note: str | None = None


class TxKind(StrEnum):
    NATIVE_TRANSFER = "native_transfer"
    CONTRACT_CALL = "contract_call"
    CONTRACT_CREATION = "contract_creation"


class ValueOutcome(StrEnum):
    """What happened to the native value attached to the transaction (``value``)."""

    NONE = "none"  # no value attached
    TRANSFERRED = "transferred"  # the transaction succeeded, so the value moved
    RETURNED = "returned"  # the transaction reverted: the value stayed with the sender
    NOT_SETTLED = "not_settled"  # still pending: nothing has moved yet


class CallFacts(_Model):
    contract: str
    function: str | None = None
    signature: str | None = None
    selector: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    decoded_with: AbiOrigin | None = None
    sources: list[str] = Field(default_factory=list)

    @field_serializer("arguments", when_used="json")
    def _safe_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {name: json_safe(value) for name, value in arguments.items()}


class Transfer(_Model):
    standard: str  # "native", "ERC-20", "ERC-721", "ERC-1155"
    token: str | None = None  # contract address; None for the native currency
    token_label: str | None = None
    sender: str
    recipient: str
    amount: Amount | None = None
    token_id: int | None = None  # serialized to JSON as a decimal string (uint256)
    via: str  # "transaction value", "internal call", "event log #N"
    sources: list[str] = Field(default_factory=list)

    @field_serializer("token_id", when_used="json")
    def _token_id_as_text(self, token_id: int | None) -> str | None:
        return None if token_id is None else str(token_id)


class EventFacts(_Model):
    log_index: int
    contract: str
    contract_label: str | None = None
    name: str | None = None
    signature: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    indexed: list[str] = Field(default_factory=list)
    decoded_with: AbiOrigin | None = None
    raw_topics: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)

    @field_serializer("arguments", when_used="json")
    def _safe_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {name: json_safe(value) for name, value in arguments.items()}


class InternalCallFacts(_Model):
    type: str
    sender: str
    to: str | None
    value: int
    success: bool
    error: str | None = None


class FailureFacts(_Model):
    explorer_result: str | None = None
    revert: DecodedRevert | None = None
    revert_source: str | None = None  # how the revert payload was obtained
    out_of_gas: bool = False
    failed_internal_calls: list[InternalCallFacts] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


class RelatedTxFacts(_Model):
    """A transaction from the same sender close to this one (by nonce)."""

    hash: str
    nonce: int | None
    position: str  # "before" or "after"
    status: str
    method: str | None
    to: str | None
    to_label: str | None = None
    same_method: bool  # same contract and method as the analyzed transaction
    # Whether the arguments match too, ignoring the ones a retry usually adjusts (deadline,
    # minimum/maximum amounts). None: not compared (calldata missing or not decodable).
    same_arguments: bool | None = None
    differing_arguments: list[str] = Field(default_factory=list)
    seconds_apart: int | None = None
    fee: Amount | None = None
    sources: list[str] = Field(default_factory=list)


class TransactionFacts(_Model):
    network: str
    chain_id: int
    hash: str
    status: str
    kind: TxKind
    block_number: int | None
    timestamp: datetime | None
    sender: Party
    target: Party | None
    created_contract: str | None = None
    value: Amount  # native value attached to the transaction (proposed, see value_outcome)
    value_outcome: ValueOutcome = ValueOutcome.NONE
    fee: Amount | None
    # True when the fee shown lacks a component (an L1 data fee, ...): see the "fee" gap.
    fee_partial: bool = False
    gas_used: int | None
    gas_limit: int | None
    gas_price_gwei: str | None
    base_fee_gwei: str | None = None
    priority_fee_gwei: str | None = None  # what was actually paid above the base fee
    nonce: int | None
    call: CallFacts | None = None
    transfers: list[Transfer] = Field(default_factory=list)  # only movements that took effect
    events: list[EventFacts] = Field(default_factory=list)
    internal_call_count: int | None = None
    failure: FailureFacts | None = None
    related: list[RelatedTxFacts] = Field(default_factory=list)
    gaps: list[Gap] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)

    def source(self, source_id: str) -> Source | None:
        return next((source for source in self.sources if source.id == source_id), None)


def format_amount(raw: int, decimals: int | None, symbol: str | None) -> Amount:
    if decimals is None:
        text = f"{raw} base units" + (f" of {symbol}" if symbol else "")
    else:
        text = format_units(raw, decimals)
        text = f"{text} {symbol}" if symbol else text
    return Amount(raw=raw, decimals=decimals, symbol=symbol, formatted=text)


def format_units(raw: int, decimals: int, grouping: bool = True) -> str:
    """Exact decimal text for an integer amount of base units (no float/Decimal rounding).

    EVM amounts are uint256 (up to 78 digits), beyond the 28-digit default precision of
    ``decimal``; integer arithmetic keeps every digit.
    """
    sign = "-" if raw < 0 else ""
    whole, fraction = divmod(abs(raw), 10**decimals)
    text = f"{whole:,}" if grouping else str(whole)
    digits = str(fraction).rjust(decimals, "0").rstrip("0") if decimals else ""
    return f"{sign}{text}.{digits}" if digits else f"{sign}{text}"


class SourceRegistry:
    """Assigns stable ids (S1, S2, ...) to sources, deduplicated by URL."""

    def __init__(self) -> None:
        self._sources: dict[str, Source] = {}

    def add(self, kind: SourceKind, title: str, url: str) -> str:
        if url not in self._sources:
            self._sources[url] = Source(
                id=f"S{len(self._sources) + 1}", kind=kind, title=title, url=url
            )
        return self._sources[url].id

    def all(self) -> list[Source]:
        return list(self._sources.values())

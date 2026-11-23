"""Raw on-chain data, normalized and independent of where it was fetched from.

Both the explorer and the RPC client produce these models, so the layers above never deal
with Blockscout- or node-specific JSON. Addresses and hex strings are lowercase; amounts are
integers in the smallest unit (wei, token base units).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class Page[T](list[T]):
    """A list read from a paginated endpoint; ``truncated`` when pages were left unread."""

    def __init__(self, items: list[T] | None = None, *, truncated: bool = False) -> None:
        super().__init__(items or [])
        self.truncated = truncated


class TxStatus(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    PENDING = "pending"


class Implementation(_Model):
    address: str
    name: str | None = None


class AddressInfo(_Model):
    """What the explorer knows about an address. Tags are third-party labels, not chain data."""

    address: str
    name: str | None = None
    is_contract: bool | None = None
    is_verified: bool | None = None
    proxy_type: str | None = None
    implementations: list[Implementation] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    is_scam: bool = False


class Transaction(_Model):
    hash: str
    status: TxStatus
    block_number: int | None = None
    timestamp: datetime | None = None
    sender: str
    to: str | None = None
    created_contract: str | None = None
    value: int = 0
    input: str = "0x"
    nonce: int | None = None
    gas_limit: int | None = None
    gas_used: int | None = None
    gas_price: int | None = None
    fee: int | None = None
    type: int | None = None
    base_fee: int | None = None  # block base fee (EIP-1559), when the source reports it
    max_fee: int | None = None
    max_priority_fee: int | None = None
    # Set when the fee was paid in a token instead of the native currency (e.g. Celo).
    fee_token_symbol: str | None = None
    fee_token_decimals: int | None = None
    # Fee currency contract when only its address is known (Celo, read from the RPC node).
    fee_token_address: str | None = None
    # Why ``fee`` may be lower than what was actually charged (a component it lacks).
    fee_incomplete: str | None = None


class RelatedTransaction(_Model):
    """Another transaction from the same sender, as listed by the explorer."""

    hash: str
    nonce: int | None
    block_number: int | None
    timestamp: datetime | None
    status: TxStatus
    method: str | None
    to: str | None
    to_label: str | None = None
    fee: int | None = None
    # Token the fee was paid in, on chains with fee abstraction (Celo); None = native.
    fee_token_symbol: str | None = None
    fee_token_decimals: int | None = None
    fee_token_unknown: bool = False  # paid in a token the listing does not name
    input: str | None = None  # calldata, when the listing includes it


class Log(_Model):
    address: str
    topics: list[str]
    data: str = "0x"
    index: int


class InternalCall(_Model):
    type: str
    sender: str
    to: str | None = None
    value: int = 0
    success: bool = True
    error: str | None = None
    index: int = 0


class RevertInfo(_Model):
    """Revert payload as reported by the explorer: raw bytes, a decoded call, or both."""

    raw: str | None = None
    signature: str | None = None
    selector: str | None = None
    params: list[dict[str, Any]] = Field(default_factory=list)


class ExplorerTransaction(_Model):
    """A transaction plus the explorer-only context around it."""

    tx: Transaction
    sender: AddressInfo
    target: AddressInfo | None = None
    revert: RevertInfo | None = None
    result: str | None = None
    method: str | None = None  # method name as the explorer labels it


class ContractInfo(_Model):
    address: str
    name: str | None = None
    is_verified: bool = False
    abi: list[dict[str, Any]] | None = None
    proxy_type: str | None = None
    implementations: list[Implementation] = Field(default_factory=list)
    file_path: str | None = None
    compiler_version: str | None = None
    language: str | None = None
    # Verified source files (path -> text), used to tell whether repository code is what ran.
    sources: dict[str, str] = Field(default_factory=dict, repr=False)


class TokenInfo(_Model):
    address: str
    name: str | None = None
    symbol: str | None = None
    decimals: int | None = None
    type: str | None = None  # "ERC-20", "ERC-721", "ERC-1155"

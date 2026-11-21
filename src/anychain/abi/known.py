"""ABI fragments that are standard across EVM chains.

They let the decoder recognize token events and revert payloads even when a contract is not
verified anywhere. Results decoded with them are labeled as such, never as the contract's ABI.
"""

from __future__ import annotations

from typing import Any


def _param(name: str, kind: str, indexed: bool | None = None) -> dict[str, Any]:
    param: dict[str, Any] = {"name": name, "type": kind}
    if indexed is not None:
        param["indexed"] = indexed
    return param


def _event(name: str, *inputs: dict[str, Any]) -> dict[str, Any]:
    return {"type": "event", "name": name, "anonymous": False, "inputs": list(inputs)}


def _function(name: str, *inputs: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "name": name, "inputs": list(inputs), "outputs": []}


STANDARD_ABI: list[dict[str, Any]] = [
    # ERC-20: value is not indexed (3 topics). ERC-721: tokenId is indexed (4 topics).
    _event(
        "Transfer",
        _param("from", "address", True),
        _param("to", "address", True),
        _param("value", "uint256", False),
    ),
    _event(
        "Transfer",
        _param("from", "address", True),
        _param("to", "address", True),
        _param("tokenId", "uint256", True),
    ),
    _event(
        "Approval",
        _param("owner", "address", True),
        _param("spender", "address", True),
        _param("value", "uint256", False),
    ),
    _event(
        "Approval",
        _param("owner", "address", True),
        _param("approved", "address", True),
        _param("tokenId", "uint256", True),
    ),
    _event(
        "ApprovalForAll",
        _param("owner", "address", True),
        _param("operator", "address", True),
        _param("approved", "bool", False),
    ),
    _event(
        "TransferSingle",
        _param("operator", "address", True),
        _param("from", "address", True),
        _param("to", "address", True),
        _param("id", "uint256", False),
        _param("value", "uint256", False),
    ),
    _event(
        "TransferBatch",
        _param("operator", "address", True),
        _param("from", "address", True),
        _param("to", "address", True),
        _param("ids", "uint256[]", False),
        _param("values", "uint256[]", False),
    ),
    # Wrapped native token (WETH9 and its clones).
    _event("Deposit", _param("dst", "address", True), _param("wad", "uint256", False)),
    _event("Withdrawal", _param("src", "address", True), _param("wad", "uint256", False)),
    # Common token entry points, useful when the token itself is unverified.
    _function("transfer", _param("to", "address"), _param("value", "uint256")),
    _function(
        "transferFrom",
        _param("from", "address"),
        _param("to", "address"),
        _param("value", "uint256"),
    ),
    _function("approve", _param("spender", "address"), _param("value", "uint256")),
    # Built-in Solidity revert payloads.
    {"type": "error", "name": "Error", "inputs": [_param("message", "string")]},
    {"type": "error", "name": "Panic", "inputs": [_param("code", "uint256")]},
]

# Selectors for the eth_call reads used to describe tokens.
ERC20_SYMBOL = "0x95d89b41"
ERC20_DECIMALS = "0x313ce567"
ERC20_NAME = "0x06fdde03"

# Solidity >= 0.8 panic codes, from the language documentation.
PANIC_CODES: dict[int, str] = {
    0x00: "generic compiler-inserted panic",
    0x01: "assert() condition was false",
    0x11: "arithmetic overflow or underflow",
    0x12: "division or modulo by zero",
    0x21: "conversion to an invalid enum value",
    0x22: "access to an incorrectly encoded storage byte array",
    0x31: "pop() on an empty array",
    0x32: "array index out of bounds",
    0x41: "out of memory (too much memory allocated or array too large)",
    0x51: "call to a zero-initialized internal function variable",
}

"""Canonical ABI signatures, function selectors and event topics."""

from __future__ import annotations

from typing import Any

from eth_hash.auto import keccak


def keccak_hex(text: str) -> str:
    return "0x" + keccak(text.encode()).hex()


def canonical_type(param: dict[str, Any]) -> str:
    """ABI type as it appears in a signature; tuples are expanded recursively.

    ``{"type": "tuple[]", "components": [{"type": "uint256"}, ...]}`` -> ``(uint256,...)[]``
    """
    kind: str = param["type"]
    if not kind.startswith("tuple"):
        return kind
    inner = ",".join(canonical_type(component) for component in param.get("components", []))
    return f"({inner}){kind.removeprefix('tuple')}"


def signature(entry: dict[str, Any]) -> str:
    """``name(type1,type2)`` for a function, event or error ABI entry."""
    types = ",".join(canonical_type(param) for param in entry.get("inputs", []))
    return f"{entry['name']}({types})"


def selector(sig: str) -> str:
    """First 4 bytes of keccak256(signature): identifies functions and custom errors."""
    return keccak_hex(sig)[:10]


def event_topic(sig: str) -> str:
    """Full keccak256(signature): topic0 of a non-anonymous event log."""
    return keccak_hex(sig)

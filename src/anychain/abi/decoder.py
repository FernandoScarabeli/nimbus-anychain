"""Decode calldata, event logs and revert payloads with an ABI.

Every decoded item carries the provenance of the ABI entry that decoded it, so the layers above
can cite where the interpretation came from (explorer-verified ABI, a repository file, or the
built-in standard fragments).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from eth_abi.abi import decode as abi_decode
from eth_abi.exceptions import DecodingError
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from anychain.abi.known import PANIC_CODES, STANDARD_ABI
from anychain.abi.signatures import canonical_type, event_topic, selector, signature
from anychain.models import Log

ERROR_STRING_SELECTOR = "0x08c379a0"
PANIC_SELECTOR = "0x4e487b71"
_DYNAMIC_INDEXED = ("string", "bytes", "tuple")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class AbiOrigin(StrEnum):
    EXPLORER = "explorer"
    REPOSITORY = "repository"
    STANDARD = "standard"


class AbiProvenance(_Model):
    origin: AbiOrigin
    contract_address: str | None = None
    contract_name: str | None = None
    url: str | None = None
    detail: str | None = None


STANDARD_PROVENANCE = AbiProvenance(
    origin=AbiOrigin.STANDARD, detail="standard ERC-20/721/1155, WETH and Solidity error ABI"
)


# Largest integer a JavaScript number (IEEE 754 double) represents exactly.
MAX_SAFE_INTEGER = 2**53 - 1


def json_safe(value: Any) -> Any:
    """Integers beyond 2^53 as decimal strings, so browsers do not round uint256 values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and abs(value) > MAX_SAFE_INTEGER:
        return str(value)
    if isinstance(value, list | tuple):
        return [json_safe(item) for item in value]
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    return value


class DecodedParam(_Model):
    name: str
    type: str
    value: Any
    indexed: bool = False

    @field_serializer("value", when_used="json")
    def _safe_value(self, value: Any) -> Any:
        return json_safe(value)


class DecodedCall(_Model):
    name: str
    signature: str
    selector: str
    params: list[DecodedParam]
    provenance: AbiProvenance


class DecodedEvent(_Model):
    name: str
    signature: str
    address: str
    log_index: int
    params: list[DecodedParam]
    provenance: AbiProvenance

    def arg(self, name: str) -> Any:
        return next((param.value for param in self.params if param.name == name), None)


class RevertKind(StrEnum):
    ERROR_STRING = "error_string"  # require(cond, "message") / revert("message")
    PANIC = "panic"  # assert, overflow, division by zero, ...
    CUSTOM_ERROR = "custom_error"  # revert SomeError(args)
    UNKNOWN_SELECTOR = "unknown_selector"  # custom error whose ABI we do not have
    EMPTY = "empty"  # revert() / require(cond) without message, or out of gas


class DecodedRevert(_Model):
    kind: RevertKind
    raw: str
    name: str | None = None
    signature: str | None = None
    selector: str | None = None
    message: str | None = None
    panic_code: int | None = None
    params: list[DecodedParam] = Field(default_factory=list)
    provenance: AbiProvenance | None = None


class AbiIndex:
    """Lookup tables from selectors/topics to ABI entries. The first entry added wins."""

    def __init__(self) -> None:
        self.functions: dict[str, tuple[dict[str, Any], AbiProvenance]] = {}
        self.errors: dict[str, tuple[dict[str, Any], AbiProvenance]] = {}
        # (topic0, number of indexed params) -> entry; tells ERC-20 and ERC-721 Transfer apart.
        self.events: dict[tuple[str, int], tuple[dict[str, Any], AbiProvenance]] = {}

    @classmethod
    def standard(cls) -> AbiIndex:
        return cls().add(STANDARD_ABI, STANDARD_PROVENANCE)

    def add(self, abi: list[dict[str, Any]], provenance: AbiProvenance) -> AbiIndex:
        for entry in abi:
            kind = entry.get("type", "function")
            if kind not in ("function", "event", "error") or "name" not in entry:
                continue
            sig = signature(entry)
            if kind == "function":
                self.functions.setdefault(selector(sig), (entry, provenance))
            elif kind == "error":
                self.errors.setdefault(selector(sig), (entry, provenance))
            elif not entry.get("anonymous"):
                indexed = sum(1 for param in entry.get("inputs", []) if param.get("indexed"))
                self.events.setdefault((event_topic(sig), indexed), (entry, provenance))
        return self

    def merge(self, other: AbiIndex) -> AbiIndex:
        """Add every entry of ``other`` that this index does not have yet."""
        for key, value in other.functions.items():
            self.functions.setdefault(key, value)
        for key, value in other.errors.items():
            self.errors.setdefault(key, value)
        for event_key, value in other.events.items():
            self.events.setdefault(event_key, value)
        return self

    def __len__(self) -> int:
        return len(self.functions) + len(self.errors) + len(self.events)


def decode_call(index: AbiIndex, data: str) -> DecodedCall | None:
    if len(data) < 10:
        return None
    found = index.functions.get(data[:10])
    if found is None:
        return None
    entry, provenance = found
    params = _decode_params(entry.get("inputs", []), _bytes(data[10:]))
    if params is None:
        return None
    sig = signature(entry)
    return DecodedCall(
        name=entry["name"], signature=sig, selector=data[:10], params=params, provenance=provenance
    )


def decode_log(index: AbiIndex, log: Log) -> DecodedEvent | None:
    if not log.topics:
        return None
    found = index.events.get((log.topics[0], len(log.topics) - 1))
    if found is None:
        return None
    entry, provenance = found
    inputs = entry.get("inputs", [])
    data_inputs = [param for param in inputs if not param.get("indexed")]

    data_values = _decode_params(data_inputs, _bytes(log.data))
    if data_values is None:
        return None
    data_iter = iter(data_values)
    topic_iter = iter(log.topics[1:])
    params: list[DecodedParam] = []
    for param in inputs:
        if param.get("indexed"):
            params.append(_decode_topic(param, next(topic_iter)))
        else:
            params.append(next(data_iter))
    return DecodedEvent(
        name=entry["name"],
        signature=signature(entry),
        address=log.address,
        log_index=log.index,
        params=params,
        provenance=provenance,
    )


def decode_revert(index: AbiIndex, data: str | None) -> DecodedRevert:
    raw = (data or "0x").lower()
    if len(raw) < 10:
        return DecodedRevert(kind=RevertKind.EMPTY, raw=raw)
    sel, payload = raw[:10], _bytes(raw[10:])
    if sel == ERROR_STRING_SELECTOR:
        message = _safe_decode(["string"], payload)
        if message is not None:
            return DecodedRevert(
                kind=RevertKind.ERROR_STRING,
                raw=raw,
                name="Error",
                signature="Error(string)",
                selector=sel,
                message=message[0],
                provenance=STANDARD_PROVENANCE,
            )
    if sel == PANIC_SELECTOR:
        code = _safe_decode(["uint256"], payload)
        if code is not None:
            return DecodedRevert(
                kind=RevertKind.PANIC,
                raw=raw,
                name="Panic",
                signature="Panic(uint256)",
                selector=sel,
                panic_code=code[0],
                message=PANIC_CODES.get(code[0], "unknown panic code"),
                provenance=STANDARD_PROVENANCE,
            )
    found = index.errors.get(sel)
    if found is not None:
        entry, provenance = found
        params = _decode_params(entry.get("inputs", []), payload)
        if params is not None:
            return DecodedRevert(
                kind=RevertKind.CUSTOM_ERROR,
                raw=raw,
                name=entry["name"],
                signature=signature(entry),
                selector=sel,
                params=params,
                provenance=provenance,
            )
    return DecodedRevert(kind=RevertKind.UNKNOWN_SELECTOR, raw=raw, selector=sel)


def _decode_params(inputs: list[dict[str, Any]], payload: bytes) -> list[DecodedParam] | None:
    types = [canonical_type(param) for param in inputs]
    values = _safe_decode(types, payload)
    if values is None:
        return None
    return [
        DecodedParam(
            name=param.get("name") or f"arg{position}",
            type=types[position],
            value=to_jsonable(param, value),
        )
        for position, (param, value) in enumerate(zip(inputs, values, strict=True))
    ]


def _decode_topic(param: dict[str, Any], topic: str) -> DecodedParam:
    kind = canonical_type(param)
    name = param.get("name") or "arg"
    if kind.startswith(_DYNAMIC_INDEXED) or kind.startswith("(") or kind.endswith("]"):
        # Indexed dynamic values are stored as their keccak hash; the original is unrecoverable.
        return DecodedParam(name=name, type=kind, value=topic, indexed=True)
    values = _safe_decode([kind], _bytes(topic[2:]))
    value = to_jsonable(param, values[0]) if values else topic
    return DecodedParam(name=name, type=kind, value=value, indexed=True)


def _safe_decode(types: list[str], payload: bytes) -> tuple[Any, ...] | None:
    try:
        return tuple(abi_decode(types, payload))
    except (DecodingError, ValueError, OverflowError):
        return None


def to_jsonable(param: dict[str, Any], value: Any) -> Any:
    """Convert eth-abi output into JSON-friendly values, naming tuple fields when known."""
    kind: str = param.get("type", "")
    if kind.endswith("]"):
        element = {**param, "type": kind[: kind.rindex("[")]}
        return [to_jsonable(element, item) for item in value]
    if kind == "tuple":
        components = param.get("components", [])
        return {
            component.get("name") or f"field{position}": to_jsonable(component, item)
            for position, (component, item) in enumerate(zip(components, value, strict=False))
        }
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if kind == "address" and isinstance(value, str):
        return value.lower()
    return value


def _bytes(hex_data: str) -> bytes:
    return bytes.fromhex(hex_data.removeprefix("0x"))

"""Recorded HTTP responses ("cassettes") for offline, deterministic tests.

Tests run against JSON cassettes in ``tests/cassettes``. To refresh them against the live
explorer and RPC node, run ``ANYCHAIN_RECORD=1 uv run pytest``: requests then go to the real
services and every response is merged into the cassette of the test case.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from anychain.config import NetworkConfig, load_network_config
from anychain.http import HttpClient

CASSETTES = Path(__file__).parent / "cassettes"
CONFIG_DIR = Path(__file__).parent.parent / "config"
RECORDING = os.environ.get("ANYCHAIN_RECORD") == "1"

# Explorer fields the code never reads; dropped so cassettes stay small and stable.
TRIMMED_KEYS = {
    "source_code",
    "additional_sources",
    "deployed_bytecode",
    "creation_bytecode",
    "compiler_settings",
    "constructor_args",
    "decoded_constructor_args",
    "external_libraries",
    # Volatile values that change on every recording and are never read.
    "confirmations",
    "confirmation_duration",
    "exchange_rate",
    "historic_exchange_rate",
    "volume_24h",
    "circulating_market_cap",
    "holders_count",
    "total_supply",
    "icon_url",
}


def request_key(request: httpx.Request) -> str:
    """Stable identity of a request. JSON-RPC ids are ignored, method and params are not."""
    if request.method == "POST":
        body = json.loads(request.content)
        params = json.dumps(body.get("params"), sort_keys=True, separators=(",", ":"))
        return f"POST {request.url} {body.get('method')} {params}"
    return f"{request.method} {request.url}"


# Address history pages hold 50 full transactions; keep only what RelatedTransaction reads.
HISTORY_KEYS = {
    "hash",
    "nonce",
    "block_number",
    "timestamp",
    "status",
    "method",
    "to",
    "fee",
    "raw_input",
    "type",
    "celo",
    "gas_token",
}
ADDRESS_KEYS = {"hash", "name"}


def _trim_history(body: dict[str, Any]) -> dict[str, Any]:
    items = []
    for item in body.get("items") or []:
        kept = {key: item.get(key) for key in HISTORY_KEYS}
        if isinstance(kept["to"], dict):
            kept["to"] = {key: kept["to"].get(key) for key in ADDRESS_KEYS}
        items.append(kept)
    return {"items": items, "next_page_params": None}


def _trim(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _trim(item) for key, item in value.items() if key not in TRIMMED_KEYS}
    return value


class ReplayTransport(httpx.BaseTransport):
    def __init__(self, entries: dict[str, Any]) -> None:
        self.entries = entries

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        if key not in self.entries:
            raise AssertionError(f"request not in cassette (record with ANYCHAIN_RECORD=1): {key}")
        entry = self.entries[key]
        body = entry["body"]
        if request.method == "POST" and isinstance(body, dict) and "jsonrpc" in body:
            body = {**body, "id": json.loads(request.content).get("id")}
        return httpx.Response(entry["status"], json=body)


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, entries: dict[str, Any]) -> None:
        self.entries = entries
        self._real = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._real.handle_request(request)
        response.read()
        try:
            body = response.json()
        except ValueError:
            body = response.text
        if response.status_code not in (429, 500, 502, 503, 504):
            history = "/addresses/" in request.url.path and request.url.path.endswith(
                "/transactions"
            )
            stored = _trim_history(body) if history and isinstance(body, dict) else _trim(body)
            self.entries[request_key(request)] = {"status": response.status_code, "body": stored}
        return httpx.Response(response.status_code, json=body)


@pytest.fixture
def cassette(request: pytest.FixtureRequest) -> Iterator[httpx.BaseTransport]:
    """Transport bound to the cassette named by the test's ``case`` parameter (or test name)."""
    name = request.node.callspec.params.get("case") if hasattr(request.node, "callspec") else None
    path = CASSETTES / f"{name or request.node.name}.json"
    entries: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    if RECORDING:
        yield RecordingTransport(entries)
        CASSETTES.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(sorted(entries.items())), indent=1) + "\n")
    else:
        yield ReplayTransport(entries)


@pytest.fixture
def ethereum(monkeypatch: pytest.MonkeyPatch) -> NetworkConfig:
    # Cassettes were recorded against the public defaults, not a personal RPC from .env.
    monkeypatch.delenv("ETHEREUM_RPC_URL", raising=False)
    return load_network_config(CONFIG_DIR / "ethereum.yaml")


@pytest.fixture
def http(cassette: httpx.BaseTransport) -> Iterator[HttpClient]:
    with HttpClient(transport=cassette, max_retries=0, sleep=lambda _: None) as client:
        yield client

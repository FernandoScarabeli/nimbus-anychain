"""Offline replay of recorded explorer and RPC responses ("cassettes").

The test suite runs against these recordings, and ``anychain explain --replay DIR`` (or
``ANYCHAIN_REPLAY=DIR``) runs the whole assistant against them: no explorer, RPC node or
repository fetch is needed, so the deterministic report can be reproduced anywhere.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx


def request_key(request: httpx.Request) -> str:
    """Stable identity of a request. JSON-RPC ids are ignored, method and params are not."""
    if request.method == "POST":
        body = json.loads(request.content)
        params = json.dumps(body.get("params"), sort_keys=True, separators=(",", ":"))
        return f"POST {request.url} {body.get('method')} {params}"
    return f"{request.method} {request.url}"


def load_cassettes(directory: str | Path) -> dict[str, Any]:
    """Every recorded response in a directory of cassette files, merged."""
    entries: dict[str, Any] = {}
    for path in sorted(Path(directory).glob("*.json")):
        entries.update(json.loads(path.read_text()))
    if not entries:
        raise FileNotFoundError(f"no cassettes (*.json) in {directory}")
    return entries


class ReplayTransport(httpx.BaseTransport):
    """Answers requests from recordings.

    ``strict`` (tests) fails on anything not recorded. Otherwise an unrecorded request gets
    what an unreachable service would give (HTTP 503, or a JSON-RPC error), so the analysis
    degrades with explicit gaps, exactly as it does live. JSON-RPC calls also match a
    recording made against another node URL (a private RPC set in .env).
    """

    def __init__(self, entries: dict[str, Any], strict: bool = True) -> None:
        self.entries = entries
        self.strict = strict
        self._rpc = {
            key.split(" ", 2)[2]: entry
            for key, entry in entries.items()
            if key.startswith("POST ") and key.count(" ") >= 2
        }

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        entry = self.entries.get(key)
        if entry is None and request.method == "POST" and not self.strict:
            entry = self._rpc.get(key.split(" ", 2)[2])
        if entry is None:
            if self.strict:
                raise AssertionError(
                    f"request not in cassette (record with ANYCHAIN_RECORD=1): {key}"
                )
            return _unrecorded(request)
        body = entry["body"]
        if request.method == "POST" and isinstance(body, dict) and "jsonrpc" in body:
            body = {**body, "id": json.loads(request.content).get("id")}
        return httpx.Response(entry["status"], json=body)


def _unrecorded(request: httpx.Request) -> httpx.Response:
    if request.method == "POST":
        call = json.loads(request.content)
        error = {"code": -32000, "message": "not recorded (offline replay)"}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": call.get("id"), "error": error})
    return httpx.Response(503, text="not recorded (offline replay)")

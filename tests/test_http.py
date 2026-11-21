import httpx
import pytest

from anychain.errors import NotFoundError, UpstreamError
from anychain.http import HttpClient


def client_for(handler, max_retries: int = 2) -> tuple[HttpClient, list[float]]:
    sleeps: list[float] = []
    client = HttpClient(
        transport=httpx.MockTransport(handler), max_retries=max_retries, sleep=sleeps.append
    )
    return client, sleeps


def test_returns_json() -> None:
    client, sleeps = client_for(lambda _: httpx.Response(200, json={"ok": True}))
    assert client.get_json("explorer", "https://x.test/a") == {"ok": True}
    assert sleeps == []


def test_retries_transient_status_then_succeeds() -> None:
    responses = iter([httpx.Response(503), httpx.Response(200, json=[1])])
    client, sleeps = client_for(lambda _: next(responses))
    assert client.get_json("explorer", "https://x.test/a") == [1]
    assert len(sleeps) == 1


def test_honors_retry_after() -> None:
    responses = iter(
        [httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200, json={})]
    )
    client, sleeps = client_for(lambda _: next(responses))
    client.get_json("explorer", "https://x.test/a")
    assert sleeps == [2.0]


def test_gives_up_after_max_retries() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(502, text="bad gateway")

    client, sleeps = client_for(handler, max_retries=2)
    with pytest.raises(UpstreamError, match="HTTP 502"):
        client.get_json("explorer", "https://x.test/a")
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_retries_transport_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    client, _ = client_for(handler, max_retries=1)
    with pytest.raises(UpstreamError, match="ConnectTimeout"):
        client.get_json("rpc", "https://x.test/a")


def test_client_errors_are_not_retried() -> None:
    client, sleeps = client_for(lambda _: httpx.Response(404))
    with pytest.raises(NotFoundError):
        client.get_json("explorer", "https://x.test/a")
    client, sleeps = client_for(lambda _: httpx.Response(400, text="bad"))
    with pytest.raises(UpstreamError, match="HTTP 400"):
        client.get_json("explorer", "https://x.test/a")
    assert sleeps == []


def test_invalid_json_is_an_upstream_error() -> None:
    client, _ = client_for(lambda _: httpx.Response(200, text="<html>"))
    with pytest.raises(UpstreamError, match="not valid JSON"):
        client.get_json("explorer", "https://x.test/a")

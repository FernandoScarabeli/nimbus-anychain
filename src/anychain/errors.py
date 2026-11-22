"""Exception hierarchy shared by every layer."""

from __future__ import annotations


class AnychainError(Exception):
    """Base class for all errors raised by this package."""


class UpstreamError(AnychainError):
    """An external service (explorer, RPC node, LLM provider) failed or answered badly."""

    def __init__(self, service: str, url: str, message: str, status: int | None = None) -> None:
        self.service = service
        self.url = url
        self.status = status
        detail = f"HTTP {status}: {message}" if status else message
        super().__init__(f"{service} request to {url} failed ({detail})")


class NotFoundError(UpstreamError):
    """The service answered, but the requested object does not exist."""


class RpcError(UpstreamError):
    """A JSON-RPC call returned an error object.

    ``data`` holds the raw revert payload when the node reports one (for example on eth_call).
    """

    def __init__(self, url: str, code: int, message: str, data: str | None = None) -> None:
        self.code = code
        self.data = data
        super().__init__("rpc", url, f"code {code}: {message}")


class ChainMismatchError(AnychainError):
    """The RPC node serves a different chain than the network config declares.

    Deliberately not an ``UpstreamError``: callers that tolerate a flaky upstream must not
    swallow it, because mixing data from two networks gives confidently wrong answers.
    """

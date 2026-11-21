"""JSON-over-HTTP client with timeouts, retries and structured logging.

All network access in the package goes through this class, which gives one place for retry
policy, one log line per request (the request trace) and one seam to inject recorded responses
in tests through ``httpx.MockTransport``.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import Any

import httpx

from anychain.errors import NotFoundError, UpstreamError

log = logging.getLogger(__name__)

# Statuses worth retrying: rate limiting and transient server/proxy failures.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_BACKOFF_SECONDS = 8.0
USER_AGENT = "anychain/0.1 (+https://github.com/FernandoScarabeli/nimbus-anychain)"


class HttpClient:
    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = httpx.Client(
            timeout=timeout_seconds,
            transport=transport,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
        )
        self._max_retries = max_retries
        self._sleep = sleep

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def get_json(self, service: str, url: str, params: dict[str, Any] | None = None) -> Any:
        return self._request(service, "GET", url, params=params)

    def post_json(
        self,
        service: str,
        url: str,
        payload: Any,
        headers: dict[str, str] | None = None,
    ) -> Any:
        return self._request(service, "POST", url, json=payload, headers=headers)

    def _request(self, service: str, method: str, url: str, **kwargs: Any) -> Any:
        for attempt in range(self._max_retries + 1):
            is_last = attempt == self._max_retries
            response: httpx.Response | None = None
            started = time.perf_counter()
            try:
                response = self._client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                self._log(service, method, url, None, started, attempt, error=type(exc).__name__)
                if is_last:
                    raise UpstreamError(service, url, f"{type(exc).__name__}: {exc}") from exc
            else:
                self._log(service, method, url, response.status_code, started, attempt)
                if response.status_code not in RETRYABLE_STATUSES or is_last:
                    return self._parse(service, url, response)
            self._sleep(self._backoff(attempt, response))
        raise AssertionError("unreachable: the last attempt always returns or raises")

    @staticmethod
    def _backoff(attempt: int, response: httpx.Response | None) -> float:
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after and retry_after.isdigit():
            return min(float(retry_after), MAX_BACKOFF_SECONDS)
        # Exponential backoff with jitter so parallel clients do not retry in lockstep.
        return float(min(0.5 * 2**attempt, MAX_BACKOFF_SECONDS) * random.uniform(0.8, 1.2))

    @staticmethod
    def _parse(service: str, url: str, response: httpx.Response) -> Any:
        if response.status_code == 404:
            raise NotFoundError(service, url, "not found", status=404)
        if response.is_error:
            raise UpstreamError(service, url, response.text[:200], status=response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise UpstreamError(service, url, "response is not valid JSON") from exc

    @staticmethod
    def _log(
        service: str,
        method: str,
        url: str,
        status: int | None,
        started: float,
        attempt: int,
        error: str | None = None,
    ) -> None:
        log.info(
            "%s %s %s -> %s",
            service,
            method,
            url,
            status or error,
            extra={
                "event": "http_request",
                "service": service,
                "method": method,
                "url": url,
                "status": status,
                "error": error,
                "attempt": attempt,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )

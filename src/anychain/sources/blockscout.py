"""Client for the Blockscout REST API (v2).

Only the endpoints the assistant needs are wrapped. Responses are normalized into
``anychain.models`` right here, so nothing outside this module knows Blockscout's JSON shape.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from anychain.errors import NotFoundError
from anychain.http import HttpClient
from anychain.models import (
    AddressInfo,
    ContractInfo,
    ExplorerTransaction,
    Implementation,
    InternalCall,
    Log,
    Page,
    RelatedTransaction,
    RevertInfo,
    TokenInfo,
    Transaction,
    TxStatus,
)

SERVICE = "explorer"
MAX_PAGES = 10  # hard stop for paginated endpoints; a single tx rarely needs more than one page


class BlockscoutClient:
    def __init__(self, base_url: str, http: HttpClient) -> None:
        self.base_url = base_url.rstrip("/")
        self._api = f"{self.base_url}/api/v2"
        self._http = http

    # Human-facing links, used as citations.
    def tx_url(self, tx_hash: str) -> str:
        return f"{self.base_url}/tx/{tx_hash}"

    def address_url(self, address: str) -> str:
        return f"{self.base_url}/address/{address}"

    def contract_code_url(self, address: str) -> str:
        return f"{self.base_url}/address/{address}?tab=contract"

    def api_url(self, path: str) -> str:
        return f"{self._api}/{path.lstrip('/')}"

    def transaction(self, tx_hash: str) -> ExplorerTransaction:
        data = self._http.get_json(SERVICE, self.api_url(f"transactions/{tx_hash}"))
        return _parse_transaction(data)

    def logs(self, tx_hash: str) -> Page[Log]:
        items = self._paginate(f"transactions/{tx_hash}/logs")
        logs = [
            Log(
                address=_lower(item["address"]["hash"]),
                topics=[_lower(topic) for topic in item.get("topics") or [] if topic],
                data=_lower(item.get("data") or "0x"),
                index=int(item["index"]),
            )
            for item in items
        ]
        return Page(sorted(logs, key=lambda log: log.index), truncated=items.truncated)

    def internal_calls(self, tx_hash: str) -> Page[InternalCall]:
        items = self._paginate(f"transactions/{tx_hash}/internal-transactions")
        calls = [
            InternalCall(
                type=item.get("type") or "call",
                sender=_lower(item["from"]["hash"]),
                to=_lower_opt(_hash(item.get("to")) or _hash(item.get("created_contract"))),
                value=int(item.get("value") or 0),
                success=bool(item.get("success", True)),
                error=item.get("error"),
                index=int(item.get("index") or 0),
            )
            for item in items
        ]
        return Page(sorted(calls, key=lambda call: call.index), truncated=items.truncated)

    def contract(self, address: str) -> ContractInfo | None:
        """Verified-contract metadata, or None when the address has no contract page."""
        try:
            data = self._http.get_json(SERVICE, self.api_url(f"smart-contracts/{address}"))
        except NotFoundError:
            return None
        return ContractInfo(
            address=_lower(address),
            name=data.get("name"),
            is_verified=bool(data.get("is_verified")),
            abi=data.get("abi") or None,
            proxy_type=data.get("proxy_type"),
            implementations=_implementations(data.get("implementations")),
            file_path=data.get("file_path"),
            compiler_version=data.get("compiler_version"),
            language=data.get("language"),
        )

    def token(self, address: str) -> TokenInfo | None:
        try:
            data = self._http.get_json(SERVICE, self.api_url(f"tokens/{address}"))
        except NotFoundError:
            return None
        decimals = data.get("decimals")
        return TokenInfo(
            address=_lower(address),
            name=data.get("name"),
            symbol=data.get("symbol"),
            decimals=int(decimals) if decimals not in (None, "") else None,
            type=data.get("type"),
        )

    def sent_transactions(
        self, address: str, up_to_block: int, limit: int = 50
    ) -> list[RelatedTransaction]:
        """Transactions sent by ``address`` at or before ``up_to_block``, newest first.

        Blockscout pages by keyset (block number, index), so starting the page at a given
        block reads the neighbourhood of a transaction even for very busy senders.
        """
        params = {
            "filter": "from",
            "block_number": up_to_block,
            "index": 0,
            "items_count": limit,
        }
        page = self._http.get_json(
            SERVICE, self.api_url(f"addresses/{address}/transactions"), params=params
        )
        return [
            RelatedTransaction(
                hash=_lower(item["hash"]),
                nonce=item.get("nonce"),
                block_number=item.get("block_number"),
                timestamp=_timestamp(item.get("timestamp")),
                status=_status(item.get("status")),
                method=item.get("method"),
                to=_lower_opt(_hash(item.get("to"))),
                to_label=(item.get("to") or {}).get("name"),
                fee=_int((item.get("fee") or {}).get("value")),
                fee_token_symbol=_gas_token(item).get("symbol"),
                fee_token_decimals=_int(_gas_token(item).get("decimals")),
                fee_token_unknown=_fee_token_unknown(item),
                input=_lower_opt(item.get("raw_input")),
            )
            for item in page.get("items") or []
        ]

    def _paginate(self, path: str) -> Page[dict[str, Any]]:
        """All items, up to MAX_PAGES pages; ``truncated`` when more pages were left unread."""
        items: list[dict[str, Any]] = []
        params: dict[str, Any] | None = None
        for _ in range(MAX_PAGES):
            page = self._http.get_json(SERVICE, self.api_url(path), params=params)
            items.extend(page.get("items") or [])
            params = page.get("next_page_params")
            if not params:
                return Page(items)
        return Page(items, truncated=True)


def _parse_transaction(data: dict[str, Any]) -> ExplorerTransaction:
    fee = (data.get("fee") or {}).get("value")
    gas_token = _gas_token(data)
    tx = Transaction(
        hash=_lower(data["hash"]),
        status=_status(data.get("status")),
        block_number=data.get("block_number"),
        timestamp=_timestamp(data.get("timestamp")),
        sender=_lower(data["from"]["hash"]),
        to=_lower_opt(_hash(data.get("to"))),
        created_contract=_lower_opt(_hash(data.get("created_contract"))),
        value=int(data.get("value") or 0),
        input=_lower(data.get("raw_input") or "0x"),
        nonce=data.get("nonce"),
        gas_limit=_int(data.get("gas_limit")),
        gas_used=_int(data.get("gas_used")),
        gas_price=_int(data.get("gas_price")),
        fee=_int(fee),
        type=data.get("type"),
        base_fee=_int(data.get("base_fee_per_gas")),
        max_fee=_int(data.get("max_fee_per_gas")),
        max_priority_fee=_int(data.get("max_priority_fee_per_gas")),
        fee_token_symbol=gas_token.get("symbol"),
        fee_token_decimals=_int(gas_token.get("decimals")),
    )
    return ExplorerTransaction(
        tx=tx,
        sender=_address_info(data["from"]),
        target=_address_info(data["to"]) if data.get("to") else None,
        revert=_revert(data.get("revert_reason")),
        result=data.get("result"),
        method=data.get("method"),
    )


def _gas_token(data: dict[str, Any]) -> dict[str, Any]:
    """Token the fee was paid in, on chains with fee abstraction (Celo: celo.gas_token)."""
    token = (data.get("celo") or {}).get("gas_token") or data.get("gas_token") or {}
    return token if isinstance(token, dict) else {}


# Celo fee-currency transaction types (CIP-64 and the older CIP-42): the fee is in a token.
_FEE_CURRENCY_TX_TYPES = {123, 124}


def _fee_token_unknown(data: dict[str, Any]) -> bool:
    """A fee-currency transaction whose token the response does not name."""
    tx_type = data.get("type")
    try:
        tx_type = int(tx_type, 0) if isinstance(tx_type, str) else tx_type
    except ValueError:
        return False
    return tx_type in _FEE_CURRENCY_TX_TYPES and not _gas_token(data).get("symbol")


def _address_info(data: dict[str, Any]) -> AddressInfo:
    tags = [
        tag["name"] for tag in (data.get("metadata") or {}).get("tags") or [] if tag.get("name")
    ]
    tags += [tag.get("label") for tag in data.get("public_tags") or [] if tag.get("label")]
    return AddressInfo(
        address=_lower(data["hash"]),
        name=data.get("name"),
        is_contract=data.get("is_contract"),
        is_verified=data.get("is_verified"),
        proxy_type=data.get("proxy_type"),
        implementations=_implementations(data.get("implementations")),
        tags=list(dict.fromkeys(tags)),  # dedupe, keep order
        is_scam=bool(data.get("is_scam")) or data.get("reputation") == "scam",
    )


def _revert(data: Any) -> RevertInfo | None:
    if not data:
        return None
    if isinstance(data, str):  # older Blockscout versions return the raw hex string
        return RevertInfo(raw=_lower(data))
    selector = data.get("method_id")
    return RevertInfo(
        raw=_lower(data["raw"]) if data.get("raw") else None,
        signature=_canonical(data.get("method_call")),
        selector=f"0x{selector}" if selector and not selector.startswith("0x") else selector,
        params=list(data.get("parameters") or []),
    )


def _canonical(call: str | None) -> str | None:
    """'Err(uint256 arg0, address who)' -> 'Err(uint256,address)'; nested tuples are kept as is."""
    if not call or "(" not in call:
        return call
    name, _, args = call.partition("(")
    args = args.rstrip(")")
    if "(" in args:
        return call
    types = [part.strip().split(" ")[0] for part in args.split(",") if part.strip()]
    return f"{name}({','.join(types)})"


def _implementations(items: Any) -> list[Implementation]:
    return [
        Implementation(address=_lower(item["address_hash"]), name=item.get("name"))
        for item in items or []
        if item.get("address_hash")
    ]


def _status(value: str | None) -> TxStatus:
    if value == "ok":
        return TxStatus.SUCCESS
    if value == "error":
        return TxStatus.FAILED
    return TxStatus.PENDING


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _hash(value: dict[str, Any] | None) -> str | None:
    return value.get("hash") if value else None


def _int(value: Any) -> int | None:
    return int(value) if value not in (None, "") else None


def _lower(value: str) -> str:
    return value.lower()


def _lower_opt(value: str | None) -> str | None:
    return value.lower() if value else None

"""Read-only Ethereum JSON-RPC client.

Used for on-chain context the explorer cannot give (``eth_call`` against current state,
storage slots such as the EIP-1967 implementation pointer) and as a fallback source for the
transaction and receipt when the explorer is unavailable. Only read methods are exposed.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any

from anychain.errors import NotFoundError, RpcError, UpstreamError
from anychain.http import HttpClient
from anychain.models import Log, Transaction, TxStatus

SERVICE = "rpc"
# keccak256("eip1967.proxy.implementation") - 1, the standard proxy implementation slot.
EIP1967_IMPLEMENTATION_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"


class RpcClient:
    def __init__(self, url: str, http: HttpClient) -> None:
        self.url = url
        self._http = http
        self._ids = itertools.count(1)

    def chain_id(self) -> int:
        return int(self._call("eth_chainId", []), 16)

    def transaction(self, tx_hash: str) -> tuple[Transaction, list[Log]]:
        """Transaction plus its logs, built from eth_getTransactionByHash + receipt."""
        tx = self._call("eth_getTransactionByHash", [tx_hash])
        if tx is None:
            raise NotFoundError(SERVICE, self.url, f"transaction {tx_hash} not found")
        receipt = self._call("eth_getTransactionReceipt", [tx_hash])
        if receipt is None and tx.get("blockNumber"):
            # Mined but no receipt: the node pruned old history (common on free public RPCs).
            raise UpstreamError(
                SERVICE, self.url, "node has no receipt for a mined transaction (pruned history)"
            )
        timestamp = None
        if tx.get("blockNumber"):
            block = self._call("eth_getBlockByNumber", [tx["blockNumber"], False])
            timestamp = datetime.fromtimestamp(int(block["timestamp"], 16), tz=UTC)
        return _parse_transaction(tx, receipt, timestamp), _parse_logs(receipt)

    def call(
        self,
        to: str,
        data: str,
        block: str = "latest",
        sender: str | None = None,
        value: int = 0,
    ) -> str:
        """eth_call: execute a read-only call. Raises RpcError (with revert data) on revert."""
        params: dict[str, Any] = {"to": to, "data": data}
        if sender:
            params["from"] = sender
        if value:
            params["value"] = hex(value)
        result = self._call("eth_call", [params, block])
        return str(result).lower()

    def storage_at(self, address: str, slot: str, block: str = "latest") -> str:
        return str(self._call("eth_getStorageAt", [address, slot, block])).lower()

    def code(self, address: str, block: str = "latest") -> str:
        return str(self._call("eth_getCode", [address, block])).lower()

    def implementation_address(self, proxy: str) -> str | None:
        """Logic contract behind an EIP-1967 proxy, or None if the slot is empty."""
        word = self.storage_at(proxy, EIP1967_IMPLEMENTATION_SLOT)
        address = "0x" + word[-40:]
        return None if int(address, 16) == 0 else address

    def _call(self, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        response = self._http.post_json(SERVICE, self.url, payload)
        if not isinstance(response, dict):
            raise UpstreamError(SERVICE, self.url, f"unexpected {method} response shape")
        if error := response.get("error"):
            data = error.get("data")
            raise RpcError(
                self.url,
                code=int(error.get("code", 0)),
                message=str(error.get("message", "unknown error")),
                data=data.lower() if isinstance(data, str) and data.startswith("0x") else None,
            )
        return response.get("result")


def _parse_transaction(
    tx: dict[str, Any], receipt: dict[str, Any] | None, timestamp: datetime | None
) -> Transaction:
    if receipt is None:
        status = TxStatus.PENDING
        gas_used = fee = None
    else:
        status = TxStatus.SUCCESS if receipt.get("status") == "0x1" else TxStatus.FAILED
        gas_used = _hex(receipt.get("gasUsed"))
        price = _hex(receipt.get("effectiveGasPrice")) or _hex(tx.get("gasPrice"))
        fee = gas_used * price if gas_used is not None and price is not None else None
    created = receipt.get("contractAddress") if receipt else None
    return Transaction(
        hash=tx["hash"].lower(),
        status=status,
        block_number=_hex(tx.get("blockNumber")),
        timestamp=timestamp,
        sender=tx["from"].lower(),
        to=tx["to"].lower() if tx.get("to") else None,
        created_contract=created.lower() if created else None,
        value=_hex(tx.get("value")) or 0,
        input=(tx.get("input") or "0x").lower(),
        nonce=_hex(tx.get("nonce")),
        gas_limit=_hex(tx.get("gas")),
        gas_used=gas_used,
        gas_price=_hex(receipt.get("effectiveGasPrice")) if receipt else _hex(tx.get("gasPrice")),
        fee=fee,
        type=_hex(tx.get("type")),
        max_fee=_hex(tx.get("maxFeePerGas")),
        max_priority_fee=_hex(tx.get("maxPriorityFeePerGas")),
    )


def _parse_logs(receipt: dict[str, Any] | None) -> list[Log]:
    if not receipt:
        return []
    return [
        Log(
            address=item["address"].lower(),
            topics=[topic.lower() for topic in item.get("topics") or []],
            data=(item.get("data") or "0x").lower(),
            index=int(item["logIndex"], 16),
        )
        for item in receipt.get("logs") or []
    ]


def _hex(value: str | None) -> int | None:
    return int(value, 16) if value else None

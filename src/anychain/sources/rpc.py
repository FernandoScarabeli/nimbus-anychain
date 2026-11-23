"""Read-only Ethereum JSON-RPC client.

Used for on-chain context the explorer cannot give (``eth_call`` against current state,
storage slots such as the EIP-1967 implementation pointer) and as a fallback source for the
transaction and receipt when the explorer is unavailable. Only read methods are exposed.
"""

from __future__ import annotations

import itertools
import logging
from datetime import UTC, datetime
from typing import Any

from anychain.errors import ChainMismatchError, NotFoundError, RpcError, UpstreamError
from anychain.http import HttpClient, public_url
from anychain.models import Log, Transaction, TxStatus

log = logging.getLogger(__name__)

SERVICE = "rpc"
# keccak256("eip1967.proxy.implementation") - 1, the standard proxy implementation slot.
EIP1967_IMPLEMENTATION_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"


class RpcClient:
    def __init__(self, url: str, http: HttpClient, expected_chain_id: int | None = None) -> None:
        # The endpoint often embeds an API key (Alchemy /v2/<key>, Infura /v3/<key>), so the
        # full URL stays private to this client; ``url`` is the public identity used in
        # sources, logs, traces, errors and the LLM context.
        self._endpoint = url
        self.url = public_url(url)
        self._http = http
        self._ids = itertools.count(1)
        # With an expected chain id, the node's eth_chainId is checked once, before the first
        # other request. True: confirmed (or no check asked for); False: not checked yet or
        # mismatched (raises ChainMismatchError); None: eth_chainId could not be read.
        self._expected_chain_id = expected_chain_id
        self.chain_verified: bool | None = expected_chain_id is None
        self._checked = expected_chain_id is None
        self._mismatch: ChainMismatchError | None = None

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
        try:
            return _parse_transaction(tx, receipt, timestamp), _parse_logs(receipt)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise UpstreamError(SERVICE, self.url, f"malformed transaction data ({exc!r})") from exc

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

    def implementation_address(self, proxy: str, block: str = "latest") -> str | None:
        """Logic contract behind an EIP-1967 proxy, or None if the slot is empty."""
        word = self.storage_at(proxy, EIP1967_IMPLEMENTATION_SLOT, block)
        address = "0x" + word[-40:]
        return None if int(address, 16) == 0 else address

    def _verify_chain(self) -> None:
        if self._mismatch is not None:
            raise self._mismatch
        if self._checked:
            return
        self._checked = True
        try:
            actual = self.chain_id()
        except (UpstreamError, ValueError, TypeError) as exc:
            self.chain_verified = None
            log.warning("could not read eth_chainId to verify the network: %s", exc)
            return
        if actual != self._expected_chain_id:
            self.chain_verified = False
            self._mismatch = ChainMismatchError(
                f"The RPC node {self.url} serves chain {actual}, but the network config "
                f"declares chain_id {self._expected_chain_id}. Fix rpc.url or chain_id in the "
                "config; data from different networks is never combined."
            )
            raise self._mismatch
        self.chain_verified = True

    def _call(self, method: str, params: list[Any]) -> Any:
        if method != "eth_chainId":
            self._verify_chain()
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        response = self._http.post_json(SERVICE, self._endpoint, payload, display_url=self.url)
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
    fee_incomplete = None
    if receipt is None:
        status = TxStatus.PENDING
        gas_used = fee = None
    else:
        status = TxStatus.SUCCESS if receipt.get("status") == "0x1" else TxStatus.FAILED
        gas_used = _hex(receipt.get("gasUsed"))
        price = _hex(receipt.get("effectiveGasPrice")) or _hex(tx.get("gasPrice"))
        fee = gas_used * price if gas_used is not None and price is not None else None
        fee, fee_incomplete = _rollup_fee(fee, receipt)
    created = receipt.get("contractAddress") if receipt else None
    fee_currency = tx.get("feeCurrency")  # Celo fee abstraction: fee paid in this token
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
        fee_token_address=fee_currency.lower() if fee_currency else None,
        fee_incomplete=fee_incomplete,
    )


def _rollup_fee(fee: int | None, receipt: dict[str, Any]) -> tuple[int | None, str | None]:
    """Add the L1 data fee that OP Stack receipts report separately from gas x price.

    Returns the fee and, when a component is known to exist but cannot be computed from the
    receipt, why the fee is incomplete (so it is shown as partial, never as the total).
    """
    if fee is None:
        return None, None
    reason = None
    l1_fee = _hex(receipt.get("l1Fee"))
    if l1_fee is not None:
        fee += l1_fee
    elif receipt.get("l1GasUsed") or receipt.get("l1GasPrice"):
        reason = "the L1 data fee is not in the node's receipt"
    if _hex(receipt.get("operatorFeeScalar")) or _hex(receipt.get("operatorFeeConstant")):
        reason = "the OP Stack operator fee is not included"
    return fee, reason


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

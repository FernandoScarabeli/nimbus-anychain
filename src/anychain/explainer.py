"""Deterministic transaction explainer: hash in, ``TransactionFacts`` out. No AI involved.

Data is fetched from the explorer first and from the RPC node when the explorer is down;
everything is decoded with the ABI resolver; whatever cannot be established becomes a ``Gap``.
"""

from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass, field

from eth_abi.abi import decode as abi_decode
from eth_abi.exceptions import DecodingError

from anychain.abi.decoder import (
    AbiIndex,
    AbiOrigin,
    AbiProvenance,
    DecodedCall,
    DecodedEvent,
    DecodedParam,
    DecodedRevert,
    RevertKind,
    decode_call,
    decode_log,
    decode_revert,
)
from anychain.abi.known import ERC20_DECIMALS, ERC20_SYMBOL, PANIC_CODES
from anychain.abi.resolver import ResolvedAbi
from anychain.context import ChainContext
from anychain.errors import AnychainError, NotFoundError, RpcError, UpstreamError
from anychain.facts import (
    Amount,
    CallFacts,
    EventFacts,
    FailureFacts,
    Gap,
    InternalCallFacts,
    Party,
    RelatedTxFacts,
    SourceKind,
    SourceRegistry,
    TransactionFacts,
    Transfer,
    TxKind,
    ValueOutcome,
    format_amount,
    format_units,
)
from anychain.models import (
    AddressInfo,
    ExplorerTransaction,
    InternalCall,
    Log,
    RelatedTransaction,
    TokenInfo,
    Transaction,
    TxStatus,
)
from anychain.sources.blockscout import MAX_PAGES

log = logging.getLogger(__name__)

TX_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
# Neighbourhood of the analyzed transaction in the sender's history.
RELATED_NONCES_BEFORE = 3
RELATED_NONCES_AFTER = 5
RELATED_BLOCKS_AFTER = 300  # about an hour on Ethereum; enough to catch a retry
# Argument names a retry usually changes (amountOutMin, amountInMax, deadline, ...).
_RETRY_TUNABLE = re.compile(r"deadline|expir|min|max|slippage|price|fee|nonce|salt", re.I)


class TransactionNotFoundError(AnychainError):
    """Neither the explorer nor the RPC node knows this transaction hash."""


@dataclass
class _Collected:
    tx: Transaction
    sender: AddressInfo
    target: AddressInfo | None
    explorer_tx: ExplorerTransaction | None
    logs: list[Log]
    internal_calls: list[InternalCall] | None
    tx_source: str
    gaps: list[Gap] = field(default_factory=list)
    logs_source: str | None = None  # where the event logs came from, when not tx_source


class TransactionExplainer:
    def __init__(self, context: ChainContext) -> None:
        self.ctx = context
        self._tokens: dict[str, TokenInfo | None] = {}

    def explain(self, tx_hash: str) -> TransactionFacts:
        if not TX_HASH.match(tx_hash):
            raise ValueError(f"not a transaction hash: {tx_hash!r} (expected 0x + 64 hex chars)")
        tx_hash = tx_hash.lower()
        sources = SourceRegistry()
        data = self._collect(tx_hash, sources)
        gaps = list(data.gaps)

        call = self._call_facts(data, sources, gaps)
        logs_source = data.logs_source or data.tx_source
        events = [self._event_facts(entry, logs_source, sources, gaps) for entry in data.logs]
        transfers = self._transfers(data, events, sources)
        failure = self._failure(data, sources, gaps) if data.tx.status is TxStatus.FAILED else None
        currency = self.ctx.config.native_currency

        if self.ctx.rpc.chain_verified is None:
            gaps.append(
                Gap(
                    topic="network",
                    detail="The RPC node's chain id (eth_chainId) could not be read, so it is "
                    f"not confirmed that its data belongs to {self.ctx.config.name} "
                    f"(chain {self.ctx.config.chain_id}).",
                )
            )
        return TransactionFacts(
            network=self.ctx.config.name,
            chain_id=self.ctx.config.chain_id,
            hash=data.tx.hash,
            status=data.tx.status.value,
            kind=_kind(data.tx, data.target),
            block_number=data.tx.block_number,
            timestamp=data.tx.timestamp,
            sender=_party(data.sender),
            target=_party(data.target) if data.target else None,
            created_contract=data.tx.created_contract,
            value=format_amount(data.tx.value, currency.decimals, currency.symbol),
            value_outcome=_value_outcome(data.tx),
            fee=self._tx_fee(data.tx, gaps),
            fee_partial=data.tx.fee_incomplete is not None,
            gas_used=data.tx.gas_used,
            gas_limit=data.tx.gas_limit,
            gas_price_gwei=_gwei(data.tx.gas_price),
            base_fee_gwei=_gwei(data.tx.base_fee),
            priority_fee_gwei=_gwei(_tip(data.tx)),
            nonce=data.tx.nonce,
            call=call,
            transfers=transfers,
            events=events,
            internal_call_count=len(data.internal_calls)
            if data.internal_calls is not None
            else None,
            failure=failure,
            related=self._related(data, call, sources, gaps),
            gaps=_dedupe(gaps),
            sources=sources.all(),
        )

    # -- collection -------------------------------------------------------------------------

    def _collect(self, tx_hash: str, sources: SourceRegistry) -> _Collected:
        try:
            found = self.ctx.explorer.transaction(tx_hash)
        except NotFoundError:
            return self._collect_from_rpc(tx_hash, sources, "transaction not indexed")
        except UpstreamError as exc:
            return self._collect_from_rpc(tx_hash, sources, str(exc))
        gaps: list[Gap] = []
        tx_source = sources.add(
            SourceKind.EXPLORER,
            "Transaction page on the explorer",
            self.ctx.explorer.tx_url(tx_hash),
        )
        logs, from_rpc = self._explorer_logs(tx_hash, gaps)
        logs_source = (
            sources.add(
                SourceKind.RPC, "JSON-RPC transaction receipt (event logs)", self.ctx.rpc.url
            )
            if from_rpc
            else None
        )
        return _Collected(
            tx=found.tx,
            sender=found.sender,
            target=found.target,
            explorer_tx=found,
            logs=logs,
            internal_calls=self._internal_calls(tx_hash, gaps),
            tx_source=tx_source,
            gaps=gaps,
            logs_source=logs_source,
        )

    def _collect_from_rpc(self, tx_hash: str, sources: SourceRegistry, reason: str) -> _Collected:
        rpc = self.ctx.rpc
        try:
            tx, logs = rpc.transaction(tx_hash)
        except NotFoundError as exc:
            raise TransactionNotFoundError(
                f"{tx_hash} was not found on {self.ctx.config.name} (explorer and RPC). "
                "Check the hash and that the right network config is selected."
            ) from exc
        gaps = [
            Gap(
                topic="explorer",
                detail=f"Explorer unavailable ({reason}); used the RPC node instead, so "
                "address labels, verified ABIs and internal calls may be missing.",
            ),
            Gap(
                topic="internal calls",
                detail="Internal calls need the explorer (or a tracing RPC node); "
                "they are not included.",
            ),
        ]
        target = AddressInfo(address=tx.to, is_contract=self._is_contract(tx.to)) if tx.to else None
        return _Collected(
            tx=tx,
            sender=AddressInfo(address=tx.sender, is_contract=self._is_contract(tx.sender)),
            target=target,
            explorer_tx=None,
            logs=logs,
            internal_calls=None,
            tx_source=sources.add(SourceKind.RPC, "JSON-RPC transaction and receipt", rpc.url),
            gaps=gaps,
        )

    def _explorer_logs(self, tx_hash: str, gaps: list[Gap]) -> tuple[list[Log], bool]:
        """Event logs, and whether they came from the RPC receipt instead of the explorer."""
        try:
            logs = self.ctx.explorer.logs(tx_hash)
        except UpstreamError as exc:
            log.warning("explorer logs failed, trying RPC: %s", exc)
            reason = str(exc)
        else:
            if not logs.truncated:
                return logs, False
            # The receipt always has every log; the explorer stops after MAX_PAGES pages.
            try:
                return self.ctx.rpc.transaction(tx_hash)[1], True
            except UpstreamError as exc:
                log.warning("RPC receipt failed after truncated explorer logs: %s", exc)
            gaps.append(
                Gap(
                    topic="events",
                    detail=f"Only the first {len(logs)} event logs were read: the explorer has "
                    f"more pages than the {MAX_PAGES}-page limit and the RPC receipt was not "
                    "available, so later events and token transfers may be missing.",
                )
            )
            return logs, False
        try:
            receipt_logs = self.ctx.rpc.transaction(tx_hash)[1]
        except UpstreamError as exc:
            gaps.append(Gap(topic="events", detail=f"Event logs unavailable: {exc}"))
            return [], False
        gaps.append(
            Gap(
                topic="events",
                detail=f"The explorer's event logs failed ({reason}); events were read from the "
                "RPC receipt instead and are cited to it.",
            )
        )
        return receipt_logs, True

    def _internal_calls(self, tx_hash: str, gaps: list[Gap]) -> list[InternalCall] | None:
        try:
            calls = self.ctx.explorer.internal_calls(tx_hash)
        except UpstreamError as exc:
            gaps.append(Gap(topic="internal calls", detail=f"Internal calls unavailable: {exc}"))
            return None
        if calls.truncated:
            gaps.append(
                Gap(
                    topic="internal calls",
                    detail=f"Only the first {len(calls)} internal calls were read: the explorer "
                    f"has more pages than the {MAX_PAGES}-page limit, so later internal calls "
                    "(and native transfers made by them) may be missing.",
                )
            )
        return calls

    def _related(
        self, data: _Collected, call: CallFacts | None, sources: SourceRegistry, gaps: list[Gap]
    ) -> list[RelatedTxFacts]:
        """The sender's transactions just before and after this one (retries, approvals)."""
        tx = data.tx
        if data.explorer_tx is None or tx.nonce is None or tx.block_number is None:
            return []
        try:
            listed = self.ctx.explorer.sent_transactions(
                tx.sender, tx.block_number + RELATED_BLOCKS_AFTER
            )
        except UpstreamError as exc:
            gaps.append(
                Gap(topic="related", detail=f"Sender's other transactions unavailable: {exc}")
            )
            return []
        source = sources.add(
            SourceKind.EXPLORER,
            "Sender's transactions on the explorer",
            self.ctx.explorer.address_url(tx.sender),
        )
        currency = self.ctx.config.native_currency
        window = range(tx.nonce - RELATED_NONCES_BEFORE, tx.nonce + RELATED_NONCES_AFTER + 1)
        method = data.explorer_tx.method
        related = []
        for item in sorted(listed, key=lambda item: item.nonce or 0):
            if item.hash == tx.hash or item.nonce is None or item.nonce not in window:
                continue
            seconds = None
            if item.timestamp and tx.timestamp:
                seconds = int((item.timestamp - tx.timestamp).total_seconds())
            same_method = item.to == tx.to and bool(method) and item.method == method
            same_arguments, differing = (
                self._compare_arguments(tx, call, item.input) if same_method else (None, [])
            )
            related.append(
                RelatedTxFacts(
                    hash=item.hash,
                    nonce=item.nonce,
                    position="before" if item.nonce < tx.nonce else "after",
                    status=item.status.value,
                    method=item.method,
                    to=item.to,
                    to_label=item.to_label,
                    same_method=same_method,
                    same_arguments=same_arguments,
                    differing_arguments=differing,
                    seconds_apart=seconds,
                    fee=_related_fee(item, currency.decimals, currency.symbol),
                    sources=[source],
                )
            )
        return related

    def _compare_arguments(
        self, tx: Transaction, call: CallFacts | None, other_input: str | None
    ) -> tuple[bool | None, list[str]]:
        """Do two calls to the same method carry the same arguments?

        Arguments a retry typically adjusts (deadline, minimum output, maximum input) are
        listed but do not count against the match: two payments to different recipients are
        different calls, a swap resubmitted with a wider slippage is the same one.
        """
        if not other_input or call is None or not call.function or not tx.to:
            return None, []
        if other_input == tx.input:
            return True, []
        index = self.ctx.resolver.resolve(tx.to).index
        decoded = decode_call(index, other_input) or decode_call(
            self.ctx.resolver.repository_fallback(), other_input
        )
        if decoded is None or decoded.selector != call.selector:
            return None, []
        other = {param.name: param.value for param in decoded.params}
        differing = [name for name, value in call.arguments.items() if other.get(name) != value]
        relevant = [name for name in differing if not _RETRY_TUNABLE.search(name)]
        return not relevant, differing

    def _is_contract(self, address: str | None) -> bool | None:
        if not address:
            return None
        try:
            return self.ctx.rpc.code(address) not in ("0x", "0x0")
        except UpstreamError:
            return None

    # -- decoding ---------------------------------------------------------------------------

    def _resolve(self, address: str, info: AddressInfo | None, gaps: list[Gap]) -> ResolvedAbi:
        resolved = self.ctx.resolver.resolve(address, info)
        gaps.extend(Gap(topic="abi", detail=gap) for gap in resolved.gaps)
        return resolved

    def _call_facts(
        self, data: _Collected, sources: SourceRegistry, gaps: list[Gap]
    ) -> CallFacts | None:
        tx = data.tx
        if not tx.to or tx.input in ("0x", ""):
            return None
        resolved = self._resolve(tx.to, data.target, gaps)
        decoded = decode_call(resolved.index, tx.input) or decode_call(
            self.ctx.resolver.repository_fallback(), tx.input
        )
        if decoded is None:
            return CallFacts(contract=tx.to, selector=tx.input[:10], sources=[data.tx_source])
        return CallFacts(
            contract=tx.to,
            function=decoded.name,
            signature=decoded.signature,
            selector=decoded.selector,
            arguments={param.name: param.value for param in decoded.params},
            decoded_with=decoded.provenance.origin,
            sources=[data.tx_source, *self._abi_source(decoded, sources)],
        )

    def _event_facts(
        self, entry: Log, tx_source: str, sources: SourceRegistry, gaps: list[Gap]
    ) -> EventFacts:
        resolved = self.ctx.resolver.resolve(entry.address)
        decoded = decode_log(resolved.index, entry) or decode_log(
            self.ctx.resolver.repository_fallback(), entry
        )
        label = self._contract_label(entry.address, resolved)
        if decoded is None:
            gaps.append(
                Gap(
                    topic="events",
                    detail=f"Log #{entry.index} from {entry.address} could not be decoded "
                    "(no matching event in any ABI); shown as raw topics.",
                )
            )
            return EventFacts(
                log_index=entry.index,
                contract=entry.address,
                contract_label=label,
                raw_topics=entry.topics,
                sources=[tx_source],
            )
        return EventFacts(
            log_index=entry.index,
            contract=entry.address,
            contract_label=label,
            name=decoded.name,
            signature=decoded.signature,
            arguments={param.name: param.value for param in decoded.params},
            indexed=[param.name for param in decoded.params if param.indexed],
            decoded_with=decoded.provenance.origin,
            sources=[tx_source, *self._abi_source(decoded, sources)],
        )

    def _abi_source(
        self, decoded: DecodedCall | DecodedEvent | DecodedRevert, sources: SourceRegistry
    ) -> list[str]:
        provenance = decoded.provenance
        if provenance is None or provenance.url is None:
            return []
        return [_add_provenance(provenance, sources)]

    def _contract_label(self, address: str, resolved: ResolvedAbi) -> str | None:
        token = self._token(address)
        if token is not None and token.symbol:
            named = token.name and token.name != token.symbol
            return f"{token.symbol} token" + (f" ({token.name})" if named else "")
        return resolved.contract_name

    # -- transfers --------------------------------------------------------------------------

    def _transfers(
        self, data: _Collected, events: list[EventFacts], sources: SourceRegistry
    ) -> list[Transfer]:
        currency = self.ctx.config.native_currency
        transfers: list[Transfer] = []
        if data.tx.status is not TxStatus.SUCCESS:
            # A reverted transaction moves nothing (EIP-140: all state changes are undone,
            # only the fee is charged) and a pending one has not moved anything yet. The
            # attached value stays in ``value`` with ``value_outcome`` saying why it did
            # not move.
            return transfers
        # A deployment that carries value sends it to the contract it creates.
        recipient = data.tx.to or data.tx.created_contract
        if data.tx.value and recipient:
            transfers.append(
                Transfer(
                    standard="native",
                    token_label=currency.symbol,
                    sender=data.tx.sender,
                    recipient=recipient,
                    amount=format_amount(data.tx.value, currency.decimals, currency.symbol),
                    via="transaction value",
                    sources=[data.tx_source],
                )
            )
        for call in data.internal_calls or []:
            if call.value and call.success and call.to and call.type == "call":
                transfers.append(
                    Transfer(
                        standard="native",
                        token_label=currency.symbol,
                        sender=call.sender,
                        recipient=call.to,
                        amount=format_amount(call.value, currency.decimals, currency.symbol),
                        via=f"internal call #{call.index}",
                        sources=[data.tx_source],
                    )
                )
        for event in events:
            transfers.extend(self._token_transfers(event))
        return transfers

    def _token_transfers(self, event: EventFacts) -> list[Transfer]:
        if event.signature == ("TransferBatch(address,address,address,uint256[],uint256[])"):
            # ERC-1155 batch: one movement per (id, amount) pair.
            _, sender, recipient, ids, amounts = list(event.arguments.values())
            return [
                Transfer(
                    standard="ERC-1155",
                    token=event.contract,
                    sender=sender,
                    recipient=recipient,
                    token_id=int(token_id),
                    amount=format_amount(int(amount), 0, None),
                    via=f"event log #{event.log_index} (batch item {position + 1})",
                    sources=event.sources,
                )
                for position, (token_id, amount) in enumerate(zip(ids, amounts, strict=False))
            ]
        single = self._token_transfer(event)
        return [single] if single is not None else []

    def _token_transfer(self, event: EventFacts) -> Transfer | None:
        # Match by signature and position, not by parameter names: WETH9 calls them
        # (src, dst, wad) where OpenZeppelin uses (from, to, value).
        values = list(event.arguments.values())
        via = f"event log #{event.log_index}"
        if event.signature == "Transfer(address,address,uint256)":
            token = self._token(event.contract)
            symbol = token.symbol if token else None
            is_nft = len(event.indexed) == 3
            return Transfer(
                standard="ERC-721" if is_nft else "ERC-20",
                token=event.contract,
                token_label=symbol,
                sender=values[0],
                recipient=values[1],
                amount=None
                if is_nft
                else format_amount(int(values[2]), token.decimals if token else None, symbol),
                token_id=int(values[2]) if is_nft else None,
                via=via,
                sources=event.sources,
            )
        if event.signature == "TransferSingle(address,address,address,uint256,uint256)":
            return Transfer(
                standard="ERC-1155",
                token=event.contract,
                sender=values[1],
                recipient=values[2],
                token_id=int(values[3]),
                amount=format_amount(int(values[4]), 0, None),
                via=via,
                sources=event.sources,
            )
        return None

    def _tx_fee(self, tx: Transaction, gaps: list[Gap]) -> Amount | None:
        """The fee in the asset it was paid in; partial or unidentified parts become gaps."""
        currency = self.ctx.config.native_currency
        if tx.fee is None:
            return None
        if tx.fee_incomplete:
            gaps.append(
                Gap(
                    topic="fee",
                    detail=f"The fee shown is partial: {tx.fee_incomplete}, so the total "
                    "charged was higher. The explorer reports the full fee.",
                )
            )
        if tx.fee_token_symbol:
            return format_amount(tx.fee, tx.fee_token_decimals, tx.fee_token_symbol)
        if tx.fee_token_address:
            token = self._token(tx.fee_token_address)
            if token is not None and token.symbol and token.decimals is not None:
                return format_amount(tx.fee, token.decimals, token.symbol)
            gaps.append(
                Gap(
                    topic="fee",
                    detail=f"The fee was paid in the token {tx.fee_token_address}, whose "
                    "symbol and decimals could not be read; the amount is in its raw units.",
                )
            )
            return format_amount(tx.fee, None, "units of an unidentified fee token")
        return format_amount(tx.fee, currency.decimals, currency.symbol)

    def _token(self, address: str) -> TokenInfo | None:
        if address in self._tokens:
            return self._tokens[address]
        token: TokenInfo | None = None
        try:
            token = self.ctx.explorer.token(address)
        except UpstreamError as exc:
            log.info("explorer token lookup failed for %s: %s", address, exc)
        if token is None or token.decimals is None:
            token = self._token_from_rpc(address) or token
        self._tokens[address] = token
        return token

    def _token_from_rpc(self, address: str) -> TokenInfo | None:
        """Read symbol() and decimals() with eth_call; None if the contract has neither."""
        try:
            decimals = int(self.ctx.rpc.call(address, ERC20_DECIMALS), 16)
        except (UpstreamError, ValueError):
            return None
        symbol = None
        with contextlib.suppress(UpstreamError, ValueError):
            symbol = _decode_string(self.ctx.rpc.call(address, ERC20_SYMBOL))
        return TokenInfo(address=address, symbol=symbol, decimals=decimals)

    # -- failure ----------------------------------------------------------------------------

    def _failure(self, data: _Collected, sources: SourceRegistry, gaps: list[Gap]) -> FailureFacts:
        tx = data.tx
        revert, how, revert_sources = self._revert(data, sources, gaps)
        explorer_result = data.explorer_tx.result if data.explorer_tx else None
        used_all_gas = bool(tx.gas_used and tx.gas_limit and tx.gas_used >= tx.gas_limit)
        out_of_gas = used_all_gas or "out of gas" in (explorer_result or "").lower()
        failed_calls = [
            InternalCallFacts(
                type=call.type,
                sender=call.sender,
                to=call.to,
                value=call.value,
                success=call.success,
                error=call.error,
            )
            for call in data.internal_calls or []
            # "Parent reverted" frames are casualties of the real failure, not its cause.
            if not call.success and call.error != "Parent reverted"
        ]
        return FailureFacts(
            explorer_result=explorer_result,
            revert=revert,
            revert_source=how,
            out_of_gas=out_of_gas,
            failed_internal_calls=failed_calls,
            sources=[data.tx_source, *revert_sources],
        )

    def _revert(
        self, data: _Collected, sources: SourceRegistry, gaps: list[Gap]
    ) -> tuple[DecodedRevert | None, str | None, list[str]]:
        tx = data.tx
        index = self._revert_index(tx.to)
        reported = data.explorer_tx.revert if data.explorer_tx else None
        if reported is not None and reported.raw:
            decoded = decode_revert(index, reported.raw)
            return (
                decoded,
                "revert data reported by the explorer",
                self._abi_source(decoded, sources),
            )
        if reported is not None and reported.signature:
            decoded = _revert_from_explorer(reported.signature, reported.selector, reported.params)
            if decoded.kind is RevertKind.CUSTOM_ERROR and decoded.selector:
                # Prefer our own ABI so the error links to its definition when we have it.
                ours = decode_revert(index, decoded.selector)
                if ours.kind is RevertKind.CUSTOM_ERROR and not decoded.params:
                    decoded = ours
            return (
                decoded,
                "revert reason decoded by the explorer",
                self._abi_source(decoded, sources),
            )
        replayed = self._replay(tx, index)
        if replayed is not None:
            gaps.append(
                Gap(
                    topic="revert",
                    detail="Revert reason was reproduced by re-running the call on the state "
                    "of the previous block; transactions earlier in the same block are not "
                    "included, so the original reason could differ.",
                )
            )
            return replayed, "re-executed with eth_call at the previous block", []
        gaps.append(
            Gap(
                topic="revert",
                detail="The revert reason is not available: the explorer did not report it and "
                "re-running the call needs an archive RPC node. Point rpc.url at an archive "
                "node (or a debug_traceTransaction-capable one) to recover it.",
            )
        )
        return None, None, []

    def _revert_index(self, address: str | None) -> AbiIndex:
        index = AbiIndex()
        if address:
            index.merge(self.ctx.resolver.resolve(address).index)
        return index.merge(self.ctx.resolver.repository_fallback())

    def _replay(self, tx: Transaction, index: AbiIndex) -> DecodedRevert | None:
        if not tx.to or not tx.block_number:
            return None
        try:
            self.ctx.rpc.call(
                tx.to, tx.input, block=hex(tx.block_number - 1), sender=tx.sender, value=tx.value
            )
        except RpcError as exc:
            if exc.data is not None:
                return decode_revert(index, exc.data)
            log.info("replay did not return revert data: %s", exc)
        except UpstreamError as exc:
            log.info("replay failed: %s", exc)
        return None


# -- helpers ----------------------------------------------------------------------------------


def _add_provenance(provenance: AbiProvenance, sources: SourceRegistry) -> str:
    assert provenance.url is not None
    name = provenance.contract_name or provenance.contract_address or "contract"
    if provenance.origin is AbiOrigin.EXPLORER:
        return sources.add(SourceKind.ABI, f"Verified source and ABI of {name}", provenance.url)
    return sources.add(SourceKind.REPOSITORY, f"Source of {name} in repository", provenance.url)


def _revert_from_explorer(
    signature: str, selector: str | None, params: list[dict[str, object]]
) -> DecodedRevert:
    name = signature.split("(", 1)[0]
    values = [param.get("value") for param in params]
    provenance = AbiProvenance(origin=AbiOrigin.EXPLORER, detail="decoded by the explorer")
    if name == "Error" and values:
        return DecodedRevert(
            kind=RevertKind.ERROR_STRING,
            raw=selector or "0x08c379a0",
            name="Error",
            signature="Error(string)",
            selector=selector,
            message=str(values[0]),
            provenance=provenance,
        )
    if name == "Panic" and values:
        code = int(str(values[0]), 0)
        return DecodedRevert(
            kind=RevertKind.PANIC,
            raw=selector or "0x4e487b71",
            name="Panic",
            signature="Panic(uint256)",
            selector=selector,
            panic_code=code,
            message=PANIC_CODES.get(code, "unknown panic code"),
            provenance=provenance,
        )
    return DecodedRevert(
        kind=RevertKind.CUSTOM_ERROR,
        raw=selector or "0x",
        name=name,
        signature=signature.replace(" ", ""),
        selector=selector,
        params=[
            DecodedParam(
                name=str(p.get("name", "")), type=str(p.get("type", "")), value=p.get("value")
            )
            for p in params
        ],
        provenance=provenance,
    )


def _party(info: AddressInfo) -> Party:
    implementation = info.implementations[0] if info.implementations else None
    note = None
    if info.proxy_type == "eip7702":
        note = (
            "Externally owned account (a user wallet) with an EIP-7702 code delegation. "
            "The explorer flags it as a contract, but a person's key signed this transaction."
        )
    return Party(
        address=info.address,
        label=info.name,
        is_contract=info.is_contract,
        verified=info.is_verified,
        implementation=implementation.address if implementation else None,
        implementation_label=implementation.name if implementation else None,
        third_party_tags=info.tags,
        flagged_as_scam=info.is_scam,
        note=note,
    )


def _kind(tx: Transaction, target: AddressInfo | None) -> TxKind:
    if tx.to is None:
        return TxKind.CONTRACT_CREATION
    if tx.input in ("0x", "") and not (target and target.is_contract):
        return TxKind.NATIVE_TRANSFER
    return TxKind.CONTRACT_CALL


def _related_fee(item: RelatedTransaction, decimals: int, symbol: str) -> Amount | None:
    """Fee of a neighbouring transaction, in the asset it was actually paid in."""
    if item.fee is None:
        return None
    if item.fee_token_symbol:
        return format_amount(item.fee, item.fee_token_decimals, item.fee_token_symbol)
    if item.fee_token_unknown:
        return format_amount(item.fee, None, "an unidentified fee token")
    return format_amount(item.fee, decimals, symbol)


def _value_outcome(tx: Transaction) -> ValueOutcome:
    if not tx.value:
        return ValueOutcome.NONE
    if tx.status is TxStatus.SUCCESS:
        return ValueOutcome.TRANSFERRED
    if tx.status is TxStatus.FAILED:
        return ValueOutcome.RETURNED
    return ValueOutcome.NOT_SETTLED


def _tip(tx: Transaction) -> int | None:
    if tx.gas_price is None or tx.base_fee is None:
        return None
    return max(tx.gas_price - tx.base_fee, 0)


def _gwei(wei: int | None) -> str | None:
    if wei is None:
        return None
    return format_units(wei, 9, grouping=False)


def _decode_string(hex_data: str) -> str | None:
    raw = bytes.fromhex(hex_data.removeprefix("0x"))
    try:
        return str(abi_decode(["string"], raw)[0])
    except (DecodingError, ValueError):
        # Some old tokens (MKR, SAI) return their symbol as bytes32 instead of a string.
        return raw.rstrip(b"\x00").decode("utf-8", errors="ignore") or None


def _dedupe(gaps: list[Gap]) -> list[Gap]:
    return list({(gap.topic, gap.detail): gap for gap in gaps}.values())

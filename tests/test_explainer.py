import httpx
import pytest
from cases import CASES

from anychain.abi.decoder import AbiOrigin, RevertKind
from anychain.config import NetworkConfig
from anychain.context import ChainContext
from anychain.explainer import TransactionExplainer
from anychain.facts import SourceKind, TransactionFacts, TxKind
from anychain.http import HttpClient
from anychain.render import render_facts
from anychain.repository import RepositoryCatalog


def explain(config: NetworkConfig, http: HttpClient, case: str) -> TransactionFacts:
    context = ChainContext.build(config, http=http, repositories=RepositoryCatalog([]))
    return TransactionExplainer(context).explain(CASES[case])


@pytest.mark.parametrize("case", ["t1_eth_transfer"])
def test_native_transfer(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    facts = explain(ethereum, http, case)
    assert facts.kind is TxKind.NATIVE_TRANSFER
    assert facts.call is None and facts.events == []
    assert facts.value.formatted == "0.49638602 ETH"
    (transfer,) = facts.transfers
    assert (transfer.standard, transfer.via) == ("native", "transaction value")
    assert facts.sender.flagged_as_scam
    assert any("Phishing" in tag for tag in facts.sender.third_party_tags)
    assert facts.sources[0].kind is SourceKind.EXPLORER


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_erc20_transfer(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    facts = explain(ethereum, http, case)
    assert facts.kind is TxKind.CONTRACT_CALL
    assert facts.call is not None and facts.call.function == "transfer"
    assert facts.call.decoded_with is AbiOrigin.EXPLORER  # via the USDC proxy implementation
    (transfer,) = facts.transfers
    assert transfer.standard == "ERC-20"
    assert transfer.amount is not None and transfer.amount.formatted == "50 USDC"
    assert transfer.recipient == "0xd4daff38f88e23dddb8a4bcfa0df380206710388"
    assert facts.target is not None and facts.target.implementation is not None


@pytest.mark.parametrize("case", ["t3_uniswap_swap"])
def test_swap(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    facts = explain(ethereum, http, case)
    assert facts.call is not None and facts.call.function == "swapExactETHForTokens"
    assert [event.name for event in facts.events] == [
        "Deposit",
        "Transfer",
        "Transfer",
        "Sync",
        "Swap",
    ]
    standards = [(t.standard, t.via) for t in facts.transfers]
    assert standards[0] == ("native", "transaction value")
    assert ("native", "internal call #2") in standards
    erc20 = [t for t in facts.transfers if t.standard == "ERC-20"]
    assert any(t.amount and t.amount.symbol == "WETH" for t in erc20)
    assert facts.internal_call_count == 7
    assert facts.gaps == []


@pytest.mark.parametrize("case", ["f1_slippage"])
def test_failed_with_reason_string(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    facts = explain(ethereum, http, case)
    assert facts.status == "failed"
    assert facts.failure is not None and facts.failure.revert is not None
    assert facts.failure.revert.kind is RevertKind.ERROR_STRING
    assert facts.failure.revert.message == "UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT"
    assert not facts.failure.out_of_gas
    assert facts.sender.note is not None and "EIP-7702" in facts.sender.note
    assert facts.fee is not None and facts.fee.raw > 0


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_failed_with_custom_error(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    facts = explain(ethereum, http, case)
    assert facts.failure is not None and facts.failure.revert is not None
    assert facts.failure.revert.kind is RevertKind.CUSTOM_ERROR
    assert facts.failure.revert.name == "RelayFilled"
    assert facts.call is not None and facts.call.function == "fillRelay"
    assert facts.target is not None and facts.target.implementation_label == "Ethereum_SpokePool"
    (failed,) = facts.failure.failed_internal_calls
    assert failed.type == "delegatecall"


@pytest.mark.parametrize("case", ["f3_unverified_contract"])
def test_unverified_contract_is_reported_as_gap(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    facts = explain(ethereum, http, case)
    assert facts.call is not None and facts.call.function is None
    assert facts.call.selector == "0x4d819a2a"
    assert facts.failure is not None and facts.failure.revert is not None
    assert facts.failure.revert.message == "insufficient balance"
    assert any(gap.topic == "abi" and "No ABI found" in gap.detail for gap in facts.gaps)
    text = render_facts(facts)
    assert "unknown function" in text and "What is unknown" in text


class ExplorerDown(httpx.BaseTransport):
    """Fails every explorer request, passes the rest through (to the cassette)."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "eth.blockscout.com":
            return httpx.Response(503, text="maintenance")
        return self.inner.handle_request(request)


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_falls_back_to_rpc_when_explorer_is_down(
    case: str, ethereum: NetworkConfig, cassette: httpx.BaseTransport
) -> None:
    with HttpClient(transport=ExplorerDown(cassette), max_retries=0) as http:
        facts = explain(ethereum, http, case)
    assert facts.sources[0].kind is SourceKind.RPC
    assert any(gap.topic == "explorer" for gap in facts.gaps)
    assert facts.internal_call_count is None
    # Without the explorer the standard ERC-20 ABI and eth_call metadata still work.
    (transfer,) = facts.transfers
    assert transfer.amount is not None and transfer.amount.formatted == "50 USDC"
    assert facts.call is not None and facts.call.decoded_with is AbiOrigin.STANDARD


def test_rejects_malformed_hash(ethereum: NetworkConfig) -> None:
    context = ChainContext.build(ethereum, repositories=RepositoryCatalog([]))
    with pytest.raises(ValueError, match="not a transaction hash"):
        TransactionExplainer(context).explain("0x1234")

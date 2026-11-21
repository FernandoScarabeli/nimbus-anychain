import json

import httpx
import pytest
from cases import CASES
from eth_abi import encode

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.config import NetworkConfig
from anychain.context import ChainContext
from anychain.diagnosis import Category, Confidence, classify_text, diagnose
from anychain.explainer import TransactionExplainer
from anychain.facts import (
    CallFacts,
    FailureFacts,
    Party,
    TransactionFacts,
    TxKind,
    format_amount,
)
from anychain.http import HttpClient
from anychain.repository import RepositoryCatalog
from anychain.sources.rpc import RpcClient

SENDER = "0x" + "a1" * 20
ROUTER = "0x" + "b2" * 20
TOKEN = "0x" + "c3" * 20


def facts_with(
    revert: DecodedRevert | None,
    *,
    out_of_gas: bool = False,
    call: CallFacts | None = None,
    status: str = "failed",
) -> TransactionFacts:
    return TransactionFacts(
        network="Test",
        chain_id=1,
        hash="0x" + "00" * 32,
        status=status,
        kind=TxKind.CONTRACT_CALL,
        block_number=1,
        timestamp=None,
        sender=Party(address=SENDER),
        target=Party(address=ROUTER, is_contract=True),
        value=format_amount(0, 18, "ETH"),
        fee=format_amount(10**15, 18, "ETH"),
        gas_used=100_000,
        gas_limit=100_000 if out_of_gas else 200_000,
        gas_price_gwei="1",
        nonce=1,
        call=call,
        failure=FailureFacts(revert=revert, out_of_gas=out_of_gas) if status == "failed" else None,
    )


def error_string(message: str) -> DecodedRevert:
    return DecodedRevert(kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message=message)


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT", Category.SLIPPAGE),
        ("Too little received", Category.SLIPPAGE),
        ("ERC20: transfer amount exceeds balance", Category.INSUFFICIENT_BALANCE),
        ("ERC20: insufficient allowance", Category.INSUFFICIENT_ALLOWANCE),
        ("TransferHelper: TRANSFER_FROM_FAILED", Category.TOKEN_TRANSFER_FAILED),
        ("STF", Category.TOKEN_TRANSFER_FAILED),
        ("Ownable: caller is not the owner", Category.PERMISSION),
        ("OwnableUnauthorizedAccount", Category.PERMISSION),
        ("UniswapV2Router: EXPIRED", Category.DEADLINE),
        ("Pausable: paused", Category.PAUSED),
        ("RelayFilled", Category.ALREADY_PROCESSED),
        ("ECDSAInvalidSignature", Category.INVALID_SIGNATURE),
        ("UniswapV2Library: INSUFFICIENT_LIQUIDITY", Category.INSUFFICIENT_LIQUIDITY),
        ("something specific happened", None),
    ],
)
def test_classify_text(text: str, category: Category | None) -> None:
    assert classify_text(text) == category


def test_successful_transaction_has_no_diagnosis() -> None:
    assert diagnose(facts_with(None, status="success")) is None


def test_out_of_gas() -> None:
    diagnosis = diagnose(
        facts_with(DecodedRevert(kind=RevertKind.EMPTY, raw="0x"), out_of_gas=True)
    )
    assert diagnosis is not None
    assert diagnosis.category is Category.OUT_OF_GAS
    assert diagnosis.confidence is Confidence.HIGH
    assert any("gas limit" in step.lower() for step in diagnosis.next_steps)


def test_panic_overflow_and_unknown_selector() -> None:
    panic = DecodedRevert(kind=RevertKind.PANIC, raw="0x4e487b71", panic_code=0x11, message="x")
    diagnosis = diagnose(facts_with(panic))
    assert diagnosis is not None and diagnosis.category is Category.ARITHMETIC

    unknown = DecodedRevert(
        kind=RevertKind.UNKNOWN_SELECTOR, raw="0xdeadbeef", selector="0xdeadbeef"
    )
    diagnosis = diagnose(facts_with(unknown))
    assert diagnosis is not None and diagnosis.category is Category.UNKNOWN_CUSTOM_ERROR
    assert diagnosis.confidence is Confidence.LOW


def test_missing_revert_data_is_unknown() -> None:
    diagnosis = diagnose(facts_with(None))
    assert diagnosis is not None and diagnosis.category is Category.UNKNOWN


def test_unrecognized_message_is_reported_as_such() -> None:
    diagnosis = diagnose(facts_with(error_string("strategy cooldown")))
    assert diagnosis is not None
    assert diagnosis.category is Category.UNRECOGNIZED_REASON
    assert '"strategy cooldown"' in diagnosis.evidence[0]


def test_fee_paid_is_always_in_evidence() -> None:
    diagnosis = diagnose(facts_with(error_string("Pausable: paused")))
    assert diagnosis is not None
    assert any("0.001 ETH" in line for line in diagnosis.evidence)


def test_balance_failure_reads_current_state_with_eth_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        data = body["params"][0]["data"]
        value = 10**18 if data.startswith("0x70a08231") else 0  # balanceOf / allowance
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": "0x" + encode(["uint256"], [value]).hex(),
            },
        )

    call = CallFacts(
        contract=ROUTER,
        function="swapExactTokensForTokens",
        arguments={"amountIn": 5 * 10**18, "path": [TOKEN, "0x" + "d4" * 20]},
    )
    rpc = RpcClient("https://rpc.test", HttpClient(transport=httpx.MockTransport(handler)))
    diagnosis = diagnose(facts_with(error_string("insufficient balance"), call=call), rpc)
    assert diagnosis is not None
    balance, allowance = diagnosis.state_checks
    assert "NOT enough" in balance.result and balance.block == "latest"
    assert "NOT enough" in allowance.result
    assert "not the state when the transaction ran" in balance.note


@pytest.mark.parametrize(
    ("case", "category"),
    [
        ("f1_slippage", Category.SLIPPAGE),
        ("f2_custom_error_proxy", Category.ALREADY_PROCESSED),
        ("f3_unverified_contract", Category.INSUFFICIENT_BALANCE),
    ],
)
def test_real_failures(
    case: str, category: Category, ethereum: NetworkConfig, http: HttpClient
) -> None:
    context = ChainContext.build(ethereum, http=http, repositories=RepositoryCatalog([]))
    facts = TransactionExplainer(context).explain(CASES[case])
    diagnosis = diagnose(facts, context.rpc, context.explorer)
    assert diagnosis is not None and diagnosis.category is category
    assert diagnosis.next_steps
    if case == "f3_unverified_contract":
        assert any("no available ABI" in cause for cause in diagnosis.likely_causes)

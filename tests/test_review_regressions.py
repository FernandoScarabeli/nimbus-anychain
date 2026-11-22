"""Regression tests for problems found in an external review of the assistant.

Each test reproduces one reported scenario: a private RPC URL leaking, reverted or pending value
shown as transferred, transferFrom checking the wrong account, uint256 precision, a chain id
that does not match the config, silently truncated pagination, over-eager "retry" detection,
and answers that state amounts or outcomes the facts do not support.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cases import CASES
from conftest import CASSETTES, ReplayTransport
from eth_abi.abi import encode

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.assistant import Assistant
from anychain.config import NetworkConfig, RpcConfig
from anychain.context import ChainContext
from anychain.diagnosis import Category, diagnose
from anychain.errors import ChainMismatchError, UpstreamError
from anychain.explainer import TransactionExplainer
from anychain.facts import (
    CallFacts,
    FailureFacts,
    Party,
    SourceKind,
    TransactionFacts,
    TxKind,
    ValueOutcome,
    format_amount,
)
from anychain.http import HttpClient, public_url
from anychain.llm.base import Completion, Message
from anychain.observability import setup_logging
from anychain.prompt import check_answer, system_prompt
from anychain.render import render_facts
from anychain.repository import RepositoryCatalog
from anychain.sources.blockscout import MAX_PAGES, BlockscoutClient
from anychain.sources.rpc import RpcClient

SECRET = "sk-live-0123456789abcdef"
PRIVATE_RPC = f"https://user:{SECRET}@rpc.example.com/v2/{SECRET}?apikey={SECRET}"
PUBLIC_RPC = "https://eth.drpc.org/"

Patch = Callable[[httpx.Request, Any], Any]


def cassette(name: str) -> ReplayTransport:
    return ReplayTransport(json.loads((CASSETTES / f"{name}.json").read_text()))


class Patched(httpx.BaseTransport):
    """Replays a cassette, optionally rewriting requests and responses for a scenario."""

    def __init__(
        self,
        inner: httpx.BaseTransport,
        patch: Patch | None = None,
        explorer_down: bool = False,
        rpc_host: str | None = None,
    ) -> None:
        self.inner = inner
        self.patch = patch
        self.explorer_down = explorer_down
        self.rpc_host = rpc_host

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self.explorer_down and request.url.host == "eth.blockscout.com":
            return httpx.Response(503, text="maintenance")
        if self.rpc_host and request.url.host == self.rpc_host:
            # The private endpoint serves the same data as the public node in the cassette.
            request = httpx.Request("POST", PUBLIC_RPC, content=request.content)
        try:
            response = self.inner.handle_request(request)
        except AssertionError:
            # Synthetic scenarios reach a few lookups the recording never made (for example
            # the ABI of a plain wallet): the explorer answers "not found", the node an error.
            if request.method == "GET":
                return httpx.Response(404, json={"message": "Not found"})
            call = json.loads(request.content)
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": call["id"]}
            if call["method"] == "eth_chainId":
                reply["result"] = "0x1"
            else:
                reply["error"] = {"code": -32000, "message": "not recorded"}
            return httpx.Response(200, json=reply)
        if self.patch is None:
            return response
        body = self.patch(request, response.json())
        return httpx.Response(response.status_code, json=body)


class FakeLLM:
    provider = "fake"
    model = "fake-1"

    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.calls: list[list[Message]] = []

    def complete(self, system: str, messages: list[Message]) -> Completion:
        self.calls.append(messages)
        return Completion(text=self.answers.pop(0), provider=self.provider, model=self.model)


def context_for(config: NetworkConfig, transport: httpx.BaseTransport) -> ChainContext:
    http = HttpClient(transport=transport, max_retries=0, sleep=lambda _: None)
    return ChainContext.build(config, http=http, repositories=RepositoryCatalog([]))


def explain(config: NetworkConfig, transport: httpx.BaseTransport, case: str) -> TransactionFacts:
    return TransactionExplainer(context_for(config, transport)).explain(CASES[case])


# -- 1. a private RPC URL never leaves the client ---------------------------------------------


@pytest.fixture
def jsonl_logs(tmp_path: Path) -> Iterator[Path]:
    logger = logging.getLogger("anychain")
    saved = (list(logger.handlers), logger.level, logger.propagate)
    setup_logging(log_dir=tmp_path)
    yield tmp_path / "anychain.jsonl"
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
    for handler in saved[0]:
        logger.addHandler(handler)
    logger.setLevel(saved[1])
    logger.propagate = saved[2]


def test_public_url_drops_credentials_path_and_query() -> None:
    assert public_url(PRIVATE_RPC) == "https://rpc.example.com"
    assert public_url("https://eth-mainnet.g.alchemy.com/v2/abc") == (
        "https://eth-mainnet.g.alchemy.com"
    )
    assert public_url("http://localhost:8545") == "http://localhost:8545"


def test_private_rpc_url_stays_out_of_sources_traces_logs_and_llm_context(
    ethereum: NetworkConfig, jsonl_logs: Path
) -> None:
    config = ethereum.model_copy(update={"rpc": RpcConfig.model_validate({"url": PRIVATE_RPC})})
    transport = Patched(
        cassette("t2_usdc_transfer"), explorer_down=True, rpc_host="rpc.example.com"
    )
    llm = FakeLLM(["**Summary** 50 USDC were sent [S1]."])
    assistant = Assistant(context_for(config, transport), llm)
    report = assistant.analyze(CASES["t2_usdc_transfer"]).report

    # The RPC fallback really ran and is cited by its public identity.
    assert report.facts.sources[0].kind is SourceKind.RPC
    assert report.facts.sources[0].url == "https://rpc.example.com"
    destinations = {
        "report (sources, gaps, trace)": report.model_dump_json(),
        "LLM context": json.dumps([m.content for m in llm.calls[0]]),
        "JSON lines log": jsonl_logs.read_text(),
    }
    assert any(e.details.get("url") == "https://rpc.example.com" for e in report.trace)
    for where, text in destinations.items():
        assert SECRET not in text, f"secret leaked into the {where}"
        assert "/v2/" not in text or "rpc.example.com/v2" not in text, where


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(500, text=f"upstream error for {request.url}"),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError(f"cannot reach {request.url}")),
    ],
    ids=["http-error-echoing-the-url", "transport-error"],
)
def test_rpc_errors_do_not_carry_the_secret(respond: Callable[[httpx.Request], Any]) -> None:
    http = HttpClient(transport=httpx.MockTransport(respond), max_retries=0)
    rpc = RpcClient(PRIVATE_RPC, http)
    with pytest.raises(UpstreamError) as caught:
        rpc.code("0x" + "11" * 20)
    assert SECRET not in str(caught.value) and SECRET not in caught.value.url
    assert "rpc.example.com" in str(caught.value)


# -- 2. reverted or pending value is not a transfer -------------------------------------------


def _set_status(status: str | None) -> Patch:
    def patch(request: httpx.Request, body: Any) -> Any:
        if request.url.path.endswith(CASES["t1_eth_transfer"]):
            body = {**body, "status": status, "result": "Reverted" if status else "pending"}
            if status == "error":
                body["revert_reason"] = {"raw": "0x"}  # reverted without a reason
        return body

    return patch


def test_successful_native_transfer_is_marked_transferred(ethereum: NetworkConfig) -> None:
    facts = explain(ethereum, cassette("t1_eth_transfer"), "t1_eth_transfer")
    assert facts.value_outcome is ValueOutcome.TRANSFERRED
    (transfer,) = facts.transfers
    assert transfer.amount is not None and transfer.amount.formatted == "0.49638602 ETH"


@pytest.mark.parametrize(
    ("status", "outcome", "rendered"),
    [
        ("error", ValueOutcome.RETURNED, "reverted: not transferred"),
        (None, ValueOutcome.NOT_SETTLED, "pending: not transferred yet"),
    ],
)
def test_reverted_or_pending_value_is_not_listed_as_transferred(
    ethereum: NetworkConfig, status: str | None, outcome: ValueOutcome, rendered: str
) -> None:
    transport = Patched(cassette("t1_eth_transfer"), _set_status(status))
    facts = explain(ethereum, transport, "t1_eth_transfer")
    assert facts.status == ("failed" if status else "pending")
    assert facts.transfers == []
    assert facts.value.formatted == "0.49638602 ETH"  # what was attached, kept for reference
    assert facts.value_outcome is outcome
    assert rendered in render_facts(facts)
    if status == "error":
        assert facts.fee is not None and facts.fee.raw > 0  # only the fee was paid


def test_prompt_explains_value_outcome() -> None:
    prompt = system_prompt()
    assert '"value_outcome" is "returned"' in prompt
    assert '"transfers" lists only movements that took effect' in prompt


# -- 3. transferFrom checks the holder and the operator's allowance ---------------------------

HOLDER = "0x" + "a1" * 20
OPERATOR = "0x" + "b2" * 20
RECIPIENT = "0x" + "d4" * 20
TOKEN = "0x" + "c3" * 20


def token_facts(function: str, arguments: dict[str, Any], sender: str) -> TransactionFacts:
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="ERC20: insufficient allowance"
    )
    return TransactionFacts(
        network="Test",
        chain_id=1,
        hash="0x" + "00" * 32,
        status="failed",
        kind=TxKind.CONTRACT_CALL,
        block_number=1,
        timestamp=None,
        sender=Party(address=sender),
        target=Party(address=TOKEN, is_contract=True),
        value=format_amount(0, 18, "ETH"),
        fee=format_amount(10**15, 18, "ETH"),
        gas_used=50_000,
        gas_limit=100_000,
        gas_price_gwei="1",
        nonce=1,
        call=CallFacts(contract=TOKEN, function=function, arguments=arguments),
        failure=FailureFacts(revert=revert),
    )


def recording_rpc(
    balances: dict[str, int], allowances: dict[tuple[str, str], int]
) -> tuple[RpcClient, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        data: str = body["params"][0]["data"]
        seen.append(data)
        words = [data[10 + i : 74 + i] for i in range(0, len(data) - 10, 64)]
        accounts = ["0x" + word[-40:] for word in words]
        if data.startswith("0x70a08231"):
            value = balances.get(accounts[0], 0)
        else:
            value = allowances.get((accounts[0], accounts[1]), 0)
        result = "0x" + encode(["uint256"], [value]).hex()
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    http = HttpClient(transport=httpx.MockTransport(handler), max_retries=0)
    return RpcClient("https://rpc.test", http), seen


@pytest.mark.parametrize(
    "arguments",
    [
        {"from": HOLDER, "to": RECIPIENT, "value": 5 * 10**18},
        {"src": HOLDER, "dst": RECIPIENT, "wad": 5 * 10**18},  # WETH9 names
    ],
    ids=["openzeppelin", "weth9"],
)
def test_transfer_from_checks_holder_balance_and_operator_allowance(
    arguments: dict[str, Any],
) -> None:
    rpc, seen = recording_rpc({HOLDER: 10 * 10**18, OPERATOR: 0}, {(HOLDER, OPERATOR): 10**18})
    diagnosis = diagnose(token_facts("transferFrom", arguments, sender=OPERATOR), rpc)
    assert diagnosis is not None and diagnosis.category is Category.INSUFFICIENT_ALLOWANCE

    holder_word = HOLDER[2:].rjust(64, "0")
    operator_word = OPERATOR[2:].rjust(64, "0")
    assert seen == [
        "0x70a08231" + holder_word,  # balanceOf(from), not balanceOf(msg.sender)
        "0xdd62ed3e" + holder_word + operator_word,  # allowance(from, msg.sender)
    ]
    balance, allowance = diagnosis.state_checks
    assert "token holder (from)" in balance.description and "(enough" in balance.result
    assert "caller" in allowance.description and "NOT enough" in allowance.result


def test_direct_transfer_checks_only_the_sender_balance() -> None:
    rpc, seen = recording_rpc({OPERATOR: 0}, {})
    facts = token_facts("transfer", {"to": RECIPIENT, "value": 7}, sender=OPERATOR)
    diagnosis = diagnose(facts, rpc)
    assert diagnosis is not None
    assert seen == ["0x70a08231" + OPERATOR[2:].rjust(64, "0")]


# -- 8. amounts keep every uint256 digit ------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "decimals", "expected"),
    [
        (12345678901234567890123456789, 0, "12,345,678,901,234,567,890,123,456,789 TKN"),
        (12345678901234567890123456789, 18, "12,345,678,901.234567890123456789 TKN"),
        (2**256 - 1, 18, None),
        (50_000_000, 6, "50 TKN"),
        (1, 18, "0.000000000000000001 TKN"),
    ],
)
def test_format_amount_is_exact_for_uint256(raw: int, decimals: int, expected: str | None) -> None:
    text = format_amount(raw, decimals, "TKN").formatted
    if expected is not None:
        assert text == expected
    else:  # every one of the 78 digits survives
        assert text.removesuffix(" TKN").replace(",", "").replace(".", "") == str(raw)


# -- 5. the RPC node must serve the chain the config declares ---------------------------------


def test_rpc_on_another_chain_is_rejected(ethereum: NetworkConfig) -> None:
    config = ethereum.model_copy(update={"chain_id": 99})
    transport = Patched(cassette("t2_usdc_transfer"), explorer_down=True)
    with pytest.raises(ChainMismatchError, match="serves chain 1.*declares chain_id 99"):
        explain(config, transport, "t2_usdc_transfer")


def test_unreadable_chain_id_becomes_a_gap(ethereum: NetworkConfig) -> None:
    class ChainIdFails(Patched):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and b"eth_chainId" in request.content:
                return httpx.Response(500, text="method not allowed")
            return super().handle_request(request)

    transport = ChainIdFails(cassette("t2_usdc_transfer"), explorer_down=True)
    facts = explain(ethereum, transport, "t2_usdc_transfer")
    assert facts.transfers  # the analysis still completes
    assert any(gap.topic == "network" and "eth_chainId" in gap.detail for gap in facts.gaps)


# -- 7. truncated pagination is never silent --------------------------------------------------


def endless_pages(path_suffix: str) -> Patch:
    def patch(request: httpx.Request, body: Any) -> Any:
        if request.url.path.endswith(path_suffix):
            return {**body, "next_page_params": {"index": len(request.url.params) + 1}}
        return body

    return patch


class FirstPageForAll(Patched):
    """Serves the cassette's first page for every page request (cassettes have one page)."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.params and "/transactions/0x" in request.url.path:
            request = httpx.Request("GET", request.url.copy_with(params=None))
        return super().handle_request(request)


def test_blockscout_client_flags_unread_pages(
    ethereum: NetworkConfig,
) -> None:
    transport = FirstPageForAll(cassette("t2_usdc_transfer"), endless_pages("/logs"))
    explorer = BlockscoutClient(ethereum.explorer.base, HttpClient(transport=transport))
    logs = explorer.logs(CASES["t2_usdc_transfer"])
    assert logs.truncated and len(logs) == MAX_PAGES  # one log per page


def test_truncated_logs_are_completed_from_the_receipt(ethereum: NetworkConfig) -> None:
    transport = FirstPageForAll(cassette("t2_usdc_transfer"), endless_pages("/logs"))
    facts = explain(ethereum, transport, "t2_usdc_transfer")
    assert len(facts.events) == 1  # from the RPC receipt, not ten copies of page one
    assert not any(gap.topic == "events" for gap in facts.gaps)


def test_truncated_internal_calls_become_a_gap(ethereum: NetworkConfig) -> None:
    transport = FirstPageForAll(
        cassette("t3_uniswap_swap"), endless_pages("/internal-transactions")
    )
    facts = explain(ethereum, transport, "t3_uniswap_swap")
    gaps = [gap.detail for gap in facts.gaps if gap.topic == "internal calls"]
    assert gaps and "Only the first" in gaps[0]


# -- 6. same method is not the same call ------------------------------------------------------

USDC_RECIPIENT = "d4daff38f88e23dddb8a4bcfa0df380206710388"


def with_related_input(make_input: Callable[[str], str]) -> Patch:
    """Give nonce 536 (an earlier USDC transfer by the same sender) the calldata it returns."""
    original: dict[str, str] = {}

    def patch(request: httpx.Request, body: Any) -> Any:
        if request.url.path.endswith(CASES["t2_usdc_transfer"]):
            original["input"] = body["raw_input"]
        if request.url.path.endswith("/transactions") and "/addresses/" in request.url.path:
            for item in body["items"]:
                if item["nonce"] == 536:
                    item["raw_input"] = make_input(original["input"])
        return body

    return patch


def transfer_input(recipient: str, amount: int) -> str:
    return "0xa9059cbb" + encode(["address", "uint256"], ["0x" + recipient, amount]).hex()


@pytest.mark.parametrize(
    ("make_input", "same", "differing"),
    [
        (lambda own: own, True, []),
        (lambda own: transfer_input("ee" * 20, 50_000_000), False, ["to"]),
        (lambda own: transfer_input(USDC_RECIPIENT, 60_000_000), False, ["value"]),
    ],
    ids=["identical", "other-recipient", "other-amount"],
)
def test_related_call_compares_arguments(
    ethereum: NetworkConfig,
    make_input: Callable[[str], str],
    same: bool,
    differing: list[str],
) -> None:
    transport = Patched(cassette("t2_usdc_transfer"), with_related_input(make_input))
    facts = explain(ethereum, transport, "t2_usdc_transfer")
    (earlier,) = [r for r in facts.related if r.nonce == 536]
    assert earlier.same_method
    assert earlier.same_arguments is same
    assert earlier.differing_arguments == differing


def test_related_call_without_calldata_is_not_compared(ethereum: NetworkConfig) -> None:
    facts = explain(ethereum, cassette("t2_usdc_transfer"), "t2_usdc_transfer")
    (earlier,) = [r for r in facts.related if r.nonce == 536]
    assert earlier.same_method and earlier.same_arguments is None


def test_prompt_only_calls_a_retry_when_arguments_match() -> None:
    prompt = system_prompt()
    assert '"same_arguments" is true' in prompt
    assert "not a retry" in prompt
    assert "same_call" not in prompt


# -- 4. answers are checked against amounts and status ----------------------------------------

CONTEXT = {
    "transaction": {
        "status": "success",
        "value": {"formatted": "0.49638602 ETH"},
        "fee": {"formatted": "0.0000030692233054 ETH"},
        "transfers": [{"amount": {"formatted": "50 USDC"}}],
    }
}


@pytest.mark.parametrize(
    ("answer", "unknown"),
    [
        ("The sender sent 500 USDC [S1].", ["500 USDC"]),
        ("The sender sent 50 USDC [S1].", []),
        ("O remetente enviou 50,00 USDC [S1].", []),
        ("Value: about 0,4964 ETH; fee 0.0000030692233054 ETH [S1].", []),
        ("It cost 1.5 ETH and 12 gwei [S1].", ["1.5 ETH"]),
        ("`500 USDC` is the example in the docs [S1].", []),
    ],
)
def test_answer_amounts_must_match_the_facts(answer: str, unknown: list[str]) -> None:
    check = check_answer(answer, CONTEXT, [])
    assert check.unknown_amounts == unknown
    assert bool(unknown) == any("amounts that are not in the facts" in w for w in check.warnings)


@pytest.mark.parametrize(
    ("status", "answer", "flagged"),
    [
        ("failed", "The transfer succeeded and the recipient got the funds [S1].", True),
        ("failed", "A transação foi concluída com sucesso [S1].", True),
        ("failed", "The transaction failed; nothing moved [S1].", False),
        ("failed", "A later retry succeeded [S3].", False),
        ("pending", "The payment went through [S1].", True),
        ("success", "The transfer succeeded [S1].", False),
    ],
)
def test_answer_cannot_contradict_the_status(status: str, answer: str, flagged: bool) -> None:
    context = {"transaction": {"status": status}}
    assert bool(check_answer(answer, context, []).status_claims) is flagged


def test_wrong_amount_triggers_one_rewrite(ethereum: NetworkConfig) -> None:
    llm = FakeLLM(["**Summary** 500 USDC were sent [S1].", "**Summary** 50 USDC were sent [S1]."])
    assistant = Assistant(context_for(ethereum, cassette("t2_usdc_transfer")), llm)
    report = assistant.analyze(CASES["t2_usdc_transfer"]).report
    assert len(llm.calls) == 2
    assert "500 USDC" in llm.calls[1][-1].content
    assert report.answer is not None and report.answer.check.unknown_amounts == []
    assert "50 USDC" in report.answer.text


def test_candidate_code_is_marked_in_prompt_and_sources() -> None:
    prompt = system_prompt()
    assert '"candidate": true' in prompt and "never as the" in prompt

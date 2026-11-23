"""Regression tests for the third external review.

Each test reproduces one reported scenario: repository code presented as the code that ran
when the deployed contract is a different build, RPC-fallback fees in the wrong currency or
without the L1 part, a cited but wrong number passing the answer checks, an incomplete explorer
answer aborting the analysis, early questions starving the API workers, and LLM endpoints
leaking through errors.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from cases import CASES
from test_review_regressions import FakeLLM, Patched, cassette, context_for

from anychain.assistant import Assistant
from anychain.config import NetworkConfig, load_network_config
from anychain.explainer import TransactionExplainer
from anychain.facts import SourceKind
from anychain.http import HttpClient
from anychain.llm.base import LLMError, Message
from anychain.llm.ollama import OllamaClient
from anychain.llm.openai_compatible import OpenAICompatibleClient
from anychain.prompt import check_answer
from anychain.web.jobs import AnalysisStore, Phase, QuestionStatus

FIXTURES = Path(__file__).parent / "fixtures" / "rpc_fallback"
CONFIG_DIR = Path(__file__).parent.parent / "config"
CELO_TX = "0x23d5a5db6c47ef4f37f1f726cfe91fa1cfc1252bcbd760cb2176e92acb18548c"
OP_TX = "0xfd94620e78b84aba3564822d73934ea8eedd4f9abe745b32ce3227d4ad8846a9"
SECRET = "sk-live-0123456789abcdef"


class RpcFixture(httpx.BaseTransport):
    """A recorded RPC node; the explorer is down or answers with ``explorer_body``."""

    def __init__(
        self, name: str, explorer_body: Any = None, receipt: dict[str, Any] | None = None
    ) -> None:
        self.data = json.loads((FIXTURES / f"{name}.json").read_text())
        self.explorer_body = explorer_body
        if receipt is not None:
            self.data["rpc"]["eth_getTransactionReceipt"]["result"] = receipt

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if self.explorer_body is not None and "/transactions/" in request.url.path:
                return httpx.Response(200, json=self.explorer_body)
            return httpx.Response(503, text="maintenance")
        call = json.loads(request.content)
        method = call["method"]
        if method == "eth_call":
            selector = call["params"][0]["data"][:10]
            name = {"0x95d89b41": "symbol()", "0x313ce567": "decimals()"}.get(selector)
            reply = self.data.get("fee_currency", {}).get(name)
            if reply is None:
                reply = {"error": {"code": 3, "message": "execution reverted"}}
        elif method in self.data["rpc"]:
            reply = self.data["rpc"][method]
        else:
            reply = {"error": {"code": -32000, "message": "not recorded"}}
        return httpx.Response(200, json={**reply, "jsonrpc": "2.0", "id": call["id"]})


@pytest.fixture
def celo(monkeypatch: pytest.MonkeyPatch) -> NetworkConfig:
    monkeypatch.delenv("CELO_RPC_URL", raising=False)
    return load_network_config(CONFIG_DIR / "celo.yaml")


@pytest.fixture
def optimism(monkeypatch: pytest.MonkeyPatch) -> NetworkConfig:
    monkeypatch.delenv("OPTIMISM_RPC_URL", raising=False)
    return load_network_config(CONFIG_DIR / "optimism.yaml")


# -- 1. repository code is not presented as the code that ran ---------------------------------


def test_slippage_quotes_the_deployed_router_not_a_repository_commit(
    ethereum: NetworkConfig,
) -> None:
    # The router at 0xd9e1... is a fork compiled with 0.6.12; the failing check is quoted
    # from its verified source, and the citation points at the deployed contract.
    report = (
        Assistant(context_for(ethereum, Patched(cassette("f1_slippage"))), None)
        .prepare(CASES["f1_slippage"])
        .report
    )
    function, site = report.grounding.snippets
    assert function.origin == site.origin == "verified_source"
    assert function.repository == "0xd9e1ce17f2641f24ae83637ab66a2cca9c378b9f"
    assert not site.candidate and "INSUFFICIENT_OUTPUT_AMOUNT" in site.code
    cited = next(source for source in report.sources if source.url == site.url)
    assert cited.kind in (SourceKind.ABI, SourceKind.EXPLORER) and "0xd9e1ce17" in cited.url


def test_custom_error_in_an_internal_function_is_located_in_the_deployed_source(
    ethereum: NetworkConfig,
) -> None:
    report = (
        Assistant(context_for(ethereum, Patched(cassette("f2_custom_error_proxy"))), None)
        .prepare(CASES["f2_custom_error_proxy"])
        .report
    )
    site = next(s for s in report.grounding.snippets if s.kind == "revert_site")
    assert site.origin == "verified_source" and not site.candidate
    assert "revert RelayFilled()" in site.code
    assert "the only place" in site.matched_by


# -- 2. fees from the RPC fallback ------------------------------------------------------------


def test_celo_fee_currency_from_the_rpc_is_named(celo: NetworkConfig) -> None:
    facts = TransactionExplainer(context_for(celo, RpcFixture("celo_fee_currency"))).explain(
        CELO_TX
    )
    explorer_fee = json.loads((FIXTURES / "celo_fee_currency.json").read_text())["explorer_tx"]
    assert facts.fee is not None and facts.fee.symbol == "USD₮"
    assert facts.fee.raw == int(explorer_fee["fee"]["value"]) and not facts.fee_partial
    assert "CELO" not in facts.fee.formatted


def test_celo_fee_currency_that_cannot_be_read_is_not_shown_as_celo(celo: NetworkConfig) -> None:
    transport = RpcFixture("celo_fee_currency")
    transport.data.pop("fee_currency")
    facts = TransactionExplainer(context_for(celo, transport)).explain(CELO_TX)
    assert facts.fee is not None and "CELO" not in facts.fee.formatted
    assert "unidentified fee token" in facts.fee.formatted
    assert any(gap.topic == "fee" and "0x0e2a3e05" in gap.detail for gap in facts.gaps)


def test_op_stack_fee_includes_the_l1_data_fee(optimism: NetworkConfig) -> None:
    facts = TransactionExplainer(context_for(optimism, RpcFixture("op_l1_fee"))).explain(OP_TX)
    explorer = json.loads((FIXTURES / "op_l1_fee.json").read_text())["explorer_tx"]
    assert facts.fee is not None and facts.fee.raw == int(explorer["fee"]["value"])
    assert not facts.fee_partial


def test_fee_without_its_l1_part_is_marked_partial(optimism: NetworkConfig) -> None:
    data = json.loads((FIXTURES / "op_l1_fee.json").read_text())
    receipt = dict(data["rpc"]["eth_getTransactionReceipt"]["result"])
    del receipt["l1Fee"]
    facts = TransactionExplainer(
        context_for(optimism, RpcFixture("op_l1_fee", receipt=receipt))
    ).explain(OP_TX)
    assert facts.fee is not None and facts.fee.raw == 230682 * 22432 and facts.fee_partial
    assert any(gap.topic == "fee" and "partial" in gap.detail for gap in facts.gaps)


# -- 3. a citation does not make a wrong number pass ------------------------------------------


CONTEXT = {"transaction": {"status": "success", "gas_used": 21000, "fee": "0.00042 ETH"}}


def test_cited_number_that_is_not_in_the_facts_is_flagged() -> None:
    check = check_answer("The transfer used 42,000 gas [S1].", CONTEXT, [])
    assert check.unknown_numbers == ["42,000"] and check.warnings
    assert check_answer("It used 21,000 gas [S1].", CONTEXT, []).unknown_numbers == []
    # Portuguese grouping and rounding of a fact still pass.
    assert check_answer("Usou 21.000 de gas [S1].", CONTEXT, []).unknown_numbers == []


def test_factual_sentence_without_a_source_is_flagged() -> None:
    text = "The transaction failed [S1]. The sender paid a fee of 0.00042 ETH. It is not known why."
    check = check_answer(text, CONTEXT, [])
    assert check.uncited_sentences == ["The sender paid a fee of 0.00042 ETH."]
    assert any("without a source id" in warning for warning in check.warnings)


def test_answer_with_a_wrong_number_is_rewritten(ethereum: NetworkConfig) -> None:
    llm = FakeLLM(["It used 999,999 gas [S1].", "It failed on slippage [S1]."])
    ctx = context_for(ethereum, Patched(cassette("f1_slippage")))
    conversation = Assistant(ctx, llm).analyze(CASES["f1_slippage"])
    answer = conversation.report.answer
    assert answer is not None and answer.text == "It failed on slippage [S1]."
    assert "999,999" in llm.calls[1][-1].content


# -- 4. an incomplete explorer answer degrades to the RPC node --------------------------------


def test_incomplete_explorer_json_falls_back_to_the_rpc(celo: NetworkConfig) -> None:
    transport = RpcFixture("celo_fee_currency", explorer_body={"status": "ok"})
    facts = TransactionExplainer(context_for(celo, transport)).explain(CELO_TX)
    assert facts.status == "success"
    explorer_gap = next(gap for gap in facts.gaps if gap.topic == "explorer")
    assert "unexpected response shape" in explorer_gap.detail


# -- 5. early questions do not starve the explanation ----------------------------------------


def test_questions_asked_during_triage_do_not_block_the_explanation(
    ethereum: NetworkConfig,
) -> None:
    llm = FakeLLM(["Already filled [S1]."] + [f"Answer {n} [S1]." for n in range(3)])
    shared = Assistant(context_for(ethereum, Patched(cassette("f2_custom_error_proxy"))), llm)
    pool = ThreadPoolExecutor(max_workers=2)
    store = AnalysisStore(lambda *_: shared, submit=pool.submit)
    analysis = store.start("ethereum", CASES["f2_custom_error_proxy"], triage=True)
    deadline = time.time() + 10
    while analysis.phase is not Phase.TRIAGE and time.time() < deadline:
        time.sleep(0.01)
    questions = [store.ask(analysis, f"Question {n}?") for n in range(3)]  # more than workers
    store.answer_triage(analysis, {})
    while not all(q.status is QuestionStatus.DONE for q in questions):
        assert time.time() < deadline, f"stuck in {analysis.phase}"
        time.sleep(0.01)
    assert analysis.phase is Phase.DONE
    assert [q.answer.text for q in questions if q.answer] == [f"Answer {n} [S1]." for n in range(3)]
    pool.shutdown()


# -- 6. LLM endpoints stay out of errors, logs and traces ------------------------------------


@pytest.mark.parametrize("kind", ["openai", "ollama"])
def test_llm_endpoint_secrets_stay_out_of_errors_and_logs(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"bad key in {request.url}")

    http = HttpClient(transport=httpx.MockTransport(fail), max_retries=0, sleep=lambda _: None)
    base = f"https://llm.example.com/v1/{SECRET}?token={SECRET}"
    client = (
        OpenAICompatibleClient(http, model="m", api_key="k", base_url=base)
        if kind == "openai"
        else OllamaClient(http, model="m", base_url=base)
    )
    with caplog.at_level(logging.INFO, logger="anychain"), pytest.raises(LLMError) as error:
        client.complete("system", [Message("user", "hi")])
    assert SECRET not in str(error.value)
    assert "llm.example.com" in str(error.value)
    assert all(SECRET not in str(record.__dict__) for record in caplog.records)


# -- 7. offline demo from the recordings ------------------------------------------------------


def test_offline_replay_explains_without_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from anychain import cli

    monkeypatch.delenv("ANYCHAIN_REPLAY", raising=False)
    monkeypatch.delenv("ETHEREUM_RPC_URL", raising=False)
    cassettes = str(Path(__file__).parent / "cassettes")
    code = cli.main(
        [
            "explain",
            CASES["f1_slippage"],
            "--network",
            str(CONFIG_DIR / "ethereum.yaml"),
            "--replay",
            cassettes,
            "--no-llm",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Category: slippage" in out
    assert "INSUFFICIENT_OUTPUT_AMOUNT" in out and "verified source" in out


def test_proxy_upgraded_since_the_transaction_is_not_quoted_as_what_ran(
    ethereum: NetworkConfig,
) -> None:
    older = "0x" + "0d" * 20

    def upgraded_since(request: httpx.Request, body: Any) -> Any:
        if request.method == "POST" and b"eth_getStorageAt" in request.content:
            return {**body, "result": "0x" + "0" * 24 + older[2:]}
        return body

    ctx = context_for(ethereum, Patched(cassette("f2_custom_error_proxy"), upgraded_since))
    report = Assistant(ctx, None).prepare(CASES["f2_custom_error_proxy"]).report
    assert all(s.origin != "verified_source" for s in report.grounding.snippets)
    gap = next(g for g in report.grounding.gaps if "upgraded after this transaction" in g.detail)
    assert older in gap.detail


def test_new_gaps_titles_and_warnings_are_translated() -> None:
    texts = [
        "The fee shown is partial: the L1 data fee is not in the node's receipt, so the total "
        "charged was higher. The explorer reports the full fee.",
        "The fee was paid in the token 0xab, whose symbol and decimals could not be read; "
        "the amount is in its raw units.",
        "SpokePool.fillRelay (revert_site) in the verified source of 0xab",
        "The answer states numbers that are not in the facts: 42,000.",
        "2 sentence(s) state facts without a source id; they are not tied to the evidence.",
        "1258 units of an unidentified fee token",
    ]
    script = (
        "import('./src/anychain/web/static/i18n.js').then((m) => {"
        f"for (const t of {json.dumps(texts)}) console.log(m.translate(t, 'pt'));}})"
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert out[0].startswith("A taxa mostrada é parcial")
    assert out[1].startswith("A taxa foi paga no token 0xab")
    assert out[2] == "SpokePool.fillRelay (linha do revert) no código verificado de 0xab"
    assert out[3] == "A resposta cita números que não estão nos fatos: 42,000."
    assert out[4].startswith("2 frase(s) afirmam fatos sem citar fonte")
    assert out[5] == "1258 unidades de um token de taxa não identificado"


def test_advice_does_not_need_a_citation() -> None:
    text = (
        "**Summary**\nIt failed [S1].\n\n**What to do next**\n"
        "- Request a fresh quote and resubmit with enough gas.\n"
        "Simulating first saves the fee."
    )
    assert check_answer(text, CONTEXT, []).uncited_sentences == []
    assert (
        check_answer("Check the fee before you send it again.", CONTEXT, []).uncited_sentences == []
    )

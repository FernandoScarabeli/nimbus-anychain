import logging

import pytest
from cases import CASES

from anychain.assistant import Assistant, build_llm_context
from anychain.config import NetworkConfig
from anychain.context import ChainContext
from anychain.facts import Source, SourceKind
from anychain.http import HttpClient
from anychain.llm.base import Completion, LLMError, Message
from anychain.observability import capture_trace
from anychain.prompt import check_answer, system_prompt, unsupported_claims
from anychain.repository import RepositoryCatalog


class FakeLLM:
    provider = "fake"
    model = "fake-1"

    def __init__(self, answers: list[str] | None = None, error: str | None = None) -> None:
        self.answers = list(answers or [])
        self.error = error
        self.calls: list[tuple[str, list[Message]]] = []

    def complete(self, system: str, messages: list[Message]) -> Completion:
        self.calls.append((system, messages))
        if self.error:
            raise LLMError(self.error)
        return Completion(text=self.answers.pop(0), provider=self.provider, model=self.model)


def assistant(config: NetworkConfig, http: HttpClient, llm: FakeLLM | None) -> Assistant:
    context = ChainContext.build(config, http=http, repositories=RepositoryCatalog([]))
    return Assistant(context, llm)


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_llm_gets_only_facts_and_answer_is_checked(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = FakeLLM(
        [
            "**Summary** The relay was already filled [S1]. "
            "Contract 0x5c7bcd6e7de5423a257d81b442095a1a6ced35c5 [S9]."
        ]
    )
    conversation = assistant(ethereum, http, llm).analyze(CASES[case])
    report = conversation.report

    system, messages = llm.calls[0]
    assert "Use only the facts" in system
    assert (
        '"RelayFilled"' in messages[0].content
        and "Question: Explain this transaction." in messages[0].content
    )
    assert report.answer is not None
    assert report.answer.check.citations == ["S1"]
    assert report.answer.check.unknown_citations == ["S9"]
    assert report.diagnosis is not None and report.diagnosis.category == "already_processed"
    assert any(event.event == "http_request" for event in report.trace)
    assert any(event.event == "llm_completion" for event in report.trace)


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_follow_up_questions_keep_history(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = FakeLLM(["50 USDC were sent [S1].", "The fee was paid in ETH [S1]."])
    conversation = assistant(ethereum, http, llm).analyze(CASES[case])
    answer = conversation.ask("Who paid the fee?")
    assert answer.text.startswith("The fee")
    _, messages = llm.calls[1]
    assert [m.role for m in messages] == ["user", "assistant", "user"]
    assert messages[-1].content == "Who paid the fee?"  # facts are sent only once


@pytest.mark.parametrize("case", ["t1_eth_transfer"])
def test_llm_failure_degrades_to_deterministic_report(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    report = assistant(ethereum, http, FakeLLM(error="Ollama is down")).analyze(CASES[case]).report
    assert report.answer is None
    assert report.llm_error == "Ollama is down"
    assert report.facts.value.formatted == "0.49638602 ETH"

    no_llm = assistant(ethereum, http, None).analyze(CASES[case]).report
    assert no_llm.llm_error is not None and "No LLM configured" in no_llm.llm_error


def test_answer_check_flags_invented_identifiers() -> None:
    context = {"transaction": {"sender": {"address": "0x" + "ab" * 20}}, "sources": []}
    sources = [Source(id="S1", kind=SourceKind.EXPLORER, title="tx", url="https://x")]
    check = check_answer(f"Sent by 0x{'ab' * 20} to 0x{'cd' * 20} [S1].", context, sources)
    assert check.unknown_identifiers == ["0x" + "cd" * 20]
    assert check.citations == ["S1"]
    assert (
        check_answer("No citations here.", context, sources)
        .warnings[0]
        .startswith("The answer cites no")
    )


def test_system_prompt_language_and_context_shape() -> None:
    assert "Write in Portuguese." in system_prompt("Portuguese")


@pytest.mark.parametrize("case", ["t3_uniswap_swap"])
def test_llm_context_drops_noise(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    context = ChainContext.build(ethereum, http=http, repositories=RepositoryCatalog([]))
    from anychain.explainer import TransactionExplainer

    facts = TransactionExplainer(context).explain(CASES[case])
    llm_context = build_llm_context(facts, None, facts.sources)
    assert all("raw_topics" not in event for event in llm_context["transaction"]["events"])
    assert "gaps" not in llm_context["transaction"]  # empty lists are dropped
    assert llm_context["sources"][0]["id"] == "S1"


def test_traces_are_scoped_to_their_run() -> None:
    logger = logging.getLogger("anychain.test")
    with capture_trace() as outer:
        logger.info("one", extra={"event": "step"})
        with capture_trace() as inner:
            logger.info("two", extra={"event": "step"})
        logger.info("plain message without event")
    assert [event.message for event in outer.events] == ["one"]
    assert [event.message for event in inner.events] == ["two"]


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_uncited_answer_gets_one_rewrite(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = FakeLLM(["50 USDC were sent.", "50 USDC were sent [S1]."])
    report = assistant(ethereum, http, llm).analyze(CASES[case]).report
    assert report.answer is not None and report.answer.text == "50 USDC were sent [S1]."
    assert len(llm.calls) == 2
    assert "no source citations" in llm.calls[1][1][-1].content


@pytest.mark.parametrize("case", ["f1_slippage"])
def test_related_transactions_and_gas_notes(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    report = assistant(ethereum, http, None).analyze(CASES[case]).report
    related = report.facts.related
    assert any(r.position == "after" and r.same_method and r.status == "success" for r in related)
    titles = [note.title for note in report.gas_notes]
    assert "Simulate before sending" in titles
    assert "Separate approval transaction" in titles  # approve of path[0] right before
    assert all(r.nonce != report.facts.nonce for r in related)


def test_modes_change_the_system_prompt() -> None:
    assert "Mode: support" in system_prompt()
    assert "Security review" in system_prompt(mode="auditor")
    assert "Mode: developer" in system_prompt(mode="developer")


UNKNOWN_ACCOUNT_CONTEXT = {
    "transaction": {"gaps": [{"topic": "abi", "detail": "No ABI found for the implementation."}]},
    "diagnosis": {"category": "insufficient_balance"},
    "sources": [],
}


def test_claims_about_who_lacked_funds_are_flagged_when_unknown() -> None:
    text = (
        "**Summary** This failed, likely because the sender did not have enough funds [S1].\n"
        'It reverted with "insufficient balance" [S1]. '
        "The transaction failed because the sender did not have enough balance [S1].\n"
        "- The account that failed the check is not confirmed [S1].\n"
        "- Check the sender's balance of the token and lower the amount if needed.\n"
        "- If you are the sender, the balance may have been too low [S1]."
    )
    claims = unsupported_claims(text, UNKNOWN_ACCOUNT_CONTEXT)
    assert claims == [
        "**Summary** This failed, likely because the sender did not have enough funds [S1].",
        "The transaction failed because the sender did not have enough balance [S1].",
    ]
    known = {**UNKNOWN_ACCOUNT_CONTEXT, "transaction": {"gaps": []}}
    assert unsupported_claims(text, known) == []  # with an ABI the facts can tell


@pytest.mark.parametrize("case", ["f3_unverified_contract"])
def test_unsupported_claim_triggers_one_rewrite(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    llm = FakeLLM(
        [
            "It failed because the sender did not have enough balance [S1].",
            "It failed with insufficient balance; which account is not known [S1].",
        ]
    )
    report = assistant(ethereum, http, llm).analyze(CASES[case]).report
    assert report.answer is not None
    assert report.answer.text.startswith("It failed with insufficient balance;")
    assert report.answer.check.unsupported_claims == []
    retry = next(event for event in report.trace if event.event == "llm_retry")
    assert retry.details["reason"] == "unsupported account claim"
    assert "account is not known" in llm.calls[1][1][-1].content

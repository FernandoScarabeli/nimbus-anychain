"""Orchestration: facts (deterministic) -> diagnosis (rules) -> explanation (LLM).

The LLM is optional. Without one, or when it fails, the report still carries the facts and
the diagnosis, and the failure is stated in the report instead of raised.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from anychain.context import ChainContext
from anychain.diagnosis import Diagnosis, diagnose
from anychain.errors import UpstreamError
from anychain.explainer import TransactionExplainer
from anychain.facts import Gap, Source, SourceKind, TransactionFacts
from anychain.gas import GasNote, gas_notes
from anychain.grounding import DeployedCode, Grounder, Grounding
from anychain.llm.base import LLMClient, LLMError, Message
from anychain.observability import TraceEvent, capture_trace
from anychain.prompt import (
    AMOUNT_REMINDER,
    ATTRIBUTION_REMINDER,
    CITATION_REMINDER,
    FIRST_QUESTION,
    NUMBER_REMINDER,
    STATUS_REMINDER,
    UNCITED_REMINDER,
    UNSUPPORTED_REMINDER,
    AnswerCheck,
    check_answer,
    facts_message,
    system_prompt,
)
from anychain.triage import DEFAULT_MODE, TriageQuestion, apply_answers, triage_questions

log = logging.getLogger(__name__)


class Answer(BaseModel):
    model_config = ConfigDict(frozen=True)

    question: str
    text: str
    provider: str
    model: str
    check: AnswerCheck
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float | None = None
    notes: list[str] = Field(default_factory=list)


class Report(BaseModel):
    model_config = ConfigDict(frozen=True)

    facts: TransactionFacts
    diagnosis: Diagnosis | None
    grounding: Grounding
    gas_notes: list[GasNote] = Field(default_factory=list)
    sources: list[Source]
    triage: list[TriageQuestion] = Field(default_factory=list)
    mode: str = DEFAULT_MODE
    user_context: dict[str, str] = Field(default_factory=dict)
    answer: Answer | None = None
    llm_error: str | None = None
    trace: list[TraceEvent] = Field(default_factory=list)
    duration_ms: float


@dataclass
class Conversation:
    """A report plus the chat history about it; follow-up questions reuse the same facts."""

    assistant: Assistant
    report: Report
    llm_context: dict[str, Any]
    messages: list[Message] = field(default_factory=list)

    def ask(self, question: str) -> Answer:
        return self.assistant.answer(self, question)

    def apply_triage(self, answers: dict[str, str], mode: str | None = None) -> None:
        """Record the user's triage answers (and chosen mode) before the first explanation."""
        context, chosen = apply_answers(self.report.triage, answers)
        mode = chosen or mode or self.report.mode
        if context:
            self.llm_context["user_context"] = context
        self.report = self.report.model_copy(update={"user_context": context, "mode": mode})


class Assistant:
    def __init__(
        self,
        context: ChainContext,
        llm: LLMClient | None,
        language: str = "English",
    ) -> None:
        self.ctx = context
        self.llm = llm
        self.language = language

    def analyze(
        self,
        tx_hash: str,
        question: str | None = None,
        mode: str = DEFAULT_MODE,
        triage: Callable[[list[TriageQuestion]], dict[str, str]] | None = None,
    ) -> Conversation:
        """Facts, diagnosis, grounding and the first explanation, with a trace of every step.

        ``triage`` is called with the triage questions before the LLM concludes; it returns
        the chosen option id per question (an empty dict skips the triage).
        """
        started = time.perf_counter()
        with capture_trace() as trace:
            conversation = self.prepare(tx_hash, mode)
            if triage is not None and self.llm is not None:
                conversation.apply_triage(triage(conversation.report.triage))
            self.explain(conversation, question)
        conversation.report = conversation.report.model_copy(
            update={
                "trace": trace.events,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return conversation

    def prepare(self, tx_hash: str, mode: str = DEFAULT_MODE) -> Conversation:
        """The deterministic part: facts, rule-based diagnosis and repository grounding."""
        started = time.perf_counter()
        log.info("analysis started for %s", tx_hash, extra={"event": "analysis_start"})
        _stage("facts", "reading the transaction from the explorer and the RPC node")
        facts = TransactionExplainer(self.ctx).explain(tx_hash)
        _stage("diagnosis", "classifying the outcome")
        diagnosis = diagnose(facts, self.ctx.rpc, self.ctx.explorer)
        _stage("grounding", "locating the contract source code")
        deployed, upgraded = self._deployed_code(facts)
        grounding = Grounder(self.ctx.repositories).ground(
            facts, self._contract_names(facts), deployed
        )
        if upgraded is not None:
            grounding = grounding.model_copy(update={"gaps": [*grounding.gaps, upgraded]})
        notes = gas_notes(facts, grounding)
        sources = _all_sources(facts, diagnosis, grounding)
        report = Report(
            facts=facts,
            diagnosis=diagnosis,
            grounding=grounding,
            gas_notes=notes,
            sources=sources,
            triage=triage_questions(facts),
            mode=mode,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        log.info("facts ready", extra={"event": "facts_ready"})
        context = build_llm_context(facts, diagnosis, sources, grounding, notes)
        return Conversation(self, report, context)

    def explain(self, conversation: Conversation, question: str | None = None) -> None:
        """First LLM answer. Failures are recorded on the report instead of raised."""
        llm_error = None
        answer = None
        if self.llm is not None:
            _stage("explanation", f"writing the explanation with {self.llm.model}")
            try:
                answer = self.answer(conversation, question or FIRST_QUESTION)
            except LLMError as exc:
                llm_error = str(exc)
                log.warning("LLM unavailable: %s", exc, extra={"event": "llm_error"})
        else:
            llm_error = "No LLM configured; showing the deterministic report only."
        log.info("analysis finished", extra={"event": "analysis_end"})
        conversation.report = conversation.report.model_copy(
            update={"answer": answer, "llm_error": llm_error}
        )

    def _deployed_code(self, facts: TransactionFacts) -> tuple[DeployedCode | None, Gap | None]:
        """The explorer's record of the code that ran (the implementation, for proxies).

        For an EIP-1967 proxy the implementation slot is also read at the transaction's block:
        if the proxy was upgraded since, today's verified source is not what ran, so it is
        not used as the reference (and the gap says why).
        """
        target = facts.target
        if target is None or facts.call is None:
            return None, None
        resolved = self.ctx.resolver.resolve(target.address)
        logic = resolved.logic_address
        if resolved.implementation and facts.block_number:
            try:
                then = self.ctx.rpc.implementation_address(target.address, hex(facts.block_number))
            except (UpstreamError, ValueError):
                then = None  # no archive state: today's implementation is assumed
            if then is not None and then.lower() != logic.lower():
                return None, Gap(
                    topic="source code",
                    detail=f"The proxy was upgraded after this transaction: it ran {then}, "
                    f"while the explorer now points to {logic}. Today's source is not "
                    "quoted as the code that ran.",
                )
        info = self.ctx.resolver.contract(logic)
        if info is None:
            return None, None
        deployed = DeployedCode(
            address=logic,
            url=self.ctx.explorer.contract_code_url(logic),
            compiler_version=info.compiler_version,
            sources=info.sources if info.is_verified else {},
        )
        return deployed, None

    def _contract_names(self, facts: TransactionFacts) -> list[str]:
        """Names the executed contract may have in source code, most specific first."""
        names: list[str] = []
        target = facts.target
        if target is not None and facts.call is not None:
            names += [n for n in (target.implementation_label, target.label) if n]
            names.append(self.ctx.resolver.resolve(target.address).contract_name or "")
        return [name for name in dict.fromkeys(names) if name]

    def answer(self, conversation: Conversation, question: str) -> Answer:
        if self.llm is None:
            raise LLMError("no LLM configured")
        first = not conversation.messages
        content = facts_message(conversation.llm_context, question) if first else question
        pending = [*conversation.messages, Message("user", content)]
        system = system_prompt(self.language, mode=conversation.report.mode)
        completion = self.llm.complete(system, pending)
        sources = conversation.report.sources
        check = check_answer(completion.text, conversation.llm_context, sources)
        reminders = _reminders(check)
        if reminders:
            # One self-correction round: smaller local models sometimes drop the citations or
            # state as fact something the facts mark as unknown. Keep the better of the two.
            log.info(
                "answer failed checks; asking for a rewrite",
                extra={
                    "event": "llm_retry",
                    "reason": "; ".join(reason for reason, _ in reminders),
                },
            )
            retry = [
                *pending,
                Message("assistant", completion.text),
                Message("user", "\n\n".join(text for _, text in reminders)),
            ]
            second = self.llm.complete(system, retry)
            second_check = check_answer(second.text, conversation.llm_context, sources)
            if _problems(second_check) < _problems(check):
                completion, check = second, second_check
        log.info(
            "llm answered with %s/%s",
            completion.provider,
            completion.model,
            extra={
                "event": "llm_completion",
                "provider": completion.provider,
                "model": completion.model,
                "input_tokens": completion.input_tokens,
                "output_tokens": completion.output_tokens,
                "duration_ms": completion.duration_ms,
            },
        )
        for warning in check.warnings:
            log.warning("answer check: %s", warning, extra={"event": "answer_check"})
        conversation.messages = [*pending, Message("assistant", completion.text)]
        return Answer(
            question=question,
            text=completion.text,
            provider=completion.provider,
            model=completion.model,
            check=check,
            input_tokens=completion.input_tokens,
            output_tokens=completion.output_tokens,
            duration_ms=completion.duration_ms,
            notes=completion.notes,
        )


def _reminders(check: AnswerCheck) -> list[tuple[str, str]]:
    """(reason, instruction) pairs for a rewrite round; empty when the answer passed."""
    reminders = []
    if not check.citations:
        reminders.append(("no citations", CITATION_REMINDER))
    if check.unsupported_claims:
        sentences = "\n".join(f'- "{claim}"' for claim in check.unsupported_claims)
        reminders.append(
            ("unsupported account claim", UNSUPPORTED_REMINDER.format(sentences=sentences))
        )
    if check.attribution_claims:
        sentences = "\n".join(f'- "{claim}"' for claim in check.attribution_claims)
        reminders.append(("unproven attribution", ATTRIBUTION_REMINDER.format(sentences=sentences)))
    if check.unknown_amounts:
        amounts = ", ".join(check.unknown_amounts)
        reminders.append(("amount not in facts", AMOUNT_REMINDER.format(amounts=amounts)))
    if check.status_claims:
        sentences = "\n".join(f'- "{claim}"' for claim in check.status_claims)
        reminders.append(("contradicts status", STATUS_REMINDER.format(sentences=sentences)))
    if check.unknown_numbers:
        numbers = ", ".join(check.unknown_numbers)
        reminders.append(("number not in facts", NUMBER_REMINDER.format(numbers=numbers)))
    if check.uncited_sentences:
        sentences = "\n".join(f'- "{claim}"' for claim in check.uncited_sentences)
        reminders.append(("uncited facts", UNCITED_REMINDER.format(sentences=sentences)))
    return reminders


def _problems(check: AnswerCheck) -> int:
    return (
        int(not check.citations)
        + len(check.unsupported_claims)
        + len(check.attribution_claims)
        + len(check.unknown_amounts)
        + len(check.status_claims)
        + len(check.unknown_numbers)
        + len(check.uncited_sentences)
    )


def _stage(stage: str, message: str) -> None:
    log.info(message, extra={"event": "stage", "stage": stage})


def _all_sources(
    facts: TransactionFacts, diagnosis: Diagnosis | None, grounding: Grounding
) -> list[Source]:
    sources = list(facts.sources)

    def add(kind: SourceKind, title: str, url: str, candidate: bool = False) -> None:
        if all(source.url != url for source in sources):
            sources.append(
                Source(
                    id=f"S{len(sources) + 1}", kind=kind, title=title, url=url, candidate=candidate
                )
            )

    if diagnosis is not None and diagnosis.state_checks:
        add(
            SourceKind.RPC,
            "eth_call reads of current token balance/allowance",
            diagnosis.state_checks[0].endpoint,
        )
    for snippet in grounding.snippets:
        where = f"{snippet.contract}.{snippet.name}" if snippet.contract else snippet.name
        if snippet.origin == "verified_source":
            title = f"{where} ({snippet.kind}) in the verified source of {snippet.repository}"
            add(SourceKind.EXPLORER, title, snippet.url, snippet.candidate)
            continue
        title = f"{where} ({snippet.kind}) in {snippet.repository}@{snippet.commit[:7]}"
        add(SourceKind.REPOSITORY, title, snippet.url, snippet.candidate)
    return sources


def _source_id(sources: list[Source], url: str | None) -> str | None:
    return next((source.id for source in sources if source.url == url), None)


def build_llm_context(
    facts: TransactionFacts,
    diagnosis: Diagnosis | None,
    sources: list[Source],
    grounding: Grounding | None = None,
    notes: list[GasNote] | None = None,
) -> dict[str, Any]:
    """The JSON the model sees: facts, diagnosis, quoted source code and the source list."""
    transaction = facts.model_dump(mode="json", exclude={"sources"}, exclude_none=True)
    for event in transaction.get("events", []):
        if event.get("name"):
            event.pop("raw_topics", None)
    context: dict[str, Any] = {
        "transaction": _drop_empty(transaction),
        "diagnosis": diagnosis.model_dump(
            mode="json",
            exclude_none=True,
            # The structured copies of each check are for the interface; the model reads the
            # description and result sentences.
            exclude={"state_checks": {"__all__": _STRUCTURED_CHECK_FIELDS}},
        )
        if diagnosis
        else None,
        "sources": [
            {"id": source.id, "title": source.title, "url": source.url}
            | ({"candidate": True} if source.candidate else {})
            for source in sources
        ],
    }
    if diagnosis is not None and diagnosis.state_checks:
        for check in context["diagnosis"]["state_checks"]:
            check["source"] = _source_id(sources, check.pop("endpoint", None))
    if grounding is not None:
        context["source_code"] = [
            {
                "source": _source_id(sources, snippet.url),
                "kind": snippet.kind.value,
                "contract": snippet.contract,
                "name": snippet.name,
                "file": f"{snippet.path}:{snippet.start_line}-{snippet.end_line}",
                "matched_by": snippet.matched_by,
                "candidate": snippet.candidate or None,
                "code": snippet.code + ("\n// ... (truncated)" if snippet.truncated else ""),
            }
            for snippet in grounding.snippets
        ]
        context["security_notes"] = [
            {
                "severity": note.severity.value,
                "title": note.title,
                "detail": note.detail,
                "source": _source_id(sources, note.url) or note.url,
            }
            for note in grounding.security_notes
        ]
        if grounding.gaps:
            context["source_code_gaps"] = [gap.detail for gap in grounding.gaps]
    if notes:
        context["gas_notes"] = [
            {
                "title": note.title,
                "detail": note.detail,
                "applies_to": note.audience,
                "sources": note.sources or [_source_id(sources, note.url) or note.url],
            }
            for note in notes
        ]
    cleaned: dict[str, Any] = _drop_empty(context)
    return cleaned


_STRUCTURED_CHECK_FIELDS = {
    "kind",
    "account",
    "account_role",
    "spender",
    "spender_role",
    "asset",
    "value",
    "needed",
    "enough",
}


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_empty(v) for k, v in value.items() if v not in ([], {}, None)}
    if isinstance(value, list):
        return [_drop_empty(item) for item in value]
    return value

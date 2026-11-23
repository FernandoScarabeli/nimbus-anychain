"""Background analyses for the API.

An analysis has two phases with very different costs: the deterministic report (explorer, RPC,
repositories; a few seconds) and the LLM explanation (up to minutes on a local model). Both run
in a worker thread; the API exposes the state after every step, so the page can show the facts
as soon as they exist and the trace while it grows. Follow-up questions run the same way and
are serialized per conversation, after the first explanation: they wait in the analysis's
own queue (not in the worker pool), so questions asked early can never occupy the workers that
the explanation itself needs.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from anychain.assistant import Answer, Assistant, Conversation
from anychain.errors import AnychainError
from anychain.llm.base import LLMError
from anychain.observability import Trace, capture_trace
from anychain.triage import DEFAULT_MODE

log = logging.getLogger(__name__)

MAX_ANALYSES = 50

Submit = Callable[[Callable[[], None]], object]


class Phase(StrEnum):
    ANALYZING = "analyzing"  # deterministic report in progress
    TRIAGE = "triage"  # report ready, waiting for the user's answers to the triage questions
    EXPLAINING = "explaining"  # report ready, LLM writing the first explanation
    DONE = "done"
    FAILED = "failed"


class QuestionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


@dataclass
class Question:
    id: int
    text: str
    status: QuestionStatus = QuestionStatus.QUEUED
    answer: Answer | None = None
    error: str | None = None
    trace: Trace | None = None
    started: float | None = None


@dataclass
class Analysis:
    id: str
    network: str
    tx_hash: str
    language: str = "en"
    mode: str = DEFAULT_MODE
    triage: bool = False
    created: float = field(default_factory=time.time)
    phase: Phase = Phase.ANALYZING
    phase_started: float = field(default_factory=time.time)
    error: str | None = None
    conversation: Conversation | None = None
    trace: Trace | None = None
    explanation_trace: Trace | None = None
    questions: list[Question] = field(default_factory=list)
    finished: float | None = None
    explained: threading.Event = field(default_factory=threading.Event)
    draining: bool = False  # a worker is answering this analysis's queued questions
    lock: threading.Lock = field(default_factory=threading.Lock)

    def set_phase(self, phase: Phase) -> None:
        self.phase = phase
        self.phase_started = time.time()
        if phase in (Phase.DONE, Phase.FAILED):
            self.finished = self.phase_started
            self.explained.set()


class AnalysisStore:
    """In-memory analyses, newest last; the oldest are dropped past ``MAX_ANALYSES``."""

    def __init__(
        self,
        assistant_for: Callable[[str, str], Assistant],
        submit: Submit | None = None,
    ) -> None:
        self._assistant_for = assistant_for
        self._submit: Submit = submit or ThreadPoolExecutor(max_workers=4).submit
        self._analyses: OrderedDict[str, Analysis] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, analysis_id: str) -> Analysis | None:
        with self._lock:
            return self._analyses.get(analysis_id)

    def start(
        self,
        network: str,
        tx_hash: str,
        language: str = "en",
        mode: str = DEFAULT_MODE,
        triage: bool = False,
    ) -> Analysis:
        analysis = Analysis(
            id=uuid.uuid4().hex[:12],
            network=network,
            tx_hash=tx_hash,
            language=language,
            mode=mode,
            triage=triage,
        )
        with self._lock:
            self._analyses[analysis.id] = analysis
            while len(self._analyses) > MAX_ANALYSES:
                self._analyses.popitem(last=False)
        self._submit(lambda: self._run(analysis))
        return analysis

    def ask(self, analysis: Analysis, text: str) -> Question:
        # Not analysis.lock: that one is held during LLM calls, and asking must not wait.
        with self._lock:
            question = Question(id=len(analysis.questions) + 1, text=text)
            analysis.questions.append(question)
        self._pump(analysis)
        return question

    def answer_triage(self, analysis: Analysis, answers: dict[str, str]) -> None:
        """Resume an analysis paused for triage. Empty answers mean the user skipped it."""
        conversation = analysis.conversation
        if analysis.phase is not Phase.TRIAGE or conversation is None:
            raise ValueError("this analysis is not waiting for triage answers")
        conversation.apply_triage(answers)
        analysis.set_phase(Phase.EXPLAINING)
        self._submit(lambda: self._explain(analysis))

    def _run(self, analysis: Analysis) -> None:
        try:
            assistant = self._assistant_for(analysis.network, analysis.language)
            with capture_trace() as trace:
                analysis.trace = trace
                conversation = assistant.prepare(analysis.tx_hash, analysis.mode)
                analysis.conversation = conversation
            if analysis.triage and assistant.llm is not None:
                analysis.set_phase(Phase.TRIAGE)
                return
            analysis.set_phase(Phase.EXPLAINING)
            self._explain(analysis)
        except (AnychainError, ValueError) as exc:
            self._fail(analysis, str(exc))
        except Exception as exc:  # the worker must never die silently
            log.exception("analysis %s crashed", analysis.id, extra={"event": "api_error"})
            self._fail(analysis, f"Unexpected error: {exc}")

    def _explain(self, analysis: Analysis) -> None:
        conversation = analysis.conversation
        assert conversation is not None
        try:
            with capture_trace() as trace:
                analysis.explanation_trace = trace
                with analysis.lock:
                    conversation.assistant.explain(conversation)
            analysis.set_phase(Phase.DONE)
        except Exception as exc:
            log.exception("explanation crashed", extra={"event": "api_error"})
            self._fail(analysis, f"Unexpected error: {exc}")
            return
        self._pump(analysis)

    def _fail(self, analysis: Analysis, message: str) -> None:
        analysis.error = message
        analysis.set_phase(Phase.FAILED)
        self._pump(analysis)

    def _pump(self, analysis: Analysis) -> None:
        """Start answering queued questions once the first explanation is over."""
        with self._lock:
            if analysis.draining or not analysis.explained.is_set():
                return
            if not any(q.status is QuestionStatus.QUEUED for q in analysis.questions):
                return
            analysis.draining = True
        self._submit(lambda: self._drain(analysis))

    def _drain(self, analysis: Analysis) -> None:
        while True:
            with self._lock:
                question = next(
                    (q for q in analysis.questions if q.status is QuestionStatus.QUEUED), None
                )
                if question is None:
                    analysis.draining = False
                    return
                question.status = QuestionStatus.RUNNING
            self._answer(analysis, question)

    def _answer(self, analysis: Analysis, question: Question) -> None:
        conversation = analysis.conversation
        if conversation is None or conversation.assistant.llm is None:
            question.error = "The language model is not available for this analysis."
            question.status = QuestionStatus.FAILED
            return
        with analysis.lock:
            question.status = QuestionStatus.RUNNING
            question.started = time.time()
            try:
                with capture_trace() as trace:
                    question.trace = trace
                    question.answer = conversation.ask(question.text)
                question.status = QuestionStatus.DONE
            except LLMError as exc:
                question.error = str(exc)
                question.status = QuestionStatus.FAILED
            except Exception as exc:
                log.exception("question failed", extra={"event": "api_error"})
                question.error = f"Unexpected error: {exc}"
                question.status = QuestionStatus.FAILED


def snapshot(analysis: Analysis) -> dict[str, Any]:
    """JSON-ready view of an analysis at this moment."""
    now = time.time()
    conversation = analysis.conversation
    report = conversation.report if conversation else None
    llm = conversation.assistant.llm if conversation else None
    trace = []
    if analysis.trace is not None:
        trace.append(_trace_segment("Analysis", analysis.trace))
    if analysis.explanation_trace is not None:
        trace.append(_trace_segment("Explanation", analysis.explanation_trace))
    for question in analysis.questions:
        if question.trace is not None:
            trace.append(_trace_segment(f"Question {question.id}", question.trace))
    return {
        "id": analysis.id,
        "network": analysis.network,
        "tx_hash": analysis.tx_hash,
        "language": analysis.language,
        "mode": conversation.report.mode if conversation else analysis.mode,
        "phase": analysis.phase.value,
        "phase_elapsed_ms": _ms(now - analysis.phase_started),
        "elapsed_ms": _ms((analysis.finished or now) - analysis.created),
        "error": analysis.error,
        "llm": {"provider": llm.provider, "model": llm.model} if llm else None,
        "report": report.model_dump(mode="json", exclude={"trace"}) if report else None,
        "questions": [
            {
                "id": question.id,
                "question": question.text,
                "status": question.status.value,
                "elapsed_ms": _ms(now - question.started) if question.started else None,
                "answer": question.answer.model_dump(mode="json") if question.answer else None,
                "error": question.error,
            }
            for question in analysis.questions
        ],
        "trace": trace,
    }


def _trace_segment(label: str, trace: Trace) -> dict[str, Any]:
    return {"label": label, "events": [event.model_dump(mode="json") for event in trace.events]}


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)

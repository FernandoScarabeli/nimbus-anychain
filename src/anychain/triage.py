"""Structured triage: a few questions asked before the assistant concludes.

The questions are fixed and chosen from the facts (failed or successful transaction), so the
flow is predictable and testable. The answers become a short "user_context" block for the LLM
(who is asking and what they need) and select the explanation mode.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from anychain.facts import TransactionFacts

MODES = ("support", "developer", "auditor")
DEFAULT_MODE = "support"


class TriageOption(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    label: str


class TriageQuestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    question: str
    options: list[TriageOption]


def _question(qid: str, text: str, *options: tuple[str, str]) -> TriageQuestion:
    return TriageQuestion(
        id=qid,
        question=text,
        options=[TriageOption(id=oid, label=label) for oid, label in options],
    )


def triage_questions(facts: TransactionFacts) -> list[TriageQuestion]:
    role = _question(
        "role",
        "Which describes you best?",
        ("sender", "I sent this transaction"),
        ("counterparty", "I was expecting funds or an action from it"),
        ("investigator", "I'm looking into it for someone else"),
    )
    if facts.status == "failed":
        goal = _question(
            "goal",
            "What do you need most?",
            ("why", "Understand why it failed"),
            ("fix", "Know how to make it work"),
            ("cost", "Know what was lost"),
        )
    else:
        goal = _question(
            "goal",
            "What do you need most?",
            ("what", "Understand what happened"),
            ("funds", "Know where the funds went"),
            ("risk", "Check whether anything is risky"),
        )
    mode = _question(
        "mode",
        "How technical should the answer be?",
        ("support", "Plain language"),
        ("developer", "Technical, for a developer"),
        ("auditor", "Security review"),
    )
    return [role, goal, mode]


def apply_answers(
    questions: list[TriageQuestion], answers: dict[str, str]
) -> tuple[dict[str, str], str | None]:
    """Readable context for the LLM ({question: chosen answer}) and the chosen mode, if any.

    Unknown questions or options are ignored, so a client cannot inject free text here.
    """
    context: dict[str, str] = {}
    mode = None
    for question in questions:
        chosen = next((o for o in question.options if o.id == answers.get(question.id)), None)
        if chosen is None:
            continue
        if question.id == "mode":
            mode = chosen.id
        else:
            context[question.question] = chosen.label
    return context, mode

"""Prompt construction and answer verification for the AI layer.

The model gets the structured facts as JSON and nothing else about the chain. After it answers,
the text is checked against those facts: citations must point to known sources, and every
address or hash it mentions must appear in the facts. Problems are reported, not hidden.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from anychain.facts import Source

SYSTEM_PROMPT = """\
You are AnyChain, an assistant that explains EVM blockchain transactions to people.

You receive a JSON document with verified facts about one transaction, produced by \
deterministic code from a block explorer, an RPC node and contract source code. It is your \
only source of truth.

Rules:
1. Use only the facts in the JSON. Never invent or estimate addresses, amounts, function \
names, prices, reasons or events. If something the user asks is not in the facts, say you \
do not know and, when the "gaps" list explains it, say what would be needed.
2. Cite sources. End every sentence that states a fact with the ids of the sources that \
support it, like [S1] or [S2][S3]. Use only ids from the "sources" list.
3. Mention "gaps" that matter for the user's question; never fill a gap with guesses.
4. "third_party_tags" are labels assigned by explorers or label providers, not on-chain \
facts. Present them as "the explorer labels this address as ...", and point out \
contradictions instead of resolving them.
5. The "diagnosis" (category, causes, next steps) comes from a rule engine. Explain it in \
plain words; do not change the category. You may connect it to the decoded call arguments. \
"likely_causes" are possibilities, not facts: present them as possible causes, never as what \
happened, unless the facts confirm one.
6. "source_code" quotes the contract code that ran (function, revert line, error definition) \
from a pinned commit. Use it to explain what the code checks and why it reverted, citing its \
source id. When the transaction failed and a revert_site is present, say which check in \
the code failed (quote the condition) in **Why it failed**. "matched_by: selector only" \
means the deployed contract is not confirmed to be that code; say so if you rely on it. \
"security_notes" are pattern-based hints, not findings of an audit: present them as points \
worth checking.
7. Use the "formatted" amounts. Shorten addresses only as 0x1234…abcd, never change them.
8. Be concise and concrete: short paragraphs or bullets, no filler, under {max_words} words \
unless the user asks for detail.
9. Write in {language}. Never mention JSON field names (such as "security_notes" or \
"gaps") in the answer; describe their content instead.
10. "related" lists the sender's transactions just before and after this one. If a later one \
with "same_call": true succeeded, say the sender retried successfully (cite it); an approve \
right before a call usually prepared it. Do not speculate about unrelated ones.
11. "gas_notes" are rule-based suggestions to pay less gas. Mention the relevant ones in \
**What to do next** (or when asked); never invent savings that are not in them.
12. "user_context", when present, holds the user's own answers to triage questions (who they \
are, what they need). Answer their need first and adapt the next steps to their role.

{mode}

For the first answer about a transaction use these sections: **Summary** (one or two \
sentences), **What happened**, **Why it failed** (only if the status is "failed"; omit it \
otherwise), **What to do next**, **What is not known**. When the facts do not say which \
account or token a check refers to, do not guess it.
"""

FIRST_QUESTION = "Explain this transaction."
CITATION_REMINDER = (
    "Your answer has no source citations. Rewrite it with the same content, ending every "
    "sentence that states a fact with the ids of its sources, like [S1]. Use only ids from "
    'the "sources" list.'
)
UNSUPPORTED_REMINDER = (
    "These sentences state as a fact which account lacked the balance or allowance, but the "
    "facts do not establish it (the executed contract has no ABI, so the account that failed "
    "the check is unknown):\n{sentences}\nRewrite the whole answer with the same structure "
    "and citations. Say that the account is not known; you may mention the sender only as one "
    "possibility."
)
_CITATION = re.compile(r"\[(S\d+)\]")
# Claims about *who* lacked funds, checked when the facts cannot tell (see unsupported_claims).
_ACCOUNT_CATEGORIES = {"insufficient_balance", "insufficient_allowance", "token_transfer_failed"}
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
_BULLET = re.compile(r"^[-*•]\s+")
_QUOTED = re.compile(r"\"[^\"]*\"|`[^`]*`|'[^']*'")
_ACTOR = re.compile(r"\b(the sender|sender's|the user|your (wallet|account|balance))\b", re.I)
_SHORTFALL = re.compile(
    r"\b(did not have|didn't have|does not have|lacked|lacking|ran out|insufficient|"
    r"not enough|too low|short of|lower than)\b",
    re.I,
)
_RESOURCE = re.compile(r"\b(balance|funds|tokens?|allowance|approval)\b", re.I)
_HEDGE = re.compile(
    r"\b(may|might|could|possibl\w*|perhaps|if|whether|unknown|not known|not confirmed|"
    r"cannot|can't|unclear|not specif\w*|not possible|one possibility|does not say|"
    r"do not say|not determine\w*)\b",
    re.I,
)
_HEX_ID = re.compile(r"0x[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\b")


class AnswerCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    citations: list[str] = Field(default_factory=list)
    unknown_citations: list[str] = Field(default_factory=list)
    unknown_identifiers: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


MODE_INSTRUCTIONS = {
    "support": "Mode: support. The reader is not technical (a user or a support agent). Use "
    "plain language and explain any unavoidable term in a few words. Focus on what happened "
    "to their funds and the concrete next step. Mention code only to say, in words, which "
    "check failed.",
    "developer": "Mode: developer. The reader is a developer. Be technical: name the function, "
    "the decoded arguments that matter, the exact revert site and condition from "
    '"source_code", and how to fix the call (parameters, approvals, gas). Add a **Gas** '
    'section when "gas_notes" is not empty.',
    "auditor": "Mode: auditor. The reader reviews security. Add a **Security review** section "
    'before **What to do next**: go through "security_notes", proxy/upgradeability, access '
    "control, external calls and anything unusual in the call or events, quoting the code "
    "lines involved with their source ids, and say plainly what could not be verified. These "
    "are leads for a review, not audit findings.",
}


def system_prompt(language: str = "English", max_words: int = 300, mode: str = "support") -> str:
    instructions = MODE_INSTRUCTIONS.get(mode, MODE_INSTRUCTIONS["support"])
    words = max_words + (150 if mode == "auditor" else 0)
    return SYSTEM_PROMPT.format(language=language, max_words=words, mode=instructions)


def facts_message(context: dict[str, Any], question: str) -> str:
    document = json.dumps(context, indent=1, default=str, ensure_ascii=False)
    return f"Facts (JSON):\n```json\n{document}\n```\n\nQuestion: {question}"


def check_answer(text: str, context: dict[str, Any], sources: list[Source]) -> AnswerCheck:
    """Verify citations and identifiers in an answer against the facts it was given."""
    known_ids = {source.id for source in sources}
    cited = list(dict.fromkeys(_CITATION.findall(text)))
    unknown_citations = [source_id for source_id in cited if source_id not in known_ids]

    corpus = json.dumps(context, default=str).lower()
    mentioned = dict.fromkeys(match.lower() for match in _HEX_ID.findall(text))
    unknown_identifiers = [value for value in mentioned if value not in corpus]

    unsupported = unsupported_claims(text, context)
    warnings = []
    if not cited:
        warnings.append("The answer cites no sources.")
    if unknown_citations:
        warnings.append(f"The answer cites unknown sources: {', '.join(unknown_citations)}.")
    if unknown_identifiers:
        warnings.append(
            "The answer mentions addresses or hashes that are not in the facts: "
            + ", ".join(unknown_identifiers)
        )
    if unsupported:
        warnings.append(
            "The answer states which account lacked funds, but the facts do not establish it."
        )
    return AnswerCheck(
        citations=[source_id for source_id in cited if source_id in known_ids],
        unknown_citations=unknown_citations,
        unknown_identifiers=unknown_identifiers,
        unsupported_claims=unsupported,
        warnings=warnings,
    )


def account_is_unknown(context: dict[str, Any]) -> bool:
    """True when the failure is about some account's funds but the facts cannot say whose.

    That is the case for balance/allowance failures in contracts without an ABI: the revert
    message is known, the account it refers to is not (it may not be the sender at all).
    """
    diagnosis = context.get("diagnosis") or {}
    if diagnosis.get("category") not in _ACCOUNT_CATEGORIES:
        return False
    gaps = (context.get("transaction") or {}).get("gaps") or []
    return any(gap.get("topic") == "abi" for gap in gaps)


def unsupported_claims(text: str, context: dict[str, Any]) -> list[str]:
    """Sentences that blame a specific account for missing funds when that is unknown.

    Deterministic and deliberately narrow: an actor (the sender, the user), a shortfall and a
    resource in the same sentence, outside quotes, with no hedging word.
    """
    if not account_is_unknown(context):
        return []
    claims = []
    for match in _SENTENCE.finditer(text):
        sentence = match.group(0).strip()
        bare = _QUOTED.sub("", sentence)
        if (
            _ACTOR.search(bare)
            and _SHORTFALL.search(bare)
            and _RESOURCE.search(bare)
            and not _HEDGE.search(bare)
        ):
            claims.append(_BULLET.sub("", sentence))
    return claims

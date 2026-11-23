"""Prompt construction and answer verification for the AI layer.

The model gets the structured facts as JSON and nothing else about the chain. After it answers,
the text is checked against those facts: citations must point to known sources, and every
address or hash it mentions must appear in the facts. Problems are reported, not hidden.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext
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
plain words; do not change the category. For "already_processed", the facts show the action \
had been done before, not who did it: never say someone else did it unless the facts name \
that transaction. You may connect it to the decoded call arguments. \
"likely_causes" are possibilities, not facts: present them as possible causes, never as what \
happened, unless the facts confirm one.
6. "source_code" quotes contract code located for this transaction (function, revert line, \
error definition), either from the explorer's verified source of the executed contract or \
from a pinned repository commit; "matched_by" says how it was tied to the transaction. Use it \
to explain what the code checks, citing its source id. When the transaction failed and a \
revert_site without "candidate" is present, say which check in the code failed (quote the \
condition) in **Why it failed**. Entries with "candidate": true are not proven to be the code \
that ran (found by a name, a selector or text, or not identical to the deployed source): \
present them as "possibly" or "a matching check in", never as the exact line that failed or \
the code that ran. Never claim that a repository commit is what was deployed. \
"security_notes" are pattern-based hints, not findings of an audit: present them as points \
worth checking.
7. Use the "formatted" amounts exactly. Decoded call arguments are raw integers in the \
token's smallest unit: never convert them or attach a token symbol to them. Shorten \
addresses only as 0x1234…abcd, never change them. "transfers" lists only movements that \
took effect. "value" is what the sender attached: when "value_outcome" is "returned" the \
transaction reverted and that value never left the sender (only the fee was paid); when it \
is "not_settled" nothing has moved yet.
8. Be concise and concrete: short paragraphs or bullets, no filler, under {max_words} words \
unless the user asks for detail.
9. Write in {language}. Never mention JSON field names (such as "security_notes" or \
"gaps") in the answer; describe their content instead.
10. "related" lists the sender's transactions just before and after this one. A later one \
with "same_method": true only shares the contract and method. Call it a successful retry \
only when it succeeded and "same_arguments" is true (adjusted deadline or minimum amounts \
still count as the same call; cite it). If "same_arguments" is false, it is a different call \
(for example another payment), not a retry. If "same_arguments" is missing, say it may be a \
retry but its arguments were not compared. An approve right before a call usually prepared \
it. Do not speculate about unrelated ones.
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
AMOUNT_REMINDER = (
    "These amounts are not in the facts: {amounts}. Rewrite the whole answer with the same "
    'structure and citations, using only the "formatted" amounts from the facts.'
)
STATUS_REMINDER = (
    "These sentences say the transaction succeeded, but the facts give its status as failed "
    "or pending (a reverted transaction moves no funds):\n{sentences}\nRewrite the whole answer "
    "with the same structure and citations, stating the status as the facts give it."
)
ATTRIBUTION_REMINDER = (
    "These sentences say another person or account completed the action first, but the facts "
    "only show that it had already been done, not by whom (it may have been an earlier "
    "transaction of the same sender):\n{sentences}\nRewrite the whole answer with the same "
    "structure and citations, saying the action had already been completed and that who "
    "completed it is not known from these facts."
)
NUMBER_REMINDER = (
    "These numbers are not in the facts: {numbers}. Rewrite the whole answer with the same "
    "structure and citations, using only numbers that appear in the facts (gas, fees, "
    "amounts, nonces, blocks) and no estimates."
)
UNCITED_REMINDER = (
    "These sentences state facts without a source id:\n{sentences}\nRewrite the whole answer "
    "with the same content, ending each of them with the ids of the sources that support it, "
    "or remove the sentence if no source supports it."
)
_CITATION = re.compile(r"\[(S\d+)\]")
# Any number in the answer that is not part of an identifier, a citation or a standard name
# (ERC-20, uint256, EIP-1559): checked against every number in the facts.
_NUMBER = re.compile(r"(?<![\w.,\-/:#\[])(\d[\d.,]*\d|\d)(?![\w%\-]|[.,]\d)")
_NOT_NUMBERS = re.compile(
    r"0x[0-9a-fA-F]+|\[S\d+\]|\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+Z?)?|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)
# Words that make a sentence a statement about this transaction, so it needs a source id.
_FACT_WORD = re.compile(
    r"\b(fail\w*|revert\w*|succe\w*|transferr\w*|sent|received|paid|fees?|gas|called|"
    r"emitted|balance|allowance|approv\w*|falh\w*|reverteu|enviou|recebeu|pagou|taxa|"
    r"chamou|saldo)\b",
    re.I,
)
_FENCED = re.compile(r"```.*?(```|$)", re.S)  # quoted code: not a statement of fact
_ADVICE_HEADING = re.compile(
    r"what to do|next steps?|gas\b|security review|o que fazer|próximos passos|revisão", re.I
)
_IMPERATIVE = re.compile(
    r"(check|request|simulate|use|wait|consider|contact|retry|resubmit|increase|lower|raise|"
    r"approve|review|verify|make sure|ensure|avoid|try|do not|don't|verifique|confira|use|"
    r"aguarde|considere|tente|aumente|reduza|aprove|evite|não)\b",
    re.I,
)
_HEADING = re.compile(r"^\s*(\*\*[^*]+\*\*|#+ .*)\s*$")
# Claims about *who* lacked funds, checked when the facts cannot tell (see unsupported_claims).
_ACCOUNT_CATEGORIES = {"insufficient_balance", "insufficient_allowance", "token_transfer_failed"}
# A sentence ends at . ! or ? followed by a space or the end, so "0.00042 ETH" stays whole.
_SENTENCE = re.compile(r"(?:[^.!?\n]|[.!?](?=[^\s.!?]))+[.!?]*")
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
# "50 USDC", "0,49638602 ETH", "1.234,5 USDC": a number followed by a token symbol.
_AMOUNT = re.compile(r"(?<![\w.,])(\d[\d.,]*\d|\d)\s*([A-Za-z][A-Za-z0-9.]{0,11})\b")
# Statements that the analyzed transaction succeeded or moved funds (English and Portuguese).
_SUCCESS_CLAIM = re.compile(
    r"\b(succeeded|was successful|completed successfully|went through|"
    r"foi bem[- ]sucedida|teve sucesso|concluída com sucesso|foi concluída)\b",
    re.I,
)
_FAILURE_WORD = re.compile(r"\b(fail\w*|revert\w*|falh\w*|revertid\w*|reverteu)\b", re.I)
# "someone else filled it": attribution of an already-processed action to another party.
_OTHER_PARTY = re.compile(
    r"\b(someone else|somebody else|another (party|user|person|account|wallet|relayer|address)|"
    r"a different (party|user|person|account|wallet|relayer|address)|"
    r"other (part(y|ies)|users?|relayers?|accounts?)|a third party|"
    r"outra (pessoa|parte|conta|carteira)|outro (usuário|relayer|endereço)|"
    r"(um )?terceiro|alguém mais|outra pessoa)\b",
    re.I,
)
_OTHER_TX = re.compile(
    r"\b(retr\w*|later|another|next|previous|earlier|approv\w*|other|"
    r"nova|outra|seguinte|posterior|anterior|tentativa|reenvi\w*|aprova\w*)\b",
    re.I,
)


class AnswerCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    citations: list[str] = Field(default_factory=list)
    unknown_citations: list[str] = Field(default_factory=list)
    unknown_identifiers: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    attribution_claims: list[str] = Field(default_factory=list)
    unknown_amounts: list[str] = Field(default_factory=list)
    unknown_numbers: list[str] = Field(default_factory=list)
    uncited_sentences: list[str] = Field(default_factory=list)
    status_claims: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


MODE_INSTRUCTIONS = {
    "support": "Mode: support. The reader is not technical (a user or a support agent). Use "
    "plain language and explain any unavoidable term in a few words. Focus on what happened "
    "to their funds and the concrete next step. Mention code only to say, in words, which "
    "check failed.",
    "developer": "Mode: developer. The reader is a developer. Be technical: name the function, "
    "the decoded arguments that matter, the revert site and condition from "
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
    amounts = unknown_amounts(text, context)
    contradictions = status_claims(text, context)
    attributions = attribution_claims(text, context)
    numbers = unknown_numbers(text, context)
    uncited = uncited_sentences(text) if cited else []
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
    if attributions:
        warnings.append(
            "The answer says another party completed the action first, but the facts do not "
            "show who did."
        )
    if amounts:
        warnings.append(
            "The answer states amounts that are not in the facts: " + ", ".join(amounts) + "."
        )
    if numbers:
        warnings.append(
            "The answer states numbers that are not in the facts: " + ", ".join(numbers) + "."
        )
    if uncited:
        warnings.append(
            f"{len(uncited)} sentence(s) state facts without a source id; they are not tied "
            "to the evidence."
        )
    if contradictions:
        status = (context.get("transaction") or {}).get("status")
        warnings.append(f"The answer says the transaction succeeded, but its status is {status}.")
    return AnswerCheck(
        citations=[source_id for source_id in cited if source_id in known_ids],
        unknown_citations=unknown_citations,
        unknown_identifiers=unknown_identifiers,
        unsupported_claims=unsupported,
        attribution_claims=attributions,
        unknown_amounts=amounts,
        unknown_numbers=numbers,
        uncited_sentences=uncited,
        status_claims=contradictions,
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


def attribution_claims(text: str, context: dict[str, Any]) -> list[str]:
    """Sentences that name another party as having completed an already-processed action.

    An "already processed" revert (RelayFilled, already claimed, ...) proves the action was
    done before, not who did it: an earlier transaction of the same sender fits as well.
    """
    diagnosis = context.get("diagnosis") or {}
    if diagnosis.get("category") != "already_processed":
        return []
    claims = []
    for match in _SENTENCE.finditer(text):
        sentence = match.group(0).strip()
        bare = _QUOTED.sub("", sentence)
        if _OTHER_PARTY.search(bare) and not _HEDGE.search(bare):
            claims.append(_BULLET.sub("", sentence))
    return claims


def unknown_amounts(text: str, context: dict[str, Any]) -> list[str]:
    """Amounts of a known asset in the answer that match no amount of that asset in the facts.

    Only numbers followed by a symbol that appears in the facts are checked (USDC, ETH, ...),
    so ordinary numbers (gas, nonces, percentages) are left alone. A rounded figure passes when
    a fact rounds to it, and both 1,234.5 and 1.234,5 notations are accepted.
    """
    corpus = json.dumps(context, default=str, ensure_ascii=False)
    known: dict[str, set[Decimal]] = {}
    for number, symbol in _AMOUNT.findall(corpus):
        for value in _parse_number(number, english_only=True):
            known.setdefault(symbol.upper(), set()).add(value)
    problems = []
    for match in _AMOUNT.finditer(_QUOTED.sub("", text)):
        number, symbol = match.groups()
        facts_values = known.get(symbol.upper())
        if not facts_values:
            continue
        candidates = _parse_number(number)
        if not any(_matches(value, fact) for value in candidates for fact in facts_values):
            problems.append(match.group(0).strip())
    return list(dict.fromkeys(problems))


def unknown_numbers(text: str, context: dict[str, Any]) -> list[str]:
    """Numbers in the answer that no number in the facts equals or rounds to.

    Complements ``unknown_amounts`` (numbers with a token symbol): a cited "42,000 gas" when
    the facts say 21000 is caught here. Small integers (under 100: counts, list items, a
    single retry) and percentages are left alone, since they are often worded, not copied.
    """
    corpus = _NOT_NUMBERS.sub(" ", json.dumps(context, default=str, ensure_ascii=False))
    known = {
        value
        for match in _NUMBER.finditer(corpus.replace('"', " "))
        for value in _parse_number(match.group(1), english_only=True)
    }
    symbols = {symbol.upper() for _, symbol in _AMOUNT.findall(corpus)}
    bare = _NOT_NUMBERS.sub(" ", _QUOTED.sub(" ", _FENCED.sub(" ", text)))
    problems = []
    for match in _NUMBER.finditer(bare):
        number = match.group(1)
        follows = bare[match.end() :].lstrip()
        word = re.match(r"[A-Za-z][A-Za-z0-9.]{0,11}", follows)
        if word and word.group(0).upper() in symbols:
            continue  # an amount of a known asset: unknown_amounts checks it per symbol
        values = _parse_number(number)
        if all(value < 100 and value == value.to_integral_value() for value in values):
            continue
        if not any(_matches(value, fact) for value in values for fact in known):
            problems.append(number)
    return list(dict.fromkeys(problems))


def uncited_sentences(text: str) -> list[str]:
    """Sentences that state a fact about the transaction but carry no source id.

    A sentence counts as factual when it has a number, an address/hash or a word such as
    failed, paid or fee; hedged sentences (what is not known), questions and headings do not
    need a citation, and neither does advice (an imperative sentence, or anything under a
    "What to do next" heading). A citation right after the sentence's full stop still counts.
    """
    sentences = []
    advice = False
    for line in _FENCED.sub("", text).splitlines():
        if _HEADING.match(line):
            advice = bool(_ADVICE_HEADING.search(line))
            continue
        if advice:
            continue
        for match in _SENTENCE.finditer(line):
            sentence = match.group(0).strip()
            after = line[match.end() : match.end() + 8]
            bare = _QUOTED.sub("", sentence)
            if (
                not sentence
                or sentence.endswith("?")
                or _CITATION.search(sentence)
                or _CITATION.match(after.lstrip())
                or _HEDGE.search(bare)
                or not (_FACT_WORD.search(bare) or re.search(r"\d|0x[0-9a-f]", bare, re.I))
                or len(bare.split()) < 4
                or _IMPERATIVE.match(_BULLET.sub("", bare))
            ):
                continue
            sentences.append(_BULLET.sub("", sentence))
    return sentences


def status_claims(text: str, context: dict[str, Any]) -> list[str]:
    """Sentences saying the analyzed transaction succeeded when it failed or is pending.

    Narrow on purpose: a success word, no hedge or failure word, and no mention of another
    transaction (a later retry that succeeded is a legitimate statement).
    """
    status = (context.get("transaction") or {}).get("status")
    if status not in ("failed", "pending"):
        return []
    claims = []
    for match in _SENTENCE.finditer(_QUOTED.sub("", text)):
        sentence = match.group(0).strip()
        if (
            _SUCCESS_CLAIM.search(sentence)
            and not _HEDGE.search(sentence)
            and not _FAILURE_WORD.search(sentence)
            and not _OTHER_TX.search(sentence)
        ):
            claims.append(_BULLET.sub("", sentence))
    return claims


def _parse_number(number: str, english_only: bool = False) -> list[Decimal]:
    """Possible values of a number written in English (1,234.5) or Portuguese (1.234,5)."""
    readings = [number.replace(",", "")]
    if not english_only:
        readings.append(number.replace(".", "").replace(",", "."))
    values = []
    for reading in readings:
        try:
            values.append(Decimal(reading))
        except InvalidOperation:
            continue
    return values


def _matches(value: Decimal, fact: Decimal) -> bool:
    if value == fact:
        return True
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        return False
    # "about 0.4964 ETH" for 0.49638602: the fact rounded (or truncated) to the shown digits.
    with localcontext() as ctx:
        ctx.prec = 200  # uint256 amounts have up to 78 digits
        places = Decimal(1).scaleb(exponent)
        try:
            rounded = fact.quantize(places), fact.quantize(places, rounding=ROUND_DOWN)
        except InvalidOperation:
            return False
    return value in rounded

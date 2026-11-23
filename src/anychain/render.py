"""Plain-text rendering of transaction facts. Deterministic: no AI involved."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from eth_utils.address import to_checksum_address

from anychain.facts import Party, TransactionFacts, Transfer

if TYPE_CHECKING:
    from anychain.diagnosis import Diagnosis
    from anychain.gas import GasNote
    from anychain.grounding import Grounding

MAX_ARG_CHARS = 120


def address(value: str | None, label: str | None = None) -> str:
    if not value:
        return "-"
    text = to_checksum_address(value) if len(value) == 42 else value
    return f"{text} ({label})" if label else text


def party(value: Party | None) -> str:
    if value is None:
        return "-"
    text = address(value.address, value.label)
    if value.implementation:
        logic = address(value.implementation, value.implementation_label)
        text += f", proxy for {logic}"
    return text


def render_facts(facts: TransactionFacts) -> str:
    lines = [
        f"Transaction {facts.hash}",
        f"Network: {facts.network} (chain {facts.chain_id}) | Status: {facts.status.upper()}"
        + (f" | Block {facts.block_number}" if facts.block_number else "")
        + (f" | {facts.timestamp:%Y-%m-%d %H:%M:%S} UTC" if facts.timestamp else ""),
        f"From: {party(facts.sender)}",
        f"To:   {party(facts.target)}"
        if facts.target
        else f"Created contract: {address(facts.created_contract)}",
        f"Value: {facts.value.formatted}{_value_note(facts)}"
        + f" | Fee: {facts.fee.formatted if facts.fee else '-'}"
        + (" (partial)" if facts.fee_partial else "")
        + (
            f" | Gas used {facts.gas_used:,} of {facts.gas_limit:,}"
            if facts.gas_used and facts.gas_limit
            else ""
        ),
    ]
    for note in (facts.sender.note, facts.target.note if facts.target else None):
        if note:
            lines.append(f"Note: {note}")
    for who in (facts.sender, facts.target):
        if who and who.third_party_tags:
            lines.append(
                f"Explorer labels for {address(who.address)} (third-party, not on-chain): "
                + ", ".join(who.third_party_tags)
            )

    if facts.call:
        call = facts.call
        if call.function:
            lines.append(f"\nCall: {call.signature} [ABI: {call.decoded_with}]")
            lines += [f"  {name} = {_short(value)}" for name, value in call.arguments.items()]
        else:
            lines.append(f"\nCall: unknown function, selector {call.selector} (no ABI)")

    if facts.transfers:
        lines.append("\nTransfers:")
        lines += [f"  - {_transfer(item)}" for item in facts.transfers]

    if facts.events:
        lines.append("\nEvents:")
        for event in facts.events:
            emitter = address(event.contract, event.contract_label)
            if event.name:
                args = ", ".join(f"{k}={_short(v, 40)}" for k, v in event.arguments.items())
                lines.append(f"  #{event.log_index} {event.name}({args}) from {emitter}")
            else:
                lines.append(f"  #{event.log_index} undecoded log from {emitter}")

    if facts.failure:
        failure = facts.failure
        lines.append("\nFailure:")
        revert = failure.revert
        if revert is not None:
            detail = revert.message or revert.signature or revert.selector or revert.raw
            lines.append(f"  Revert ({revert.kind}): {detail}")
            if revert.params:
                lines += [f"    {p.name} = {_short(p.value)}" for p in revert.params]
            lines.append(f"  How it was obtained: {failure.revert_source}")
        if failure.out_of_gas:
            lines.append("  The transaction used all of its gas limit (out of gas).")
        for frame in failure.failed_internal_calls:
            lines.append(
                f"  Failed internal {frame.type}: {address(frame.sender)} -> {address(frame.to)}"
                f" ({frame.error or 'no error message'})"
            )

    if facts.gaps:
        lines.append("\nWhat is unknown:")
        lines += [f"  - [{gap.topic}] {gap.detail}" for gap in facts.gaps]

    lines.append("\nSources:")
    lines += [f"  [{source.id}] {source.title}: {source.url}" for source in facts.sources]
    return "\n".join(lines)


def render_related(facts: TransactionFacts) -> str:
    if not facts.related:
        return ""
    lines = [f"Sender's nearby transactions (nonce {facts.nonce}):"]
    for item in facts.related:
        target = address(item.to, item.to_label)
        same = ""
        if item.same_method:
            same = {
                True: "  <- same method and arguments",
                False: "  <- same method, different arguments: "
                + ", ".join(item.differing_arguments),
                None: "  <- same method (arguments not compared)",
            }[item.same_arguments]
        lines.append(
            f"  nonce {item.nonce} ({item.position}) {item.status:<7} "
            f"{item.method or 'transfer'} -> {target}{same}"
        )
    return "\n".join(lines)


def render_gas(notes: list[GasNote]) -> str:
    if not notes:
        return ""
    lines = ["Gas notes:"]
    lines += [f"  - [{note.audience}] {note.title}: {note.detail}" for note in notes]
    return "\n".join(lines)


def _transfer(item: Transfer) -> str:
    what = item.amount.formatted if item.amount else f"token #{item.token_id}"
    if item.standard == "ERC-721":
        what = f"{item.token_label or 'NFT'} #{item.token_id}"
    elif item.token and not (item.amount and item.amount.symbol):
        what += f" of token {address(item.token)}"
    return f"{what} from {address(item.sender)} to {address(item.recipient)} ({item.via})"


def _value_note(facts: TransactionFacts) -> str:
    if facts.value_outcome == "returned":
        return " (reverted: not transferred, stayed with the sender)"
    if facts.value_outcome == "not_settled":
        return " (pending: not transferred yet)"
    return ""


def _short(value: Any, limit: int = MAX_ARG_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def render_diagnosis(diagnosis: Diagnosis) -> str:
    lines = [
        f"Diagnosis: {diagnosis.headline}",
        f"Category: {diagnosis.category} | Confidence: {diagnosis.confidence}",
        "Evidence:",
        *[f"  - {item}" for item in diagnosis.evidence],
        "Likely causes:",
        *[f"  - {item}" for item in diagnosis.likely_causes],
        "Next steps:",
        *[f"  {n}. {item}" for n, item in enumerate(diagnosis.next_steps, start=1)],
    ]
    if diagnosis.state_checks:
        lines.append("On-chain checks (eth_call):")
        for check in diagnosis.state_checks:
            lines.append(f"  - {check.description}: {check.result}")
            lines.append(f"    {check.note}")
    if diagnosis.gaps:
        lines.append("Not checked:")
        lines += [f"  - {gap.detail}" for gap in diagnosis.gaps]
    return "\n".join(lines)


def render_grounding(grounding: Grounding) -> str:
    lines = []
    for snippet in grounding.snippets:
        where = f"{snippet.contract}.{snippet.name}" if snippet.contract else snippet.name
        status = "candidate, not proven to be what ran" if snippet.candidate else "confirmed"
        lines.append(f"Source: {where} [{snippet.kind}, {status}; matched by {snippet.matched_by}]")
        if snippet.origin == "verified_source":
            lines.append(f"  {snippet.path} in the explorer's verified source: {snippet.url}")
        else:
            lines.append(f"  {snippet.url}")
        numbered = snippet.code.splitlines()
        lines += [f"  {snippet.start_line + n:>5} | {text}" for n, text in enumerate(numbered)]
        if snippet.truncated:
            lines.append("        | ... (truncated)")
    if grounding.security_notes:
        lines.append("Security notes (pattern-based, not an audit):")
        for note in grounding.security_notes:
            lines.append(f"  - [{note.severity}] {note.title}: {note.detail}")
            if note.url:
                lines.append(f"    {note.url}")
    if grounding.gaps:
        lines.append("Not found in source code:")
        lines += [f"  - {gap.detail}" for gap in grounding.gaps]
    return "\n".join(lines)

"""Gas notes: deterministic, fact-based suggestions to spend less gas next time.

Each rule looks at one measurable thing (fees paid, the sender's neighbouring transactions, the
code that ran) and only fires when the data supports it. Notes say what the saving would be
when it can be computed, and cite the sources the rule read.
"""

from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from anychain.facts import TransactionFacts, TxKind
from anychain.grounding import Grounding, SnippetKind

NATIVE_TRANSFER_GAS = 21_000
HIGH_TIP_SHARE = Decimal("0.25")  # tip above a quarter of the gas price is worth a look
APPROVAL_METHODS = {"approve", "increaseAllowance"}
_STRING_REVERT = re.compile(r"\b(require\s*\(.*,\s*[\"']|revert\s*\(\s*[\"'])")


class GasNote(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    detail: str
    audience: str  # "sender" (how the transaction was sent) or "contract" (how the code is written)
    sources: list[str] = Field(default_factory=list)
    url: str | None = None  # code location, for notes about the contract itself


def gas_notes(facts: TransactionFacts, grounding: Grounding | None = None) -> list[GasNote]:
    notes: list[GasNote] = []
    tx_source = facts.sources[0].id if facts.sources else None
    cited = [tx_source] if tx_source else []

    if facts.status == "failed" and facts.fee is not None:
        notes.append(
            GasNote(
                title="Simulate before sending",
                detail=f"This reverted transaction still cost {facts.fee.formatted}. Running the "
                "same call with eth_call or eth_estimateGas first (most wallets do this as a "
                "simulation) reverts for free and would have shown the error before paying.",
                audience="sender",
                sources=cited,
            )
        )

    tip_note = _tip_note(facts, cited)
    if tip_note is not None:
        notes.append(tip_note)

    approval = next(
        (
            related
            for related in facts.related
            if related.position == "before"
            and related.method in APPROVAL_METHODS
            and facts.nonce is not None
            and related.nonce is not None
            and facts.nonce - related.nonce <= 2
            and _call_mentions(facts, related.to)
        ),
        None,
    )
    if approval is not None and facts.kind is TxKind.CONTRACT_CALL:
        cost = f" (it cost {approval.fee.formatted})" if approval.fee else ""
        notes.append(
            GasNote(
                title="Separate approval transaction",
                detail="The sender sent an approve transaction right before this call"
                f"{cost}. With tokens that support EIP-2612 permit, or through Permit2, the "
                "approval can be signed off-chain and travel inside the same call, saving one "
                "transaction each time.",
                audience="sender",
                sources=approval.sources,
            )
        )

    if facts.kind is TxKind.NATIVE_TRANSFER and facts.gas_used == NATIVE_TRANSFER_GAS:
        notes.append(
            GasNote(
                title="Already minimal",
                detail="A plain transfer to a wallet uses the protocol minimum of 21,000 gas; "
                "only the gas price could have been lower.",
                audience="sender",
                sources=cited,
            )
        )

    if grounding is not None:
        notes.extend(_code_notes(grounding))
    return notes


def _call_mentions(facts: TransactionFacts, address: str | None) -> bool:
    """True when the decoded call's arguments include this address (e.g. the token spent)."""
    if not address or facts.call is None:
        return False
    return address.lower() in str(facts.call.arguments).lower()


def _tip_note(facts: TransactionFacts, cited: list[str]) -> GasNote | None:
    if facts.priority_fee_gwei is None or facts.gas_price_gwei is None:
        return None
    tip = Decimal(facts.priority_fee_gwei)
    price = Decimal(facts.gas_price_gwei)
    if price == 0 or tip / price < HIGH_TIP_SHARE:
        return None
    share = int(tip / price * 100)
    return GasNote(
        title="High priority fee",
        detail=f"{share}% of the gas price ({facts.priority_fee_gwei} of "
        f"{facts.gas_price_gwei} gwei) was priority tip on top of a base fee of "
        f"{facts.base_fee_gwei} gwei. Unless the transaction was time-critical, a lower "
        "max priority fee would very likely have been included as well.",
        audience="sender",
        sources=cited,
    )


def _code_notes(grounding: Grounding) -> list[GasNote]:
    notes = []
    for snippet in grounding.snippets:
        if snippet.kind is SnippetKind.REVERT_SITE and _STRING_REVERT.search(snippet.code):
            notes.append(
                GasNote(
                    title="Revert strings instead of custom errors",
                    detail=f"{snippet.contract or 'The contract'} reverts with a string message "
                    "here. Custom errors (Solidity 0.8.4+) are cheaper to deploy and to revert "
                    "with, and can carry the values that failed.",
                    audience="contract",
                    url=snippet.url,
                )
            )
            break
    return notes

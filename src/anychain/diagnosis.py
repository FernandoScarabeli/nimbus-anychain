"""Rule-based failure diagnosis. Deterministic: every conclusion cites the fact that triggered it.

The revert payload is classified into a failure category (slippage, balance, allowance,
permission, ...). Each category carries the usual causes and concrete next steps. When the
category involves a token balance or allowance, the current on-chain state is read with
``eth_call`` and reported as context, clearly labeled as *current* state rather than the state
at the time of the transaction.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from eth_abi.abi import encode
from pydantic import BaseModel, ConfigDict, Field

from anychain.abi.decoder import RevertKind
from anychain.errors import UpstreamError
from anychain.facts import Gap, TransactionFacts, format_amount
from anychain.models import TokenInfo
from anychain.render import address
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient

log = logging.getLogger(__name__)

BALANCE_OF = "0x70a08231"
ALLOWANCE = "0xdd62ed3e"


class Category(StrEnum):
    OUT_OF_GAS = "out_of_gas"
    SLIPPAGE = "slippage"
    INSUFFICIENT_LIQUIDITY = "insufficient_liquidity"
    INSUFFICIENT_BALANCE = "insufficient_balance"
    INSUFFICIENT_ALLOWANCE = "insufficient_allowance"
    TOKEN_TRANSFER_FAILED = "token_transfer_failed"
    PERMISSION = "permission"
    INVALID_SIGNATURE = "invalid_signature"
    DEADLINE = "deadline_expired"
    PAUSED = "paused"
    NOT_PAUSED = "not_paused"
    ALREADY_PROCESSED = "already_processed"
    WRONG_VALUE = "wrong_native_value"
    INVALID_INPUT = "invalid_input"
    ARITHMETIC = "arithmetic_error"
    ASSERTION = "assertion_failed"
    UNRECOGNIZED_REASON = "unrecognized_reason"
    UNKNOWN_CUSTOM_ERROR = "unknown_custom_error"
    NO_REASON = "no_revert_reason"
    UNKNOWN = "unknown"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class StateCheck(_Model):
    """A read-only eth_call made to add on-chain context to the diagnosis."""

    description: str
    call: str
    block: str
    result: str
    note: str
    endpoint: str
    # Structured parts, so an interface can phrase the check in its own language.
    kind: str = ""  # "balance" or "allowance"
    account: str = ""  # whose balance, or who granted the allowance
    account_role: str = ""
    spender: str | None = None
    spender_role: str | None = None
    asset: str = ""  # token symbol, or its address when it has none
    value: str = ""  # formatted amount read
    needed: str | None = None  # formatted amount the call needed
    enough: bool | None = None


class Diagnosis(_Model):
    category: Category
    headline: str
    confidence: Confidence
    evidence: list[str]
    likely_causes: list[str]
    next_steps: list[str]
    state_checks: list[StateCheck] = Field(default_factory=list)
    gaps: list[Gap] = Field(default_factory=list)  # relevant reads that failed
    sources: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class _Playbook:
    headline: str
    causes: tuple[str, ...]
    steps: tuple[str, ...]


# Ordered: the first matching pattern wins, so specific patterns come before generic ones.
_PATTERNS: tuple[tuple[Category, re.Pattern[str]], ...] = tuple(
    (category, re.compile(pattern, re.IGNORECASE))
    for category, pattern in (
        (
            Category.SLIPPAGE,
            r"insufficient.?output|excessive.?input|too.?little.?received|"
            r"too.?much.?requested|slippage|min.?(amount|return|out)|price.?impact|"
            r"output.?amount|return.?amount",
        ),
        (Category.INSUFFICIENT_LIQUIDITY, r"insufficient.?liquidity|liquidity"),
        (Category.INSUFFICIENT_ALLOWANCE, r"allowance|not.?approved|insufficient.?approval"),
        (
            Category.TOKEN_TRANSFER_FAILED,
            r"transfer.?from.?failed|^stf$|transfer.?failed|"
            r"safeerc20|transferhelper",
        ),
        (Category.INSUFFICIENT_BALANCE, r"balance|insufficient.?funds|exceeds.?balance"),
        (Category.INVALID_SIGNATURE, r"signature|ecdsa|signer"),
        (
            Category.PERMISSION,
            r"owner|unauthori[sz]ed|not.?authori[sz]ed|access.?control|"
            r"forbidden|not.?allowed|caller.?is.?not|only[A-Z_ ]|missing.?role|permission|"
            r"access.?denied|onlyowner|notowner",
        ),
        (Category.DEADLINE, r"expired|deadline|too.?late|timeout"),
        # Polarity matters: "Pausable: not paused" / ExpectedPause mean the call needs the
        # contract to BE paused, the opposite of "paused" / EnforcedPause.
        (Category.NOT_PAUSED, r"not.?paused|expected.?pause|must.?be.?paused|only.?when.?paused"),
        (Category.PAUSED, r"paused|pausable|enforced.?pause"),
        (
            Category.ALREADY_PROCESSED,
            r"already|filled|claimed|executed|duplicate|used.?nonce|"
            r"nonce.?used|replay",
        ),
        (
            Category.WRONG_VALUE,
            r"msg.?value|insufficient.?value|value.?mismatch|invalid.?value|"
            r"incorrect.?(eth|value)",
        ),
        (
            Category.INVALID_INPUT,
            r"invalid|zero.?address|identical|wrong|bad.?input|"
            r"not.?supported|unsupported",
        ),
    )
)

_PLAYBOOKS: dict[Category, _Playbook] = {
    Category.OUT_OF_GAS: _Playbook(
        "The transaction ran out of gas.",
        (
            "The gas limit was set below what the execution needed.",
            "The contract did more work than when the gas was estimated (state changed "
            "between estimation and inclusion, or a loop grew).",
        ),
        (
            "Re-estimate gas with eth_estimateGas against the current state.",
            "Resubmit with a higher gas limit (for example 20-30% above the estimate).",
            "If it keeps failing, check for unbounded loops or very large inputs in the call.",
        ),
    ),
    Category.SLIPPAGE: _Playbook(
        "The trade would have returned less than the minimum the sender accepted (slippage).",
        (
            "The price moved between quoting and execution (other trades in the same or "
            "earlier blocks).",
            "The slippage tolerance (minimum output) was too tight for the pool's volatility.",
            "The pool has low liquidity, so the trade itself moved the price a lot.",
        ),
        (
            "Request a fresh quote and resubmit.",
            "If the price is acceptable, widen the slippage tolerance slightly; very wide "
            "tolerances expose the trade to sandwich attacks.",
            "Check the pool's liquidity; split large trades or use another route.",
        ),
    ),
    Category.INSUFFICIENT_LIQUIDITY: _Playbook(
        "The pool or protocol did not have enough liquidity for this operation.",
        (
            "The pool reserves are too small for the requested amount.",
            "The route goes through an empty or newly created pool.",
        ),
        (
            "Reduce the amount or route the trade through deeper pools.",
            "Check the pool reserves on the explorer before retrying.",
        ),
    ),
    Category.INSUFFICIENT_BALANCE: _Playbook(
        "An account did not have enough balance for the operation.",
        (
            "The account paying (often the sender, but not always) held less of the token or "
            "native currency than the amount being moved.",
            "A previous transaction spent the balance before this one was included.",
            "Fees or transfer taxes on the token reduce the amount actually available.",
        ),
        (
            "Check the balance of the paying account in the token involved and lower the amount "
            "if needed.",
            "Wait for pending transactions that spend the same balance before retrying.",
        ),
    ),
    Category.INSUFFICIENT_ALLOWANCE: _Playbook(
        "The account moving the tokens was not allowed to spend enough of the holder's "
        "tokens (allowance).",
        (
            "approve() was never called for this spender, or for a smaller amount.",
            "The allowance was consumed by an earlier transaction.",
        ),
        (
            "The token holder calls approve(spender, amount) for the account or contract that "
            "moves the tokens, then retry.",
            "Prefer approving the exact amount instead of an unlimited allowance.",
        ),
    ),
    Category.TOKEN_TRANSFER_FAILED: _Playbook(
        "A token transfer inside the call failed.",
        (
            "Insufficient token balance of the payer.",
            "Missing or too small allowance for the contract moving the tokens.",
            "The token blocks the transfer (paused, blacklist, transfer tax or hook).",
        ),
        (
            "Check the payer's balance and the allowance granted to the calling contract.",
            "Check whether the token restricts transfers (pause, blacklist, fees).",
        ),
    ),
    Category.PERMISSION: _Playbook(
        "The sender is not allowed to call this function.",
        (
            "The function is restricted to an owner, admin or specific role.",
            "The call was sent from a different account than intended.",
        ),
        (
            "Check which account or role the function requires (owner(), hasRole()).",
            "Send the transaction from the authorized account, or request the role.",
        ),
    ),
    Category.INVALID_SIGNATURE: _Playbook(
        "A signature included in the call was rejected.",
        (
            "The signed message does not match the call parameters (wrong chain id, nonce, "
            "deadline or amount).",
            "The signature was produced by a different key than the contract expects.",
            "The signature was already used.",
        ),
        (
            "Regenerate the signature for the exact parameters, chain id and nonce.",
            "Confirm the signer address the contract expects.",
        ),
    ),
    Category.DEADLINE: _Playbook(
        "The transaction was included after its deadline.",
        (
            "The deadline parameter was too short for current network conditions.",
            "The transaction waited in the mempool because of a low fee.",
        ),
        (
            "Resubmit with a later deadline.",
            "Use a fee high enough for timely inclusion.",
        ),
    ),
    Category.PAUSED: _Playbook(
        "The contract (or the token) is paused.",
        ("Operators paused the contract, typically during an incident or upgrade.",),
        (
            "Check the project's official channels for the pause reason and expected end.",
            "Do not retry until the contract is unpaused (read paused() with eth_call).",
        ),
    ),
    Category.NOT_PAUSED: _Playbook(
        "The function only works while the contract is paused, and the contract was not paused.",
        (
            "The call is an emergency or maintenance action reserved for the paused state "
            "(for example unpause, a recovery or an emergency withdrawal).",
            "The contract was unpaused before this transaction was included.",
        ),
        (
            "Read paused() with eth_call to see the current state.",
            "Use the regular (non-emergency) function while the contract is active, or ask the "
            "operators whether a pause is planned.",
        ),
    ),
    Category.ALREADY_PROCESSED: _Playbook(
        "The action had already been completed, so this transaction was rejected.",
        (
            "The same action was executed first, by another account or by an earlier "
            "transaction of the sender; the revert does not say which.",
            "The transaction was a duplicate submission.",
        ),
        (
            "Check the status of the action (order, relay, claim) before retrying; "
            "resubmitting will fail the same way.",
            "Only the gas fee was spent; no funds moved in a reverted transaction.",
        ),
    ),
    Category.WRONG_VALUE: _Playbook(
        "The amount of native currency sent with the call was not what the contract expected.",
        ("msg.value was missing, too low or did not match an amount parameter.",),
        ("Resend with the value the function expects (check the contract's documentation).",),
    ),
    Category.INVALID_INPUT: _Playbook(
        "The contract rejected one of the call's parameters.",
        ("A parameter is out of range, malformed or not supported by the contract.",),
        ("Compare the decoded parameters with what the function expects in its source code.",),
    ),
    Category.ARITHMETIC: _Playbook(
        "An arithmetic check failed (overflow, underflow or division by zero).",
        (
            "An amount was larger than the contract can handle, or a subtraction went below "
            "zero (often a balance or allowance smaller than the amount).",
            "A divisor was zero (for example an empty pool or zero total supply).",
        ),
        (
            "Check amounts and balances involved in the call.",
            "Read the function's source around the arithmetic to find which value failed.",
        ),
    ),
    Category.ASSERTION: _Playbook(
        "An internal consistency check (assert or a compiler check) failed.",
        ("This usually signals a bug or an unexpected state in the contract.",),
        (
            "Report it to the contract maintainers with the transaction hash.",
            "Do not retry with the same parameters.",
        ),
    ),
    Category.UNRECOGNIZED_REASON: _Playbook(
        "The contract reverted with a message that does not match a known failure pattern.",
        ("The reason is specific to this contract's logic.",),
        (
            "Find the message in the contract's source code to see which check failed.",
            "Compare the decoded call parameters with that check.",
        ),
    ),
    Category.UNKNOWN_CUSTOM_ERROR: _Playbook(
        "The contract reverted with a custom error that could not be decoded.",
        ("The error selector is not in any available ABI.",),
        (
            "Verify the contract on the explorer, or add its repository to the network "
            "config so the error can be decoded.",
            "Search the selector in a public signature database (4byte.directory).",
        ),
    ),
    Category.NO_REASON: _Playbook(
        "The transaction reverted without a reason.",
        (
            "A require() without a message or a bare revert() in the contract.",
            "A low-level call to another contract failed and the error was not forwarded.",
            "The called address has no code, or the function does not exist and the contract "
            "has no fallback.",
        ),
        (
            "Look at the failed internal calls to see where the revert started.",
            "Simulate the call (eth_call or a tracer) with the same parameters to locate it.",
        ),
    ),
    Category.UNKNOWN: _Playbook(
        "The transaction failed, but the reason could not be determined.",
        ("The revert data is not available from the configured explorer or RPC node.",),
        (
            "Use an archive or tracing RPC node to recover the revert data.",
            "Check the transaction on another explorer for a decoded reason.",
        ),
    ),
}

# Exact reasons from widely deployed libraries, whose meaning is documented: these get high
# confidence. Anything else matched by keywords keeps the raw reason and medium confidence,
# because a keyword can carry the opposite meaning ("not paused") or a contract-specific one.
KNOWN_REASONS: dict[str, Category] = {
    # OpenZeppelin 4.x reason strings
    "pausable: paused": Category.PAUSED,
    "pausable: not paused": Category.NOT_PAUSED,
    "ownable: caller is not the owner": Category.PERMISSION,
    "erc20: transfer amount exceeds balance": Category.INSUFFICIENT_BALANCE,
    "erc20: burn amount exceeds balance": Category.INSUFFICIENT_BALANCE,
    "erc20: insufficient allowance": Category.INSUFFICIENT_ALLOWANCE,
    "erc20: transfer amount exceeds allowance": Category.INSUFFICIENT_ALLOWANCE,
    "safeerc20: low-level call failed": Category.TOKEN_TRANSFER_FAILED,
    "safeerc20: erc20 operation did not succeed": Category.TOKEN_TRANSFER_FAILED,
    "erc721: caller is not token owner or approved": Category.PERMISSION,
    # OpenZeppelin 5.x custom errors
    "enforcedpause": Category.PAUSED,
    "expectedpause": Category.NOT_PAUSED,
    "ownableunauthorizedaccount": Category.PERMISSION,
    "accesscontrolunauthorizedaccount": Category.PERMISSION,
    "erc20insufficientbalance": Category.INSUFFICIENT_BALANCE,
    "erc20insufficientallowance": Category.INSUFFICIENT_ALLOWANCE,
    "safeerc20failedoperation": Category.TOKEN_TRANSFER_FAILED,
    "ecdsainvalidsignature": Category.INVALID_SIGNATURE,
    # Uniswap v2/v3 periphery
    "uniswapv2router: insufficient_output_amount": Category.SLIPPAGE,
    "uniswapv2router: excessive_input_amount": Category.SLIPPAGE,
    "uniswapv2router: expired": Category.DEADLINE,
    "uniswapv2library: insufficient_liquidity": Category.INSUFFICIENT_LIQUIDITY,
    "transferhelper: transfer_from_failed": Category.TOKEN_TRANSFER_FAILED,
    "stf": Category.TOKEN_TRANSFER_FAILED,
    "too little received": Category.SLIPPAGE,
    "too much requested": Category.SLIPPAGE,
    "transaction too old": Category.DEADLINE,
    # Across
    "relayfilled": Category.ALREADY_PROCESSED,
}
_INFERRED = (
    "The category was inferred from words in the reason, not from a known error, so it is "
    "a reading of the text rather than a confirmed meaning."
)

# Categories where the token balance/allowance of the sender is worth reading on-chain.
_TOKEN_STATE_CATEGORIES = {
    Category.INSUFFICIENT_BALANCE,
    Category.INSUFFICIENT_ALLOWANCE,
    Category.TOKEN_TRANSFER_FAILED,
    Category.ARITHMETIC,
}


def classify_text(text: str) -> Category | None:
    """Category for a revert message or custom error name, if any pattern matches."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)  # RelayFilled -> Relay Filled
    for category, pattern in _PATTERNS:
        if pattern.search(text) or pattern.search(spaced):
            return category
    return None


def diagnose(
    facts: TransactionFacts,
    rpc: RpcClient | None = None,
    explorer: BlockscoutClient | None = None,
) -> Diagnosis | None:
    """Diagnosis for a failed transaction; None for successful ones."""
    failure = facts.failure
    if facts.status != "failed" or failure is None:
        return None
    revert = failure.revert
    evidence: list[str] = []
    category, confidence = Category.UNKNOWN, Confidence.LOW

    if revert is None or revert.kind is RevertKind.EMPTY:
        if failure.out_of_gas:
            category, confidence = Category.OUT_OF_GAS, Confidence.HIGH
            evidence.append(f"Gas used ({facts.gas_used:,}) reached the gas limit.")
        elif revert is not None:
            category, confidence = Category.NO_REASON, Confidence.MEDIUM
            evidence.append("The revert carried no data.")
    elif revert.kind is RevertKind.ERROR_STRING:
        message = revert.message or ""
        evidence.append(f'Revert reason string: "{message}".')
        known = KNOWN_REASONS.get(message.strip().lower())
        matched = known or classify_text(message)
        category = matched or Category.UNRECOGNIZED_REASON
        confidence = Confidence.HIGH if known else Confidence.MEDIUM
        if matched and not known:
            evidence.append(_INFERRED)
    elif revert.kind is RevertKind.PANIC:
        evidence.append(f"Solidity panic 0x{revert.panic_code or 0:02x}: {revert.message}.")
        category = Category.ARITHMETIC if revert.panic_code in (0x11, 0x12) else Category.ASSERTION
        if revert.panic_code in (0x32, 0x21, 0x31):
            category = Category.INVALID_INPUT
        confidence = Confidence.HIGH
    elif revert.kind is RevertKind.CUSTOM_ERROR:
        evidence.append(f"Custom error {revert.signature}.")
        known = KNOWN_REASONS.get((revert.name or "").lower())
        matched = known or classify_text(revert.name or "")
        category = matched or Category.UNRECOGNIZED_REASON
        confidence = Confidence.HIGH if known else Confidence.MEDIUM if matched else Confidence.LOW
        if matched and not known:
            evidence.append(_INFERRED)
    else:
        evidence.append(f"Custom error with unknown selector {revert.selector}.")
        category, confidence = Category.UNKNOWN_CUSTOM_ERROR, Confidence.LOW

    if failure.out_of_gas and category is not Category.OUT_OF_GAS:
        evidence.append("Gas used also reached the gas limit.")
    for frame in failure.failed_internal_calls[:3]:
        evidence.append(
            f"Failing internal {frame.type} from {address(frame.sender)} to {address(frame.to)}"
            + (f" ({frame.error})" if frame.error else "")
            + "."
        )
    if failure.revert_source:
        evidence.append(f"Revert data: {failure.revert_source}.")
    if facts.fee is not None:
        evidence.append(
            f"The sender still paid {facts.fee.formatted} in fees; reverted transactions "
            "consume gas but move no funds."
        )

    playbook = _PLAYBOOKS[category]
    causes = list(playbook.causes)
    if any(gap.topic == "abi" for gap in facts.gaps) and category is not Category.UNKNOWN:
        causes.append(
            "The executed contract has no available ABI, so which account or parameter "
            "triggered the check cannot be confirmed from the data."
        )
    checks: list[StateCheck] = []
    gaps: list[Gap] = []
    if category in _TOKEN_STATE_CATEGORIES and rpc is not None:
        checks, gaps = _token_state_checks(facts, rpc, explorer)

    return Diagnosis(
        category=category,
        headline=playbook.headline,
        confidence=confidence,
        evidence=evidence,
        likely_causes=causes,
        next_steps=list(playbook.steps),
        state_checks=checks,
        gaps=gaps,
        sources=failure.sources,
    )


@dataclass(frozen=True)
class _TokenMove:
    """Who the failing call tried to take tokens from, and who was spending them."""

    token: str
    amount: int | None
    holder: str  # the account whose balance is debited
    holder_role: str
    spender: str | None  # the account using an allowance; None when no allowance is involved
    spender_role: str | None


def _token_state_checks(
    facts: TransactionFacts, rpc: RpcClient, explorer: BlockscoutClient | None
) -> tuple[list[StateCheck], list[Gap]]:
    """Current balance of the holder and allowance holder -> spender for the token moved.

    A read that fails is not dropped silently: it becomes a gap that says what was not
    checked, so "not needed" and "could not be read" stay distinguishable.
    """
    move = _token_move(facts)
    if move is None:
        return [], []
    token = move.token
    info = _token_info(token, explorer)
    symbol = info.symbol if info else None
    decimals = info.decimals if info else None
    checks: list[StateCheck] = []
    gaps: list[Gap] = []
    asset = symbol or token
    note = (
        "Current state (latest block), not the state when the transaction ran; it shows "
        "whether retrying now would pass this check."
    )
    reads = [
        (
            "balance",
            f"Balance of the {move.holder_role} {address(move.holder)} in {asset}",
            BALANCE_OF,
            ["address"],
            [move.holder],
        )
    ]
    if move.spender is not None:
        reads.append(
            (
                "allowance",
                f"Allowance from the {move.holder_role} {address(move.holder)} to the "
                f"{move.spender_role} {address(move.spender)}",
                ALLOWANCE,
                ["address", "address"],
                [move.holder, move.spender],
            )
        )
    needed = (
        format_amount(move.amount, decimals, symbol).formatted if move.amount is not None else None
    )
    for kind, description, selector, types, args in reads:
        data = selector + encode(types, args).hex()
        try:
            raw = int(rpc.call(token, data), 16)
        except (UpstreamError, ValueError) as exc:
            log.info("state check failed: %s", exc)
            gaps.append(
                Gap(
                    topic="state check",
                    detail=f"{description} could not be read with eth_call ({exc}), so it is "
                    "not known whether retrying now would pass this check.",
                )
            )
            continue
        value = format_amount(raw, decimals, symbol).formatted
        enough = raw >= move.amount if move.amount is not None else None
        result = value
        if needed is not None:
            result += f" ({'enough' if enough else 'NOT enough'} for the {needed} in the call)"
        checks.append(
            StateCheck(
                description=description,
                call=f"eth_call {token} {selector}",
                block="latest",
                result=result,
                note=note,
                endpoint=rpc.url,
                kind=kind,
                account=move.holder,
                account_role=move.holder_role,
                spender=move.spender if kind == "allowance" else None,
                spender_role=move.spender_role if kind == "allowance" else None,
                asset=asset,
                value=value,
                needed=needed,
                enough=enough,
            )
        )
    return checks, gaps


def _token_move(facts: TransactionFacts) -> _TokenMove | None:
    """Best-effort reading of the token movement the failing call attempted.

    ERC-20 roles (EIP-20): ``transfer(to, amount)`` debits the caller and needs no
    allowance; ``transferFrom(from, to, amount)`` debits ``from`` and spends the allowance
    ``from`` granted to the caller (the operator). A call to another contract (a router)
    usually pulls the sender's tokens with ``transferFrom``, so the holder is the sender and
    the spender is the called contract. Arguments are read by position because names vary
    (WETH9 uses src/dst/wad).
    """
    call = facts.call
    if call is None or not call.function:
        return None
    args: dict[str, Any] = call.arguments
    values = list(args.values())
    sender = facts.sender.address
    if call.function == "transfer" and len(values) >= 2:
        return _TokenMove(call.contract, _int(values[1]), sender, "sender", None, None)
    if call.function == "transferFrom" and len(values) >= 3 and isinstance(values[0], str):
        holder = values[0].lower()
        if holder == sender:
            # Moving one's own tokens with transferFrom still needs an allowance to oneself.
            return _TokenMove(call.contract, _int(values[2]), holder, "holder", sender, "caller")
        return _TokenMove(
            call.contract, _int(values[2]), holder, "token holder (from)", sender, "caller"
        )
    if call.function == "approve":
        return None  # approve moves nothing; balances and allowances are not checked
    if facts.target is None:
        return None
    amount = next(
        (
            int(args[name])
            for name in ("amountIn", "amount", "value", "wad", "amountInMax", "inputAmount")
            if isinstance(args.get(name), int)
        ),
        None,
    )
    token = None
    path = args.get("path")
    if isinstance(path, list) and path and isinstance(path[0], str):
        token = path[0]
    else:
        token = next(
            (
                args[name]
                for name in ("token", "tokenIn", "inputToken", "asset")
                if isinstance(args.get(name), str) and len(args[name]) == 42
            ),
            None,
        )
    if token is None:
        return None
    return _TokenMove(
        token.lower(), amount, sender, "sender", facts.target.address, "called contract"
    )


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _token_info(token: str, explorer: BlockscoutClient | None) -> TokenInfo | None:
    if explorer is None:
        return None
    try:
        return explorer.token(token)
    except UpstreamError:
        return None

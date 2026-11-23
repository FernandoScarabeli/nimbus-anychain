"""Ground explanations in the source code of the configured repositories.

For the function that was called (and, for failures, the line that reverted) the matching
Solidity source is located in the pinned repository checkouts and quoted with a permalink to
the exact commit. A small set of pattern checks adds security notes. They are heuristics that
point at code worth reading, not an audit, and every note links to the line that triggered it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.abi.signatures import selector, signature
from anychain.abi.solidity import Definition, SourceIndex
from anychain.facts import Gap, TransactionFacts
from anychain.repository import RepoCheckout, RepositoryCatalog

log = logging.getLogger(__name__)

MAX_SNIPPET_LINES = 80
REVERT_CONTEXT_LINES = 2
MAX_REVERT_SITES = 3
UNLIMITED_APPROVAL = 2**255
_LOW_PRIORITY_PATH = re.compile(r"(^|/)(test|tests|mock|mocks|example|examples)(/|$)", re.I)


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class SnippetKind(StrEnum):
    FUNCTION = "function"
    ERROR_DEFINITION = "error_definition"
    REVERT_SITE = "revert_site"


class CodeSnippet(_Model):
    kind: SnippetKind
    name: str
    contract: str | None
    repository: str
    commit: str
    path: str
    start_line: int
    end_line: int
    url: str
    code: str
    matched_by: str
    # True when the code was found by a textual or selector-only match and nothing ties it to
    # the contract that executed: a lead to read, not evidence of what ran.
    candidate: bool = False
    truncated: bool = False


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"


class SecurityNote(_Model):
    severity: Severity
    title: str
    detail: str
    url: str | None = None


class Grounding(_Model):
    snippets: list[CodeSnippet] = Field(default_factory=list)
    security_notes: list[SecurityNote] = Field(default_factory=list)
    gaps: list[Gap] = Field(default_factory=list)


@dataclass(frozen=True)
class _Pattern:
    regex: re.Pattern[str]
    severity: Severity
    title: str
    detail: str


_CODE_PATTERNS = (
    _Pattern(
        re.compile(r"\btx\.origin\b"),
        Severity.WARNING,
        "Uses tx.origin",
        "Authorization based on tx.origin can be abused by a malicious contract the user "
        "interacts with (phishing-style attacks).",
    ),
    _Pattern(
        re.compile(r"\.delegatecall\s*\("),
        Severity.WARNING,
        "Performs delegatecall",
        "delegatecall runs other code with this contract's storage and balance; the target "
        "must be fully trusted.",
    ),
    _Pattern(
        re.compile(r"\bselfdestruct\s*\("),
        Severity.WARNING,
        "Can self-destruct",
        "The contract can remove its code and send away its balance.",
    ),
    _Pattern(
        re.compile(r"\.call\s*\{\s*value\s*:"),
        Severity.INFO,
        "Sends native currency with a low-level call",
        "Low-level calls hand control to the recipient; check the return value and the order "
        "of state updates (reentrancy).",
    ),
    _Pattern(
        re.compile(r"\becrecover\s*\("),
        Severity.INFO,
        "Verifies signatures with ecrecover",
        "ecrecover returns address(0) for invalid signatures and accepts malleable signatures "
        "unless the code checks for both.",
    ),
    _Pattern(
        re.compile(r"\bassembly\s*\{"),
        Severity.INFO,
        "Contains inline assembly",
        "Assembly bypasses Solidity's safety checks; it deserves a careful read.",
    ),
    _Pattern(
        re.compile(r"\bunchecked\s*\{"),
        Severity.INFO,
        "Uses unchecked arithmetic",
        "Overflow checks are disabled in this block; correctness depends on surrounding checks.",
    ),
)
_EXTERNAL_CALL = re.compile(
    r"\.(call|transfer|send|safeTransfer|safeTransferFrom|transferFrom)\s*[({]"
)
_REENTRANCY_GUARD = re.compile(r"\bnonReentrant\b|\block\b", re.I)


class Grounder:
    def __init__(self, repositories: RepositoryCatalog) -> None:
        self._repos = repositories

    def ground(self, facts: TransactionFacts, contract_names: list[str]) -> Grounding:
        snippets: list[CodeSnippet] = []
        notes: list[SecurityNote] = list(_facts_notes(facts))
        gaps: list[Gap] = []
        call = facts.call
        if not self._repos.checkouts:
            return Grounding(security_notes=notes)

        function = None
        if call is not None and call.function and call.selector:
            function = self._find_function(call.function, call.selector, contract_names)
            if function is not None and function[0].candidate and contract_names:
                # The executed contract has a known name and none of the configured code
                # carries it: a same-selector function elsewhere (UniswapV2ERC20.transfer for
                # USDC) would only mislead, so it is not quoted at all.
                log.info("dropping selector-only match %s", function[0].contract)
                function = None
            if function is None:
                gaps.append(
                    Gap(
                        topic="source code",
                        detail=f"No source for {call.function} in the configured repositories; "
                        "add the contract's repository to the network config to quote it.",
                    )
                )
            else:
                snippets.append(function[0])
                notes.extend(_code_notes(function[0], function[1]))

        failure = facts.failure
        if failure is not None and failure.revert is not None:
            snippets.extend(self._revert_snippets(failure.revert, function))
        for repo, error in self._repos.errors.items():
            gaps.append(Gap(topic="source code", detail=f"Repository {repo} unavailable: {error}"))
        return Grounding(snippets=snippets, security_notes=_dedupe(notes), gaps=gaps)

    # -- function lookup --------------------------------------------------------------------

    def _find_function(
        self, name: str, call_selector: str, contract_names: list[str]
    ) -> tuple[CodeSnippet, RepoCheckout, SourceIndex] | None:
        candidates: list[tuple[tuple[int, int, int], RepoCheckout, SourceIndex, Definition]] = []
        # A function defined in a parent (SpokePool) runs for the named child
        # (Ethereum_SpokePool), so inherited definitions count as a name match.
        lineage = set(contract_names)
        for _, index in self._repos.available():
            for contract in contract_names:
                lineage |= index.ancestors(contract)
        for checkout, index in self._repos.available():
            for definition in index.find("function", name):
                entry = index.abi_entry(definition)
                if entry is None or selector(signature(entry)) != call_selector:
                    continue
                rank = (
                    0
                    if definition.contract in contract_names
                    else 1
                    if definition.contract in lineage
                    else 2,
                    0 if definition.has_body else 1,
                    1 if _LOW_PRIORITY_PATH.search(definition.file) else 0,
                )
                candidates.append((rank, checkout, index, definition))
        if not candidates:
            return None
        rank, checkout, index, definition = min(candidates, key=lambda item: item[0])
        matched = (
            "contract name and selector",
            "inherited by the called contract, and selector",
            "selector only",
        )[rank[0]]
        snippet = _snippet(checkout, index, definition, SnippetKind.FUNCTION, matched)
        return snippet, checkout, index

    # -- revert lookup ----------------------------------------------------------------------

    def _revert_snippets(
        self,
        revert: DecodedRevert,
        function: tuple[CodeSnippet, RepoCheckout, SourceIndex] | None,
    ) -> list[CodeSnippet]:
        if revert.kind is RevertKind.ERROR_STRING and revert.message:
            pattern = re.compile(r"[\"']" + re.escape(revert.message) + r"[\"']")
            label, matched = revert.message, "revert message"
        elif revert.kind is RevertKind.CUSTOM_ERROR and revert.name:
            pattern = re.compile(r"\brevert\s+" + re.escape(revert.name) + r"\s*\(")
            label, matched = revert.name, "custom error name"
        else:
            return []

        snippets: list[CodeSnippet] = []
        confirmed = function is not None and not function[0].candidate
        if revert.kind is RevertKind.CUSTOM_ERROR and revert.name:
            snippets.extend(self._error_definition(revert.name, function if confirmed else None))
        sites, inside = self._revert_sites(pattern, function)
        if not inside:
            matched += " (searched across all configured repositories)"
        for checkout, index, path, line in sites:
            start = max(1, line - REVERT_CONTEXT_LINES)
            end = line + REVERT_CONTEXT_LINES
            snippets.append(
                CodeSnippet(
                    kind=SnippetKind.REVERT_SITE,
                    name=label,
                    contract=_contract_at(index, path, line),
                    repository=checkout.config.slug,
                    commit=checkout.commit,
                    path=path,
                    start_line=start,
                    end_line=end,
                    url=checkout.permalink(path, line),
                    code=index.lines(path, start, end),
                    matched_by=matched,
                    # Only a match inside the called function's confirmed source is tied to the
                    # executed code; anywhere else the same message may belong to other code.
                    candidate=not (inside and confirmed),
                )
            )
        return snippets

    def _revert_sites(
        self,
        pattern: re.Pattern[str],
        function: tuple[CodeSnippet, RepoCheckout, SourceIndex] | None,
    ) -> tuple[list[tuple[RepoCheckout, SourceIndex, str, int]], bool]:
        """Revert sites, and whether they are inside the called function."""
        # Best evidence: the check inside the very function that was called.
        if function is not None:
            snippet, checkout, index = function
            inside = [
                (checkout, index, path, line)
                for path, line in index.search(pattern, [snippet.path])
                if snippet.start_line <= line <= snippet.end_line
            ]
            if inside:
                return inside[:MAX_REVERT_SITES], True
        sites = []
        for checkout, index in self._repos.available():
            for path, line in index.search(pattern):
                if not _LOW_PRIORITY_PATH.search(path):
                    sites.append((checkout, index, path, line))
        return sites[:MAX_REVERT_SITES], False

    def _error_definition(
        self, name: str, function: tuple[CodeSnippet, RepoCheckout, SourceIndex] | None
    ) -> list[CodeSnippet]:
        """Definition of a custom error; confirmed only in the called contract's repository."""
        for checkout, index in self._repos.available():
            definitions = index.find("error", name)
            if definitions:
                same_repo = function is not None and function[1] is checkout
                snippet = _snippet(
                    checkout, index, definitions[0], SnippetKind.ERROR_DEFINITION, "error name"
                )
                return [snippet.model_copy(update={"candidate": not same_repo})]
        return []


def _snippet(
    checkout: RepoCheckout,
    index: SourceIndex,
    definition: Definition,
    kind: SnippetKind,
    matched_by: str,
) -> CodeSnippet:
    end = definition.end_line
    truncated = end - definition.start_line + 1 > MAX_SNIPPET_LINES
    shown_end = definition.start_line + MAX_SNIPPET_LINES - 1 if truncated else end
    return CodeSnippet(
        kind=kind,
        name=definition.name,
        contract=definition.contract,
        repository=checkout.config.slug,
        commit=checkout.commit,
        path=definition.file,
        start_line=definition.start_line,
        end_line=end,
        url=checkout.permalink(definition.file, definition.start_line, end),
        code=index.lines(definition.file, definition.start_line, shown_end),
        matched_by=matched_by,
        candidate=matched_by == "selector only",
        truncated=truncated,
    )


def _contract_at(index: SourceIndex, path: str, line: int) -> str | None:
    enclosing = [
        d for d in index.definitions if d.file == path and d.start_line <= line <= d.end_line
    ]
    return enclosing[-1].contract if enclosing else None


def _code_notes(snippet: CodeSnippet, checkout: RepoCheckout) -> list[SecurityNote]:
    notes = []
    lines = snippet.code.splitlines()
    for pattern in _CODE_PATTERNS:
        hit = next((n for n, line in enumerate(lines) if pattern.regex.search(line)), None)
        if hit is not None:
            line_number = snippet.start_line + hit
            notes.append(
                SecurityNote(
                    severity=pattern.severity,
                    title=f"{pattern.title} in {snippet.name}",
                    detail=pattern.detail,
                    url=checkout.permalink(snippet.path, line_number),
                )
            )
    is_mutating = not re.search(r"\b(view|pure)\b", " ".join(lines[:5]))
    calls_out = any(_EXTERNAL_CALL.search(line) for line in lines)
    if is_mutating and calls_out and not _REENTRANCY_GUARD.search(" ".join(lines[:5])):
        notes.append(
            SecurityNote(
                severity=Severity.INFO,
                title=f"{snippet.name} makes external calls without a visible reentrancy guard",
                detail="No nonReentrant/lock modifier in the function header. That is often "
                "fine (checks-effects-interactions), but it is the first thing to verify.",
                url=snippet.url,
            )
        )
    return notes


def _facts_notes(facts: TransactionFacts) -> list[SecurityNote]:
    notes = []
    target = facts.target
    if target is not None and target.implementation:
        notes.append(
            SecurityNote(
                severity=Severity.INFO,
                title="Upgradeable proxy",
                detail=f"{target.label or 'The called contract'} is a proxy: whoever controls "
                "its admin can replace the logic. The code quoted here is the implementation "
                "at the time of the analysis.",
            )
        )
    if any(gap.topic == "abi" for gap in facts.gaps):
        notes.append(
            SecurityNote(
                severity=Severity.WARNING,
                title="Executed code is not verified",
                detail="The logic contract has no verified source or ABI, so its behavior "
                "cannot be reviewed from code.",
            )
        )
    call = facts.call
    if call is not None and call.function == "approve":
        amount = call.arguments.get("value") or call.arguments.get("amount")
        if isinstance(amount, int) and amount >= UNLIMITED_APPROVAL:
            notes.append(
                SecurityNote(
                    severity=Severity.WARNING,
                    title="Unlimited token approval",
                    detail="The spender can move any amount of this token at any time until "
                    "the approval is revoked.",
                )
            )
    if facts.sender.flagged_as_scam or (target is not None and target.flagged_as_scam):
        notes.append(
            SecurityNote(
                severity=Severity.WARNING,
                title="Address flagged by the explorer",
                detail="An address in this transaction carries a scam/phishing label from a "
                "third-party label provider. Labels can be wrong; treat it as a reason to "
                "double-check, not as proof.",
            )
        )
    return notes


def _dedupe(notes: list[SecurityNote]) -> list[SecurityNote]:
    return list({(note.title, note.url): note for note in notes}.values())

"""Ground explanations in the source code of the configured repositories.

For the function that was called (and, for failures, the line that reverted) the matching
Solidity source is located in the pinned repository checkouts and quoted with a permalink to
the exact commit. A small set of pattern checks adds security notes. They are heuristics that
point at code worth reading, not an audit, and every note links to the line that triggered it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.abi.signatures import selector, signature
from anychain.abi.solidity import Definition, SourceIndex, compiler_admits
from anychain.facts import Gap, TransactionFacts
from anychain.repository import RepositoryCatalog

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
    line: int | None = None  # for a revert site, the line that raises the error
    # "repository": a pinned commit of a configured repository; "verified_source": the source
    # the explorer verified for the executed contract (``repository`` is then its address).
    origin: str = "repository"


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


@dataclass(frozen=True)
class DeployedCode:
    """What the explorer knows about the code that actually executed (the implementation
    behind a proxy): its address, compiler version and, when verified, its source files."""

    address: str
    url: str
    compiler_version: str | None = None
    sources: dict[str, str] = field(default_factory=dict)


@dataclass(eq=False)
class _Code:
    """A body of Solidity source: a pinned repository checkout or a verified source."""

    slug: str
    commit: str
    index: SourceIndex
    link: Callable[[str, int | None, int | None], str]
    verified: bool = False

    def permalink(self, path: str, start: int | None = None, end: int | None = None) -> str:
        return self.link(path, start, end)


_Function = tuple[CodeSnippet, _Code]
_NAME_MATCH = ("contract name and selector", "inherited by the called contract, and selector")


class Grounder:
    def __init__(self, repositories: RepositoryCatalog) -> None:
        self._repos = repositories

    def ground(
        self,
        facts: TransactionFacts,
        contract_names: list[str],
        deployed: DeployedCode | None = None,
    ) -> Grounding:
        notes: list[SecurityNote] = list(_facts_notes(facts))
        gaps: list[Gap] = []
        bases = [
            _Code(
                slug=checkout.config.slug,
                commit=checkout.commit,
                index=index,
                link=checkout.permalink,
            )
            for checkout, index in self._repos.available()
        ]
        verified = _verified_code(deployed)
        if not bases and verified is None:
            return Grounding(security_notes=notes)

        snippets: list[CodeSnippet] = []
        function: _Function | None = None
        call = facts.call
        if call is not None and call.function and call.selector:
            function, shown = self._locate_function(
                call.function, call.selector, contract_names, bases, verified, deployed
            )
            if not shown:
                gaps.append(
                    Gap(
                        topic="source code",
                        detail=f"No source for {call.function} in the configured repositories; "
                        "add the contract's repository to the network config to quote it.",
                    )
                )
            for snippet, base in shown:
                snippets.append(snippet)
                notes.extend(_code_notes(snippet, base))

        failure = facts.failure
        if failure is not None and failure.revert is not None:
            searched = [verified, *bases] if verified is not None else bases
            snippets.extend(self._revert_snippets(failure.revert, function, searched))
        for repo, error in self._repos.errors.items():
            gaps.append(Gap(topic="source code", detail=f"Repository {repo} unavailable: {error}"))
        return Grounding(snippets=snippets, security_notes=_dedupe(notes), gaps=gaps)

    # -- function lookup --------------------------------------------------------------------

    def _locate_function(
        self,
        name: str,
        call_selector: str,
        contract_names: list[str],
        bases: list[_Code],
        verified: _Code | None,
        deployed: DeployedCode | None,
    ) -> tuple[_Function | None, list[_Function]]:
        """The function that ran, as (confirmed match or None, snippets to show).

        Repository code counts as the code that ran only when the explorer's verified source of
        the executed contract has the same function, token for token (comments and formatting
        aside). A name match alone proves nothing: forks deploy the same contract names and
        selectors from other commits and compilers (SushiSwap's UniswapV2Router02).
        """
        in_repo = _find_function(name, call_selector, contract_names, bases)
        if in_repo is not None and in_repo[0].matched_by == "selector only" and contract_names:
            # The executed contract has a known name and none of the configured code carries
            # it: a same-selector function elsewhere (UniswapV2ERC20.transfer for USDC) would
            # only mislead, so it is not quoted at all.
            log.info("dropping selector-only match %s", in_repo[0].contract)
            in_repo = None
        in_verified = (
            _find_function(name, call_selector, contract_names, [verified])
            if verified is not None
            else None
        )
        if (
            in_verified is not None
            and in_verified[0].matched_by == "selector only"
            and contract_names
        ):
            in_verified = None
        if in_verified is not None:
            ran = (
                in_verified[0].model_copy(
                    update={
                        "candidate": False,
                        "matched_by": "verified source of the executed contract",
                    }
                ),
                in_verified[1],
            )
        else:
            ran = None

        if in_repo is None:
            return ran, [ran] if ran else []
        snippet, base = in_repo
        if ran is not None:
            same = _normalized(snippet, base) == _normalized(*ran)
            mismatch = _compiler_mismatch(base, snippet, deployed)
            if same and not mismatch:
                note = f"{snippet.matched_by}; identical to the verified source deployed at "
                confirmed = snippet.model_copy(
                    update={"candidate": False, "matched_by": note + ran[1].slug}
                )
                return (confirmed, base), [(confirmed, base)]
            if same:
                # Same text, other build (a fork such as SushiSwap's router): the deployed
                # source is what ran; the commit is only a reference copy of the function.
                copy = snippet.model_copy(
                    update={
                        "candidate": True,
                        "matched_by": f"{snippet.matched_by}; same function text as the "
                        f"deployed source, but {mismatch}: a reference copy, not the build "
                        "that ran",
                    }
                )
                return ran, [ran, (copy, base)]
            differs = snippet.model_copy(
                update={
                    "candidate": True,
                    "matched_by": f"{snippet.matched_by}; differs from the verified source "
                    "deployed on chain, so this commit is not what ran",
                }
            )
            return ran, [ran, (differs, base)]
        reason = "not compared with the deployed code (the explorer has no verified source)"
        mismatch = _compiler_mismatch(base, snippet, deployed)
        if mismatch:
            reason = f"{mismatch}, so this commit is not what ran"
        candidate = snippet.model_copy(
            update={"candidate": True, "matched_by": f"{snippet.matched_by}; {reason}"}
        )
        return None, [(candidate, base)]

    # -- revert lookup ----------------------------------------------------------------------

    def _revert_snippets(
        self, revert: DecodedRevert, function: _Function | None, bases: list[_Code]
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
        if revert.kind is RevertKind.CUSTOM_ERROR and revert.name:
            snippets.extend(_error_definition(revert.name, function, bases))
        sites, how = _revert_sites(pattern, function, bases)
        if how == "unique":
            matched += " (the only place the executed contract's verified source raises it)"
        elif how == "search":
            matched += " (searched across all available source code)"
        for base, path, line in sites:
            start = max(1, line - REVERT_CONTEXT_LINES)
            end = line + REVERT_CONTEXT_LINES
            snippets.append(
                CodeSnippet(
                    kind=SnippetKind.REVERT_SITE,
                    name=label,
                    contract=_contract_at(base.index, path, line),
                    repository=base.slug,
                    commit=base.commit,
                    path=path,
                    start_line=start,
                    end_line=end,
                    url=base.permalink(path, line),
                    code=base.index.lines(path, start, end),
                    line=line,
                    matched_by=matched,
                    # Only a match inside the confirmed source of the called function is tied
                    # to the executed code; anywhere else the same message may be other code.
                    candidate=how == "search",
                    origin="verified_source" if base.verified else "repository",
                )
            )
        return snippets


def _compiler_mismatch(
    base: _Code, snippet: CodeSnippet, deployed: DeployedCode | None
) -> str | None:
    if deployed is None or not deployed.compiler_version:
        return None
    pragma = base.index.pragma(snippet.path)
    if pragma and compiler_admits(pragma, deployed.compiler_version) is False:
        return (
            f"the deployed contract was compiled with {deployed.compiler_version}, but this "
            f"file requires solidity {pragma}"
        )
    return None


def _normalized(snippet: CodeSnippet, base: _Code) -> str | None:
    for definition in base.index.definitions:
        if definition.file == snippet.path and definition.start_line == snippet.start_line:
            return base.index.normalized(definition)
    return None


def _verified_code(deployed: DeployedCode | None) -> _Code | None:
    if deployed is None or not deployed.sources:
        return None
    index = SourceIndex()
    for path, text in deployed.sources.items():
        if path.endswith(".sol") or len(deployed.sources) == 1:
            index.add_file(path, text)
    if not index.definitions:
        return None
    url = deployed.url

    def link(path: str, start: int | None = None, end: int | None = None) -> str:
        return url  # the explorer's code tab has no per-line anchors

    return _Code(
        slug=deployed.address,
        commit=deployed.compiler_version or "",
        index=index,
        link=link,
        verified=True,
    )


def _find_function(
    name: str, call_selector: str, contract_names: list[str], bases: list[_Code]
) -> _Function | None:
    candidates: list[tuple[tuple[int, int, int], _Code, Definition]] = []
    # A function defined in a parent (SpokePool) runs for the named child
    # (Ethereum_SpokePool), so inherited definitions count as a name match.
    lineage = set(contract_names)
    for base in bases:
        for contract in contract_names:
            lineage |= base.index.ancestors(contract)
    for base in bases:
        for definition in base.index.find("function", name):
            entry = base.index.abi_entry(definition)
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
            candidates.append((rank, base, definition))
    if not candidates:
        return None
    rank, base, definition = min(candidates, key=lambda item: item[0])
    matched = (*_NAME_MATCH, "selector only")[rank[0]]
    return _snippet(base, definition, SnippetKind.FUNCTION, matched), base


def _revert_sites(
    pattern: re.Pattern[str], function: _Function | None, bases: list[_Code]
) -> tuple[list[tuple[_Code, str, int]], str]:
    """Revert sites, and how they were found: "inside" the confirmed called function, the
    "unique" site in the executed contract's verified source (the check sits in an internal
    function the call reached), or a text "search" that proves nothing."""
    # Best evidence: the check inside the very function that ran.
    if function is not None:
        snippet, base = function
        inside = [
            (base, path, line)
            for path, line in base.index.search(pattern, [snippet.path])
            if snippet.start_line <= line <= snippet.end_line
        ]
        if inside:
            return inside[:MAX_REVERT_SITES], "inside"
    for base in bases:
        if base.verified:
            in_deployed = [(base, path, line) for path, line in base.index.search(pattern)]
            if len(in_deployed) == 1:
                return in_deployed, "unique"
    sites = []
    for base in bases:
        for path, line in base.index.search(pattern):
            if not _LOW_PRIORITY_PATH.search(path):
                sites.append((base, path, line))
    return sites[:MAX_REVERT_SITES], "search"


def _error_definition(
    name: str, function: _Function | None, bases: list[_Code]
) -> list[CodeSnippet]:
    """Definition of a custom error; confirmed only in the source of the function that ran."""
    ordered = sorted(bases, key=lambda base: function is None or base is not function[1])
    for base in ordered:
        definitions = base.index.find("error", name)
        if definitions:
            same = function is not None and function[1] is base
            snippet = _snippet(base, definitions[0], SnippetKind.ERROR_DEFINITION, "error name")
            return [snippet.model_copy(update={"candidate": not same})]
    return []


def _snippet(
    base: _Code,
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
        repository=base.slug,
        commit=base.commit,
        path=definition.file,
        start_line=definition.start_line,
        end_line=end,
        url=base.permalink(definition.file, definition.start_line, end),
        code=base.index.lines(definition.file, definition.start_line, shown_end),
        matched_by=matched_by,
        # A name match is only a lead until compared with the deployed code (ground()).
        candidate=True,
        truncated=truncated,
        origin="verified_source" if base.verified else "repository",
    )


def _contract_at(index: SourceIndex, path: str, line: int) -> str | None:
    enclosing = [
        d for d in index.definitions if d.file == path and d.start_line <= line <= d.end_line
    ]
    return enclosing[-1].contract if enclosing else None


def _code_notes(snippet: CodeSnippet, base: _Code) -> list[SecurityNote]:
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
                    url=base.permalink(snippet.path, line_number),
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

"""Lightweight Solidity source scanner.

Not a compiler: it extracts function, event, error and modifier definitions with their line
ranges and turns their parameter lists into ABI entries. That is enough to (a) decode calldata,
events and custom errors when no compiled ABI exists, and (b) quote the exact source lines that
implement a function. Structs, enums and user-defined value types are resolved across all
files given to ``SourceIndex``; any other named type is assumed to be a contract (an address).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_DEFINITION = re.compile(r"\b(function|event|error|modifier)\s+([A-Za-z_]\w*)\s*\(")
_CONTRACT = re.compile(
    r"\b(abstract\s+contract|contract|interface|library)\s+([A-Za-z_]\w*)([^{;]*)\{"
)
_PARENT = re.compile(r"([A-Za-z_][\w.]*)\s*(?:\([^)]*\))?\s*(?:,|$)")
_STRUCT = re.compile(r"\bstruct\s+([A-Za-z_]\w*)\s*\{([^}]*)\}")
_ENUM = re.compile(r"\benum\s+([A-Za-z_]\w*)\s*\{")
_VALUE_TYPE = re.compile(r"\btype\s+([A-Za-z_]\w*)\s+is\s+([A-Za-z_]\w*)\s*;")
_PRAGMA = re.compile(r"\bpragma\s+solidity\s+([^;]+);")
_QUALIFIERS = {"memory", "calldata", "storage", "indexed", "payable", "transient"}
_ELEMENTARY = re.compile(r"^(address|bool|string|bytes\d*|u?int\d*|u?fixed[\dx]*)$")
_ALIASES = {"uint": "uint256", "int": "int256", "byte": "bytes1", "ufixed": "ufixed128x18"}


@dataclass(frozen=True)
class Definition:
    kind: str  # function | event | error | modifier
    name: str
    contract: str | None
    file: str
    start_line: int
    end_line: int
    header: str  # signature text up to the body, whitespace-collapsed
    params_text: str
    anonymous: bool = False
    has_body: bool = False

    def is_view(self) -> bool:
        return bool(re.search(r"\b(view|pure)\b", self.header))


@dataclass(frozen=True)
class _FileScan:
    path: str
    clean: str


class SourceIndex:
    """Definitions and user-defined types found in a set of Solidity files."""

    def __init__(self) -> None:
        self.definitions: list[Definition] = []
        self.structs: dict[str, list[tuple[str, str]]] = {}
        self.enums: set[str] = set()
        self.value_types: dict[str, str] = {}
        self.parents: dict[str, list[str]] = {}  # contract -> the contracts it inherits from
        self._texts: dict[str, list[str]] = {}

    def add_file(self, path: str, text: str) -> None:
        scan = _FileScan(path=path, clean=_strip_comments_and_strings(text))
        self._texts[path] = text.splitlines()
        for match in _STRUCT.finditer(scan.clean):
            members = [member.strip() for member in match[2].split(";") if member.strip()]
            self.structs.setdefault(match[1], [_split_param(member) for member in members])
        self.enums.update(match[1] for match in _ENUM.finditer(scan.clean))
        for match in _VALUE_TYPE.finditer(scan.clean):
            self.value_types.setdefault(match[1], match[2])
        self.definitions.extend(_scan_definitions(scan))
        for match in _CONTRACT.finditer(scan.clean):
            heritage = match[3].strip()
            if heritage.startswith("is "):
                names = [m[1].split(".")[-1] for m in _PARENT.finditer(heritage[3:].strip())]
                self.parents.setdefault(match[2], [name for name in names if name])

    def ancestors(self, contract: str) -> set[str]:
        """Every contract ``contract`` inherits from, directly or not (within this index)."""
        seen: set[str] = set()
        pending = list(self.parents.get(contract, []))
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(self.parents.get(name, []))
        return seen

    def lines(self, path: str, start: int, end: int) -> str:
        return "\n".join(self._texts[path][start - 1 : end])

    def normalized(self, definition: Definition) -> str:
        """The definition's code without comments and with whitespace collapsed, so two
        copies of the same function compare equal across formatting and comment changes."""
        code = self.lines(definition.file, definition.start_line, definition.end_line)
        return " ".join(_strip_comments_and_strings(code, strings=False).split())

    def pragma(self, path: str) -> str | None:
        """The ``pragma solidity`` constraint of a file, e.g. '=0.6.6' or '^0.8.0'."""
        text = "\n".join(self._texts.get(path, []))
        match = _PRAGMA.search(_strip_comments_and_strings(text))
        return " ".join(match[1].split()) if match else None

    def files(self) -> list[str]:
        return list(self._texts)

    def search(
        self, pattern: re.Pattern[str], paths: list[str] | None = None
    ) -> list[tuple[str, int]]:
        """(path, line number) of every source line matching ``pattern``."""
        hits = []
        for path in paths if paths is not None else self._texts:
            for number, line in enumerate(self._texts.get(path, []), start=1):
                if pattern.search(line):
                    hits.append((path, number))
        return hits

    def find(self, kind: str, name: str, contract: str | None = None) -> list[Definition]:
        return [
            definition
            for definition in self.definitions
            if definition.kind == kind
            and definition.name == name
            and (contract is None or definition.contract == contract)
        ]

    def abi_entry(self, definition: Definition) -> dict[str, Any] | None:
        """ABI entry for a definition, or None when its parameters cannot be typed."""
        if definition.kind not in ("function", "event", "error"):
            return None
        try:
            inputs = [
                self._abi_param(kind, name, indexed=definition.kind == "event")
                for kind, name in _split_params(definition.params_text)
            ]
        except ValueError:
            return None
        entry: dict[str, Any] = {"type": definition.kind, "name": definition.name, "inputs": inputs}
        if definition.kind == "event":
            entry["anonymous"] = definition.anonymous
        return entry

    def abi(self, definitions: list[Definition] | None = None) -> list[dict[str, Any]]:
        entries = []
        for definition in self.definitions if definitions is None else definitions:
            entry = self.abi_entry(definition)
            if entry is not None:
                entries.append(entry)
        return entries

    def _abi_param(self, raw_type: str, name: str, indexed: bool = False) -> dict[str, Any]:
        indexed_flag = False
        if indexed and raw_type.endswith(" indexed"):
            raw_type, indexed_flag = raw_type.removesuffix(" indexed"), True
        base, suffix = _split_array_suffix(raw_type)
        param: dict[str, Any] = {"name": name}
        resolved = self._resolve(base, depth=0)
        if isinstance(resolved, list):
            param["type"] = "tuple" + suffix
            param["components"] = resolved
        else:
            param["type"] = resolved + suffix
        if indexed:
            param["indexed"] = indexed_flag
        return param

    def _resolve(self, type_name: str, depth: int) -> str | list[dict[str, Any]]:
        if depth > 8:
            raise ValueError(f"type nesting too deep: {type_name}")
        type_name = _ALIASES.get(type_name, type_name)
        if _ELEMENTARY.match(type_name):
            return type_name
        short = type_name.rsplit(".", 1)[-1]  # Library.Struct -> Struct
        if short in self.value_types:
            return str(self._resolve(self.value_types[short], depth + 1))
        if short in self.enums:
            return "uint8"
        if short in self.structs:
            components = []
            for member_type, member_name in self.structs[short]:
                base, suffix = _split_array_suffix(member_type)
                resolved = self._resolve(base, depth + 1)
                if isinstance(resolved, list):
                    components.append(
                        {"name": member_name, "type": "tuple" + suffix, "components": resolved}
                    )
                else:
                    components.append({"name": member_name, "type": resolved + suffix})
            return components
        if type_name.startswith(("mapping", "function")):
            raise ValueError(f"unsupported parameter type: {type_name}")
        return "address"  # contract and interface types are ABI-encoded as addresses


def _scan_definitions(scan: _FileScan) -> list[Definition]:
    contracts = []
    for match in _CONTRACT.finditer(scan.clean):
        end = _matching(scan.clean, match.end() - 1, "{", "}")
        contracts.append((match.start(), end, match[2]))

    definitions = []
    for match in _DEFINITION.finditer(scan.clean):
        open_paren = match.end() - 1
        close_paren = _matching(scan.clean, open_paren, "(", ")")
        if close_paren < 0:
            continue
        body_start = _next_of(scan.clean, close_paren, "{;")
        end = body_start
        if body_start >= 0 and scan.clean[body_start] == "{":
            end = _matching(scan.clean, body_start, "{", "}")
        if end < 0:
            end = close_paren
        header_end = body_start if body_start >= 0 else close_paren + 1
        header = " ".join(scan.clean[match.start() : header_end].split())
        contract = next(
            (name for start, stop, name in reversed(contracts) if start < match.start() < stop),
            None,
        )
        definitions.append(
            Definition(
                kind=match[1],
                name=match[2],
                contract=contract,
                file=scan.path,
                start_line=scan.clean.count("\n", 0, match.start()) + 1,
                end_line=scan.clean.count("\n", 0, end) + 1,
                header=header,
                params_text=scan.clean[open_paren + 1 : close_paren],
                anonymous=match[1] == "event"
                and "anonymous" in scan.clean[close_paren : max(body_start, close_paren + 1)],
                has_body=body_start >= 0 and scan.clean[body_start] == "{",
            )
        )
    return definitions


def _split_params(text: str) -> list[tuple[str, str]]:
    return [_split_param(part) for part in _split_top_level(text) if part.strip()]


def _split_param(text: str) -> tuple[str, str]:
    """'Order[] calldata orders' -> ('Order[]', 'orders'); 'address indexed from' keeps indexed."""
    tokens = text.replace("[ ", "[").replace(" ]", "]").split()
    if not tokens:
        raise ValueError("empty parameter")
    type_name = tokens[0]
    rest = tokens[1:]
    indexed = "indexed" in rest
    names = [token for token in rest if token not in _QUALIFIERS]
    name = names[-1] if names else ""
    return (f"{type_name} indexed" if indexed else type_name), name


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text:
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _split_array_suffix(type_name: str) -> tuple[str, str]:
    position = type_name.find("[")
    return (type_name, "") if position < 0 else (type_name[:position], type_name[position:])


def _matching(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    for position in range(start, len(text)):
        if text[position] == opening:
            depth += 1
        elif text[position] == closing:
            depth -= 1
            if depth == 0:
                return position
    return -1


def _next_of(text: str, start: int, chars: str) -> int:
    for position in range(start, len(text)):
        if text[position] in chars:
            return position
    return -1


def _strip_comments_and_strings(text: str, strings: bool = True) -> str:
    """Blank out comments and (unless ``strings`` is False) string contents, keeping offsets
    and newlines intact."""
    out = list(text)
    position, length = 0, len(text)
    while position < length:
        char = text[position]
        if text.startswith("//", position):
            end = text.find("\n", position)
            end = length if end < 0 else end
            _blank(out, position, end)
            position = end
        elif text.startswith("/*", position):
            end = text.find("*/", position + 2)
            end = length if end < 0 else end + 2
            _blank(out, position, end)
            position = end
        elif char in "\"'":
            end = position + 1
            while end < length and text[end] != char:
                end += 2 if text[end] == "\\" else 1
            if strings:
                _blank(out, position + 1, min(end, length))
            position = end + 1
        else:
            position += 1
    return "".join(out)


def compiler_admits(pragma: str, compiler_version: str) -> bool | None:
    """Whether a compiler version (``v0.6.12+commit.27d51765``) satisfies a pragma constraint
    (``=0.6.6``, ``^0.8.0``, ``>=0.7.0 <0.9.0``, ``0.8.4 || ^0.8.10``); None if unparseable."""
    version = _version(compiler_version)
    if version is None:
        return None
    results = []
    for alternative in pragma.split("||"):
        terms = re.findall(r"(\^|~|>=|<=|>|<|=)?\s*v?(\d+(?:\.\d+){0,2})", alternative)
        if not terms:
            return None
        results.append(
            all(_satisfies(version, op, _version(number) or (0,)) for op, number in terms)
        )
    return any(results)


def _version(text: str) -> tuple[int, ...] | None:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _satisfies(version: tuple[int, ...], op: str, bound: tuple[int, ...]) -> bool:
    bound = (bound + (0, 0, 0))[:3]
    if op in ("", "="):
        return version == bound
    if op == ">=":
        return version >= bound
    if op == "<=":
        return version <= bound
    if op == ">":
        return version > bound
    if op == "<":
        return version < bound
    if op == "^":  # same left-most non-zero component
        upper = (bound[0] + 1, 0, 0) if bound[0] else (0, bound[1] + 1, 0)
        return bound <= version < upper
    upper = (bound[0], bound[1] + 1, 0)  # ~
    return bound <= version < upper


def _blank(out: list[str], start: int, end: int) -> None:
    for position in range(start, end):
        if out[position] != "\n":
            out[position] = " "

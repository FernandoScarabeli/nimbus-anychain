"""Network configuration: one YAML file per EVM network.

Everything that differs between networks (explorer, RPC, contract repositories, ABI strategy)
lives in the YAML file, so pointing the assistant at another chain never requires code changes.
Values may reference environment variables as ``${VAR}`` or ``${VAR:-default}`` to keep
secrets such as RPC API keys out of the file.
"""

from __future__ import annotations

import os
import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator

_ENV_PATTERN = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>[^}]*))?\}")
_GITHUB_REPO = re.compile(
    r"^https://github\.com/(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?$"
)
_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class ConfigError(Exception):
    """Raised when a network config file is missing, malformed or invalid."""


class AbiSourceKind(StrEnum):
    EXPLORER = "explorer"
    REPOSITORY = "repository"


class _Strict(BaseModel):
    # Unknown keys are almost always typos; failing loudly beats silently ignoring them.
    model_config = ConfigDict(extra="forbid", frozen=True)


class NativeCurrency(_Strict):
    symbol: str = "ETH"
    decimals: Annotated[int, Field(ge=0, le=36)] = 18


class ExplorerConfig(_Strict):
    # Public by design: it is shown in the page, used for citation links and logged with every
    # request. Blockscout's API needs no key, so credentials in this URL are rejected.
    url: HttpUrl

    @field_validator("url")
    @classmethod
    def _no_credentials(cls, value: HttpUrl) -> HttpUrl:
        if value.username or value.password or value.query or value.fragment:
            raise ValueError(
                "must be the explorer's public URL, without user:password, query string or "
                "fragment (it is shown in the page and in citation links; Blockscout needs "
                "no API key)"
            )
        return value

    @property
    def base(self) -> str:
        return str(self.url).rstrip("/")


class RpcConfig(_Strict):
    url: HttpUrl


class HttpConfig(_Strict):
    timeout_seconds: Annotated[float, Field(gt=0, le=120)] = 15.0
    max_retries: Annotated[int, Field(ge=0, le=10)] = 3


class RepositoryConfig(_Strict):
    """A GitHub repository with the source code of contracts deployed on this network."""

    url: str
    ref: str = "HEAD"
    # Directories (relative to the repo root) to scan for Solidity sources and ABI artifacts.
    paths: list[str] = Field(default_factory=lambda: ["contracts", "src"])
    # Optional explicit mapping: contract address -> file in the repo (.sol or ABI .json).
    contracts: dict[str, str] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def _github_only(cls, value: str) -> str:
        if not _GITHUB_REPO.match(value):
            raise ValueError("must look like https://github.com/<owner>/<repo>")
        return value.rstrip("/").removesuffix(".git")

    @field_validator("contracts")
    @classmethod
    def _checksum_free_addresses(cls, value: dict[str, str]) -> dict[str, str]:
        for address in value:
            if not _ADDRESS.match(address):
                raise ValueError(f"invalid contract address: {address}")
        # Addresses are compared case-insensitively everywhere in the codebase.
        return {address.lower(): path for address, path in value.items()}

    @property
    def slug(self) -> str:
        match = _GITHUB_REPO.match(self.url)
        assert match is not None  # guaranteed by the validator
        return f"{match['owner']}/{match['name']}"


class NetworkConfig(_Strict):
    name: str
    chain_id: Annotated[int, Field(gt=0)]
    native_currency: NativeCurrency = NativeCurrency()
    explorer: ExplorerConfig
    rpc: RpcConfig
    abi_strategy: list[AbiSourceKind] = Field(
        default_factory=lambda: [AbiSourceKind.EXPLORER, AbiSourceKind.REPOSITORY]
    )
    repositories: list[RepositoryConfig] = Field(default_factory=list)
    http: HttpConfig = HttpConfig()

    @field_validator("abi_strategy")
    @classmethod
    def _unique_strategy(cls, value: list[AbiSourceKind]) -> list[AbiSourceKind]:
        if len(set(value)) != len(value):
            raise ValueError("abi_strategy entries must be unique")
        return value


def _expand_env(value: Any) -> Any:
    """Recursively replace ${VAR} / ${VAR:-default} in every string of the parsed YAML."""
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        name, default = match["name"], match["default"]
        resolved = os.environ.get(name) or default
        if resolved is None:
            raise ConfigError(f"environment variable {name} is not set and has no default")
        return resolved

    return _ENV_PATTERN.sub(replace, value)


def load_network_config(path: str | Path) -> NetworkConfig:
    """Load, expand and validate a network config file."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")

    try:
        return NetworkConfig.model_validate(_expand_env(raw))
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ConfigError(f"invalid config {path}: {problems}") from exc

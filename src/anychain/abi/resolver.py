"""ABI resolution strategy: explorer -> repository -> standard fragments -> raw data.

For each address the resolver builds one ``AbiIndex`` whose entries come from the sources in
the order configured in ``abi_strategy``. Proxies are followed to their implementation, whose
ABI takes priority over the proxy's own. What could not be found is reported as a gap, so the
explanation can say exactly what is missing instead of guessing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from anychain.abi.decoder import AbiIndex, AbiOrigin, AbiProvenance
from anychain.config import AbiSourceKind, NetworkConfig
from anychain.errors import UpstreamError
from anychain.models import AddressInfo, ContractInfo
from anychain.repository import RepoCheckout, RepositoryCatalog, RepositoryError
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient

log = logging.getLogger(__name__)


@dataclass
class ResolvedAbi:
    address: str
    index: AbiIndex
    sources: list[AbiProvenance] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    contract_name: str | None = None
    implementation: str | None = None
    verified: bool = False

    @property
    def logic_address(self) -> str:
        """Where the executed code lives: the implementation for proxies, else the address."""
        return self.implementation or self.address

    @property
    def has_contract_abi(self) -> bool:
        """True when the ABI of the executed code (not just a proxy shell) was found."""
        return any(source.contract_address == self.logic_address for source in self.sources)


class AbiResolver:
    def __init__(
        self,
        config: NetworkConfig,
        explorer: BlockscoutClient | None,
        rpc: RpcClient | None,
        repositories: RepositoryCatalog | None,
    ) -> None:
        self._strategy = config.abi_strategy
        self._explorer = explorer
        self._rpc = rpc
        self._repos = repositories
        self._cache: dict[str, ResolvedAbi] = {}
        self._contracts: dict[str, ContractInfo | None] = {}
        self._repo_wide: AbiIndex | None = None

    def resolve(self, address: str, info: AddressInfo | None = None) -> ResolvedAbi:
        address = address.lower()
        if address not in self._cache:
            self._cache[address] = self._resolve(address, info)
        return self._cache[address]

    def contract(self, address: str) -> ContractInfo | None:
        """Explorer contract metadata, cached; None if unavailable for any reason."""
        address = address.lower()
        if address not in self._contracts:
            self._contracts[address] = None
            if self._explorer is not None:
                try:
                    self._contracts[address] = self._explorer.contract(address)
                except UpstreamError as exc:
                    log.warning("explorer contract lookup failed: %s", exc)
        return self._contracts[address]

    def repository_fallback(self) -> AbiIndex:
        """Every definition in every configured repository, matched by selector only.

        Used last: a match proves the selector exists in that code, not that the deployed
        contract is that code. The provenance says so.
        """
        if self._repo_wide is None:
            self._repo_wide = AbiIndex()
            if self._repos is not None and AbiSourceKind.REPOSITORY in self._strategy:
                for checkout, source in self._repos.available():
                    for definition in source.definitions:
                        entry = source.abi_entry(definition)
                        if entry is None:
                            continue
                        provenance = AbiProvenance(
                            origin=AbiOrigin.REPOSITORY,
                            contract_name=definition.contract,
                            url=checkout.permalink(
                                definition.file, definition.start_line, definition.end_line
                            ),
                            detail=(
                                f"selector match in {checkout.config.slug}; "
                                "deployed code not confirmed to be this source"
                            ),
                        )
                        self._repo_wide.add([entry], provenance)
        return self._repo_wide

    def _resolve(self, address: str, info: AddressInfo | None) -> ResolvedAbi:
        contract = self.contract(address)
        result = ResolvedAbi(
            address=address,
            index=AbiIndex(),
            contract_name=(contract.name if contract else None) or (info.name if info else None),
            verified=bool(contract and contract.is_verified),
        )
        implementation = self._implementation(address, contract, info)
        result.implementation = implementation
        targets = [implementation, address] if implementation else [address]

        for kind in self._strategy:
            for target in targets:
                if kind is AbiSourceKind.EXPLORER:
                    self._from_explorer(target, address, result)
                else:
                    self._from_repository(target, result)
        result.index.merge(AbiIndex.standard())
        if not result.has_contract_abi:
            result.gaps.append(self._missing_abi_message(address, implementation))
        return result

    def _implementation(
        self, address: str, contract: ContractInfo | None, info: AddressInfo | None
    ) -> str | None:
        for source in (contract, info):
            if source is not None and source.implementations:
                return source.implementations[0].address
        is_proxy = any(source and source.proxy_type for source in (contract, info))
        if self._rpc is not None and (is_proxy or contract is None):
            try:
                return self._rpc.implementation_address(address)
            except UpstreamError as exc:
                log.warning("EIP-1967 slot read failed for %s: %s", address, exc)
        return None

    def _from_explorer(self, target: str, proxy: str, result: ResolvedAbi) -> None:
        contract = self.contract(target)
        if contract is None or not contract.abi or self._explorer is None:
            return
        detail = "verified source on the explorer"
        if target != proxy:
            detail += f"; implementation behind proxy {proxy}"
        provenance = AbiProvenance(
            origin=AbiOrigin.EXPLORER,
            contract_address=target,
            contract_name=contract.name,
            url=self._explorer.contract_code_url(target),
            detail=detail,
        )
        result.index.add(contract.abi, provenance)
        result.sources.append(provenance)
        if target != proxy and contract.name:
            result.contract_name = contract.name

    def _from_repository(self, target: str, result: ResolvedAbi) -> None:
        if self._repos is None:
            return
        mapped = self._repos.mapped_file(target)
        if mapped is not None:
            checkout, path = mapped
            self._add_repo_file(checkout, path, target, result, "address mapped in network config")
            return
        name = result.contract_name
        if not name:
            return
        for checkout, source in self._repos.available():
            definitions = [d for d in source.definitions if d.contract == name]
            if definitions:
                files = sorted({d.file for d in definitions})
                provenance = AbiProvenance(
                    origin=AbiOrigin.REPOSITORY,
                    contract_address=target,
                    contract_name=name,
                    url=checkout.permalink(files[0]),
                    detail=f"contract {name} found by name in {checkout.config.slug}",
                )
                result.index.add(source.abi(definitions), provenance)
                result.sources.append(provenance)
                return

    def _add_repo_file(
        self, checkout: RepoCheckout, path: str, target: str, result: ResolvedAbi, detail: str
    ) -> None:
        try:
            if path.endswith(".json"):
                artifact = json.loads(checkout.read(path))
                abi = artifact["abi"] if isinstance(artifact, dict) else artifact
            else:
                assert self._repos is not None
                source = self._repos.index(checkout)
                if source is None:
                    return
                abi = source.abi([d for d in source.definitions if d.file == path])
        except (RepositoryError, ValueError, KeyError) as exc:
            result.gaps.append(f"could not read ABI from {checkout.config.slug}/{path}: {exc}")
            return
        provenance = AbiProvenance(
            origin=AbiOrigin.REPOSITORY,
            contract_address=target,
            url=checkout.permalink(path),
            detail=f"{detail} ({checkout.config.slug}/{path})",
        )
        result.index.add(abi, provenance)
        result.sources.append(provenance)

    def _missing_abi_message(self, address: str, implementation: str | None) -> str:
        tried = ", ".join(kind.value for kind in self._strategy) or "no sources"
        if implementation:
            where = f"implementation {implementation} behind proxy {address}"
        else:
            where = address
        return (
            f"No ABI found for {where} (tried: {tried}). Calls and custom errors of this "
            "contract can only be shown as raw data. To decode them, verify the contract on the "
            "explorer or map its address to a source/ABI file in a configured repository."
        )

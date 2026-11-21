import subprocess
from pathlib import Path

import pytest
from cases import CASES

from anychain.abi.decoder import AbiOrigin, RevertKind, decode_call, decode_log, decode_revert
from anychain.abi.resolver import AbiResolver
from anychain.abi.signatures import selector
from anychain.config import AbiSourceKind, NetworkConfig, RepositoryConfig
from anychain.http import HttpClient
from anychain.repository import RepoCheckout, RepositoryCatalog
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient


def resolver_for(config: NetworkConfig, http: HttpClient) -> tuple[AbiResolver, BlockscoutClient]:
    explorer = BlockscoutClient(config.explorer.base, http)
    rpc = RpcClient(str(config.rpc.url), http)
    return AbiResolver(config, explorer, rpc, repositories=None), explorer


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_proxy_resolves_to_implementation_abi(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    resolver, explorer = resolver_for(ethereum, http)
    found = explorer.transaction(CASES[case])
    assert found.tx.to is not None
    resolved = resolver.resolve(found.tx.to, found.target)

    assert resolved.implementation == "0x456ac26e5ec083ee9889eba0d1a0a582502b8e84"
    assert resolved.contract_name == "Ethereum_SpokePool"
    assert resolved.sources[0].origin is AbiOrigin.EXPLORER
    assert "implementation behind proxy" in (resolved.sources[0].detail or "")

    call = decode_call(resolved.index, found.tx.input)
    assert call is not None and call.name == "fillRelay"
    assert call.params[0].value["outputToken"].endswith("a0b86991c6218b36c1d19d4a2e9eb0ce3606eb48")

    revert = decode_revert(resolved.index, "0x8f260c60")
    assert revert.kind is RevertKind.CUSTOM_ERROR and revert.name == "RelayFilled"


@pytest.mark.parametrize("case", ["t3_uniswap_swap"])
def test_swap_call_and_events_decode(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    resolver, explorer = resolver_for(ethereum, http)
    found = explorer.transaction(CASES[case])
    assert found.tx.to is not None
    call = decode_call(resolver.resolve(found.tx.to, found.target).index, found.tx.input)
    assert call is not None and call.name == "swapExactETHForTokens"

    names = []
    for log in explorer.logs(CASES[case]):
        event = decode_log(resolver.resolve(log.address).index, log)
        assert event is not None, log
        names.append(event.name)
    assert names == ["Deposit", "Transfer", "Transfer", "Sync", "Swap"]


@pytest.mark.parametrize("case", ["f3_unverified_contract"])
def test_unverified_contract_degrades_with_a_gap(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    resolver, explorer = resolver_for(ethereum, http)
    found = explorer.transaction(CASES[case])
    assert found.tx.to is not None
    resolved = resolver.resolve(found.tx.to, found.target)
    assert not resolved.has_contract_abi
    assert resolved.gaps and "No ABI found" in resolved.gaps[0]
    assert decode_call(resolved.index, found.tx.input) is None
    # Standard fragments still decode the explorer-reported revert string.
    assert decode_revert(resolved.index, "0x08c379a0").kind is RevertKind.UNKNOWN_SELECTOR


SOURCE = """
pragma solidity ^0.8.0;
contract Vault {
    error Locked(uint256 until);
    event Withdrawn(address indexed to, uint256 amount);
    function withdraw(uint256 amount) external {}
}
"""


@pytest.fixture
def local_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    (origin / "contracts").mkdir(parents=True)
    (origin / "contracts" / "Vault.sol").write_text(SOURCE)
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(["git", *args], cwd=origin, check=True)
    return origin


def test_repository_abi_from_mapped_address(local_repo: Path, tmp_path: Path) -> None:
    vault = "0x" + "11" * 20
    repo_config = RepositoryConfig(
        url="https://github.com/acme/vault", ref="HEAD", contracts={vault: "contracts/Vault.sol"}
    )
    checkout = RepoCheckout(repo_config, tmp_path / "cache", clone_url=str(local_repo))
    config = NetworkConfig.model_validate(
        {
            "name": "Local",
            "chain_id": 31337,
            "explorer": {"url": "https://explorer.invalid"},
            "rpc": {"url": "http://localhost:8545"},
            "abi_strategy": [AbiSourceKind.REPOSITORY],
        }
    )
    resolver = AbiResolver(config, None, None, RepositoryCatalog([checkout]))

    resolved = resolver.resolve(vault)
    assert resolved.sources[0].origin is AbiOrigin.REPOSITORY
    assert resolved.sources[0].url == (
        f"https://github.com/acme/vault/blob/{checkout.commit}/contracts/Vault.sol"
    )
    call = decode_call(resolved.index, "0x2e1a7d4d" + "00" * 31 + "05")  # withdraw(5)
    assert call is not None and call.params[0].value == 5
    revert = decode_revert(resolved.index, selector("Locked(uint256)") + "00" * 31 + "01")
    assert revert.kind is RevertKind.CUSTOM_ERROR and revert.params[0].value == 1

    # An unmapped address still gets selector matches from the repo, flagged as unconfirmed.
    other = resolver.resolve("0x" + "22" * 20)
    assert not other.has_contract_abi
    fallback = resolver.repository_fallback()
    match = decode_call(fallback, "0x2e1a7d4d" + "00" * 32)
    assert match is not None
    assert "not confirmed" in (match.provenance.detail or "")
    assert "#L6" in (match.provenance.url or "")

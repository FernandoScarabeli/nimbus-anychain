import subprocess
from pathlib import Path

import pytest

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.abi.signatures import selector
from anychain.config import RepositoryConfig
from anychain.facts import (
    CallFacts,
    FailureFacts,
    Gap,
    Party,
    TransactionFacts,
    TxKind,
    format_amount,
)
from anychain.grounding import DeployedCode, Grounder, Severity, SnippetKind
from anychain.repository import RepoCheckout, RepositoryCatalog

VAULT = """\
pragma solidity ^0.8.0;

interface IVault {
    function withdraw(uint256 amount) external;
}

contract Vault is IVault {
    error Locked(uint256 until);
    mapping(address => uint256) public balanceOf;
    uint256 public unlockAt;

    function withdraw(uint256 amount) external {
        if (block.timestamp < unlockAt) revert Locked(unlockAt);
        require(balanceOf[msg.sender] >= amount, "Vault: insufficient balance");
        require(tx.origin == msg.sender, "Vault: no contracts");
        balanceOf[msg.sender] -= amount;
        (bool ok, ) = msg.sender.call{value: amount}("");
        require(ok, "Vault: transfer failed");
    }
}
"""
SENDER = "0x" + "a1" * 20
VAULT_ADDRESS = "0x" + "b2" * 20
# What the explorer verified for the executed contract: the same code, reformatted and with
# other comments, which must still count as identical.
DEPLOYED = DeployedCode(
    address=VAULT_ADDRESS,
    url=f"https://explorer.test/address/{VAULT_ADDRESS}?tab=contract",
    compiler_version="v0.8.20+commit.a1b79de6",
    sources={
        "src/Vault.sol": "// SPDX-License-Identifier: MIT\n"
        + VAULT.replace(
            "    function withdraw(uint256 amount) external {",
            "    /// docs\n    function withdraw(uint256 amount)   external {",
        )
    },
)


@pytest.fixture
def catalog(tmp_path: Path) -> RepositoryCatalog:
    origin = tmp_path / "origin"
    (origin / "contracts").mkdir(parents=True)
    (origin / "contracts" / "Vault.sol").write_text(VAULT)
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(["git", *args], cwd=origin, check=True)
    config = RepositoryConfig(url="https://github.com/acme/vault", ref="HEAD")
    return RepositoryCatalog([RepoCheckout(config, tmp_path / "cache", clone_url=str(origin))])


def facts(revert: DecodedRevert | None, **extra: object) -> TransactionFacts:
    values: dict[str, object] = {
        "network": "Test",
        "chain_id": 1,
        "hash": "0x" + "00" * 32,
        "status": "failed" if revert else "success",
        "kind": TxKind.CONTRACT_CALL,
        "block_number": 1,
        "timestamp": None,
        "sender": Party(address=SENDER),
        "target": Party(address=VAULT_ADDRESS, label="Vault", is_contract=True),
        "value": format_amount(0, 18, "ETH"),
        "fee": None,
        "gas_used": 1,
        "gas_limit": 2,
        "gas_price_gwei": "1",
        "nonce": 0,
        "call": CallFacts(
            contract=VAULT_ADDRESS,
            function="withdraw",
            selector=selector("withdraw(uint256)"),
            arguments={"amount": 5},
        ),
        "failure": FailureFacts(revert=revert) if revert else None,
    }
    values.update(extra)
    return TransactionFacts.model_validate(values)


def test_quotes_the_implementation_not_the_interface(catalog: RepositoryCatalog) -> None:
    grounding = Grounder(catalog).ground(facts(None), ["Vault"], DEPLOYED)
    (function,) = grounding.snippets
    assert function.kind is SnippetKind.FUNCTION and not function.candidate
    assert function.contract == "Vault"
    assert function.matched_by.startswith("contract name and selector; identical to the verified")
    assert (function.start_line, function.end_line) == (12, 19)
    assert "revert Locked" in function.code
    assert function.url.endswith("contracts/Vault.sol#L12-L19")
    assert "/blob/" in function.url and len(function.commit) == 40


def test_finds_the_failing_require_inside_the_function(catalog: RepositoryCatalog) -> None:
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: insufficient balance"
    )
    grounding = Grounder(catalog).ground(facts(revert), ["Vault"])
    site = next(s for s in grounding.snippets if s.kind is SnippetKind.REVERT_SITE)
    assert site.url.endswith("#L14")
    assert "require(balanceOf[msg.sender] >= amount" in site.code


def test_custom_error_definition_and_revert_site(catalog: RepositoryCatalog) -> None:
    revert = DecodedRevert(kind=RevertKind.CUSTOM_ERROR, raw="0x", name="Locked")
    grounding = Grounder(catalog).ground(facts(revert), ["Vault"])
    kinds = [s.kind for s in grounding.snippets]
    assert kinds == [SnippetKind.FUNCTION, SnippetKind.ERROR_DEFINITION, SnippetKind.REVERT_SITE]
    assert grounding.snippets[1].code.strip() == "error Locked(uint256 until);"


def test_security_notes_link_to_lines(catalog: RepositoryCatalog) -> None:
    grounding = Grounder(catalog).ground(facts(None), ["Vault"])
    titles = {note.title: note for note in grounding.security_notes}
    origin = titles["Uses tx.origin in withdraw"]
    assert origin.severity is Severity.WARNING and origin.url and origin.url.endswith("#L15")
    assert "Sends native currency with a low-level call in withdraw" in titles
    assert any("reentrancy guard" in title for title in titles)


def test_selector_only_match_is_labeled(catalog: RepositoryCatalog) -> None:
    # Unknown contract name (no verified source): a same-selector match is a lead.
    grounding = Grounder(catalog).ground(facts(None), [])
    assert grounding.snippets[0].matched_by.startswith("selector only")
    assert grounding.snippets[0].candidate


def test_selector_only_match_of_another_named_contract_is_not_quoted(
    catalog: RepositoryCatalog,
) -> None:
    # The executed contract is known as FiatTokenV2_2; Vault.withdraw only shares a selector.
    grounding = Grounder(catalog).ground(facts(None), ["FiatTokenV2_2"])
    assert grounding.snippets == []
    assert any("No source for withdraw" in gap.detail for gap in grounding.gaps)


def test_fact_based_notes_without_repositories() -> None:
    proxy_target = Party(address=VAULT_ADDRESS, label="Proxy", implementation="0x" + "c3" * 20)
    approve = CallFacts(
        contract=VAULT_ADDRESS,
        function="approve",
        arguments={"spender": SENDER, "value": 2**256 - 1},
    )
    unverified = facts(
        None,
        target=proxy_target,
        call=approve,
        gaps=[Gap(topic="abi", detail="No ABI found")],
        sender=Party(address=SENDER, flagged_as_scam=True),
    )
    titles = [
        note.title for note in Grounder(RepositoryCatalog([])).ground(unverified, []).security_notes
    ]
    assert titles == [
        "Upgradeable proxy",
        "Executed code is not verified",
        "Unlimited token approval",
        "Address flagged by the explorer",
    ]


def test_missing_function_becomes_a_gap(catalog: RepositoryCatalog) -> None:
    other = CallFacts(contract=VAULT_ADDRESS, function="deposit", selector="0xd0e30db0")
    grounding = Grounder(catalog).ground(facts(None, call=other), ["Vault"])
    assert grounding.snippets == []
    assert grounding.gaps and "No source for deposit" in grounding.gaps[0].detail


def test_revert_site_is_confirmed_only_inside_a_confirmed_function(
    catalog: RepositoryCatalog,
) -> None:
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: insufficient balance"
    )
    confirmed = Grounder(catalog).ground(facts(revert), ["Vault"], DEPLOYED)
    site = next(s for s in confirmed.snippets if s.kind is SnippetKind.REVERT_SITE)
    assert not site.candidate and site.origin == "repository"

    # Selector-only function match: the same require may live in code that never ran.
    unconfirmed = Grounder(catalog).ground(facts(revert), [])
    function, site = unconfirmed.snippets
    assert function.candidate and site.candidate


def test_revert_message_found_by_text_search_is_a_candidate(catalog: RepositoryCatalog) -> None:
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: insufficient balance"
    )
    grounding = Grounder(catalog).ground(facts(revert, call=None), [])
    (site,) = grounding.snippets
    assert site.kind is SnippetKind.REVERT_SITE and site.candidate
    assert "searched across all available source code" in site.matched_by


CHILD = """\
pragma solidity ^0.8.0;

import "./Vault.sol";

contract Ethereum_Vault is Vault, Other(1) {
    function version() external pure returns (uint256) { return 2; }
}
"""


def test_function_inherited_by_the_named_contract_is_confirmed(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    (origin / "contracts").mkdir(parents=True)
    (origin / "contracts" / "Vault.sol").write_text(VAULT)
    (origin / "contracts" / "Ethereum_Vault.sol").write_text(CHILD)
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(["git", *args], cwd=origin, check=True)
    config = RepositoryConfig(url="https://github.com/acme/vault", ref="HEAD")
    catalog = RepositoryCatalog([RepoCheckout(config, tmp_path / "cache", clone_url=str(origin))])
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: insufficient balance"
    )
    # The explorer names the deployed child; withdraw is defined in its parent Vault.
    deployed = DeployedCode(
        address=VAULT_ADDRESS,
        url="https://explorer.test",
        sources={"Vault.sol": VAULT, "Ethereum_Vault.sol": CHILD},
    )
    grounding = Grounder(catalog).ground(facts(revert), ["Ethereum_Vault"], deployed)
    function, site = grounding.snippets
    assert function.contract == "Vault" and not function.candidate
    assert function.matched_by.startswith("inherited by the called contract, and selector;")
    assert not site.candidate


def test_name_match_without_verified_source_is_only_a_candidate(
    catalog: RepositoryCatalog,
) -> None:
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: insufficient balance"
    )
    grounding = Grounder(catalog).ground(facts(revert), ["Vault"])
    function, site = grounding.snippets
    assert function.candidate and site.candidate
    assert "not compared with the deployed code" in function.matched_by


def test_compiler_outside_the_pragma_rules_out_the_commit(catalog: RepositoryCatalog) -> None:
    # Review 3: a fork deployed with 0.6.12 is not the repository commit that requires ^0.8.0.
    deployed = DeployedCode(address=VAULT_ADDRESS, url="x", compiler_version="v0.6.12+commit.1")
    (function,) = Grounder(catalog).ground(facts(None), ["Vault"], deployed).snippets
    assert function.candidate
    assert "compiled with v0.6.12+commit.1" in function.matched_by
    assert "requires solidity ^0.8.0" in function.matched_by


def test_deployed_code_that_differs_is_quoted_from_the_verified_source(
    catalog: RepositoryCatalog,
) -> None:
    changed = VAULT.replace('"Vault: insufficient balance"', '"Vault: low balance"')
    deployed = DeployedCode(
        address=VAULT_ADDRESS, url="https://explorer.test/c", sources={"Vault.sol": changed}
    )
    revert = DecodedRevert(
        kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message="Vault: low balance"
    )
    snippets = Grounder(catalog).ground(facts(revert), ["Vault"], deployed).snippets
    ran, repo, site = snippets
    assert ran.origin == "verified_source" and not ran.candidate
    assert ran.url == "https://explorer.test/c" and ran.repository == VAULT_ADDRESS
    assert repo.origin == "repository" and repo.candidate
    assert "differs from the verified source" in repo.matched_by
    # The failing check is located in the code that actually ran.
    assert site.origin == "verified_source" and not site.candidate
    assert "Vault: low balance" in site.code


def test_identical_function_from_another_build_is_quoted_with_the_caveat(
    catalog: RepositoryCatalog,
) -> None:
    # A fork that deployed the same function text with another compiler (SushiSwap's router
    # vs. Uniswap's commit): the lines are what ran, the commit as a whole is not.
    deployed = DeployedCode(
        address=VAULT_ADDRESS,
        url="x",
        compiler_version="v0.6.12+commit.27d51765",
        sources={"Vault.sol": VAULT.replace("^0.8.0", "0.6.12")},
    )
    ran, copy = Grounder(catalog).ground(facts(None), ["Vault"], deployed).snippets
    assert ran.origin == "verified_source" and not ran.candidate
    assert copy.origin == "repository" and copy.candidate
    assert "same function text" in copy.matched_by and "not the build that ran" in copy.matched_by


def test_unique_revert_in_the_deployed_source_is_confirmed() -> None:
    # The failing check sits in an internal function the called one reached: the only place
    # the executed contract raises the error is the line that failed.
    code = VAULT.replace(
        "        if (block.timestamp < unlockAt) revert Locked(unlockAt);\n", "        _check();\n"
    ).replace(
        "    function withdraw(uint256 amount) external {",
        "    function _check() internal view {\n"
        "        if (block.timestamp < unlockAt) revert Locked(unlockAt);\n    }\n\n"
        "    function withdraw(uint256 amount) external {",
    )
    deployed = DeployedCode(address=VAULT_ADDRESS, url="u", sources={"Vault.sol": code})
    revert = DecodedRevert(kind=RevertKind.CUSTOM_ERROR, raw="0x", name="Locked")
    snippets = Grounder(RepositoryCatalog([])).ground(facts(revert), ["Vault"], deployed).snippets
    site = next(s for s in snippets if s.kind is SnippetKind.REVERT_SITE)
    assert not site.candidate and "the only place" in site.matched_by

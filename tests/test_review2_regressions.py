"""Regression tests for the second external review.

Each test reproduces one reported scenario: a "not paused" revert read as "paused", a Celo fee
shown in the wrong asset in the sender's history, ERC-1155 batches and value-carrying
deployments missing from the transfer list, uint256 ids rounded by JavaScript, lost provenance
and silent failures in partial outages, an unproven "someone else filled it" claim, explorer
URLs with credentials, the demo ignoring the provider set in .env, and state checks that the
Portuguese page showed in English.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from cases import CASES
from eth_abi.abi import encode
from eth_utils.crypto import keccak
from test_review_regressions import (
    FakeLLM,
    Patched,
    cassette,
    context_for,
    explain,
    recording_rpc,
    token_facts,
)

from anychain.abi.decoder import DecodedRevert, RevertKind
from anychain.assistant import Assistant, build_llm_context
from anychain.config import ConfigError, NetworkConfig, load_network_config
from anychain.diagnosis import Category, Confidence, classify_text, diagnose
from anychain.facts import Amount, CallFacts, SourceKind, Transfer, TxKind, format_amount
from anychain.http import HttpClient
from anychain.prompt import check_answer, system_prompt
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient

ROOT = Path(__file__).parent.parent
T1 = CASES["t1_eth_transfer"]
T2 = CASES["t2_usdc_transfer"]


# -- 1. a negated reason keeps its polarity; keyword matches are not "high" -------------------


def error_string(message: str) -> DecodedRevert:
    return DecodedRevert(kind=RevertKind.ERROR_STRING, raw="0x08c379a0", message=message)


def custom_error(name: str) -> DecodedRevert:
    return DecodedRevert(kind=RevertKind.CUSTOM_ERROR, raw="0x", name=name, signature=f"{name}()")


@pytest.mark.parametrize(
    ("revert", "category", "confidence"),
    [
        (error_string("Pausable: not paused"), Category.NOT_PAUSED, Confidence.HIGH),
        (custom_error("ExpectedPause"), Category.NOT_PAUSED, Confidence.HIGH),
        (error_string("Pausable: paused"), Category.PAUSED, Confidence.HIGH),
        (custom_error("EnforcedPause"), Category.PAUSED, Confidence.HIGH),
        (error_string("Vault: not paused"), Category.NOT_PAUSED, Confidence.MEDIUM),
        (error_string("Token is paused for maintenance"), Category.PAUSED, Confidence.MEDIUM),
    ],
)
def test_pause_polarity_and_confidence(
    revert: DecodedRevert, category: Category, confidence: Confidence
) -> None:
    facts = token_facts("transfer", {}, sender="0x" + "a1" * 20)
    facts = facts.model_copy(
        update={"failure": facts.failure.model_copy(update={"revert": revert})}
    )
    diagnosis = diagnose(facts)
    assert diagnosis is not None
    assert (diagnosis.category, diagnosis.confidence) == (category, confidence)
    if category is Category.NOT_PAUSED:
        assert "only works while the contract is paused" in diagnosis.headline
        assert not any("until the contract is unpaused" in step for step in diagnosis.next_steps)
    inferred = any("inferred from words" in line for line in diagnosis.evidence)
    assert inferred is (confidence is Confidence.MEDIUM)


def test_classify_text_checks_negation_first() -> None:
    assert classify_text("Pausable: not paused") is Category.NOT_PAUSED
    assert classify_text("Pausable: paused") is Category.PAUSED


# -- 2. the fee of a related transaction keeps the asset it was paid in -----------------------


def _celo_fee(gas_token: dict[str, Any] | None) -> Any:
    def patch(request: httpx.Request, body: Any) -> Any:
        if request.url.path.endswith("/transactions") and "/addresses/" in request.url.path:
            for item in body["items"]:
                if item["nonce"] == 536:
                    item["type"] = 123
                    item["celo"] = {"gas_token": gas_token}
        return body

    return patch


@pytest.mark.parametrize(
    ("gas_token", "expected"),
    [
        ({"symbol": "USD₮", "decimals": "6"}, "USD₮"),
        (None, "base units of an unidentified fee token"),
    ],
    ids=["named-fee-token", "unnamed-fee-token"],
)
def test_related_fee_uses_the_fee_token(
    ethereum: NetworkConfig, gas_token: dict[str, Any] | None, expected: str
) -> None:
    facts = explain(
        ethereum, Patched(cassette("t2_usdc_transfer"), _celo_fee(gas_token)), "t2_usdc_transfer"
    )
    (earlier,) = [r for r in facts.related if r.nonce == 536]
    assert earlier.fee is not None
    assert expected in earlier.fee.formatted and "ETH" not in earlier.fee.formatted
    # Unaffected neighbours still use the native currency.
    assert all(r.fee is None or "ETH" in r.fee.formatted for r in facts.related if r.nonce != 536)


def test_explorer_history_parses_the_fee_token() -> None:
    item = {
        "hash": "0x" + "11" * 32,
        "nonce": 1,
        "block_number": 5,
        "timestamp": None,
        "status": "ok",
        "method": "transfer",
        "to": {"hash": "0x" + "22" * 20},
        "fee": {"value": "1413249784367340"},
        "type": 123,
        "celo": {"gas_token": {"symbol": "USD₮", "decimals": "6"}},
    }
    http = HttpClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"items": [item]}))
    )
    (related,) = BlockscoutClient("https://celo.blockscout.com", http).sent_transactions(
        "0x" + "33" * 20, 10
    )
    assert (related.fee_token_symbol, related.fee_token_decimals) == ("USD₮", 6)


# -- 3. ERC-1155 batches and value-carrying deployments are transfers -------------------------

BATCH_TOKEN = "0x" + "e5" * 20
TRANSFER_BATCH = (
    "0x" + keccak(text="TransferBatch(address,address,address,uint256[],uint256[])").hex()
)


def _topic(address: str) -> str:
    return "0x" + address[2:].rjust(64, "0")


def _with_batch_log(request: httpx.Request, body: Any) -> Any:
    if request.url.path.endswith(f"{T2}/logs"):
        body["items"].append(
            {
                "address": {"hash": BATCH_TOKEN},
                "topics": [
                    TRANSFER_BATCH,
                    _topic("0x" + "0a" * 20),
                    _topic("0x" + "0b" * 20),
                    _topic("0x" + "0c" * 20),
                ],
                "data": "0x" + encode(["uint256[]", "uint256[]"], [[7, 8], [2, 3]]).hex(),
                "index": 99,
            }
        )
    return body


def test_erc1155_batch_expands_into_one_transfer_per_id(ethereum: NetworkConfig) -> None:
    facts = explain(
        ethereum, Patched(cassette("t2_usdc_transfer"), _with_batch_log), "t2_usdc_transfer"
    )
    batch = [t for t in facts.transfers if t.standard == "ERC-1155"]
    assert [(t.token_id, t.amount.raw if t.amount else None) for t in batch] == [(7, 2), (8, 3)]
    assert {(t.sender, t.recipient) for t in batch} == {("0x" + "0b" * 20, "0x" + "0c" * 20)}
    assert all(t.token == BATCH_TOKEN for t in batch)


def _as_deployment(request: httpx.Request, body: Any) -> Any:
    if request.url.path.endswith(T1):
        body = {**body, "to": None, "created_contract": {"hash": "0x" + "cc" * 20}}
    return body


def test_deployment_with_value_lists_the_transfer_to_the_new_contract(
    ethereum: NetworkConfig,
) -> None:
    facts = explain(
        ethereum, Patched(cassette("t1_eth_transfer"), _as_deployment), "t1_eth_transfer"
    )
    assert facts.kind is TxKind.CONTRACT_CREATION
    (transfer,) = facts.transfers
    assert transfer.recipient == "0x" + "cc" * 20
    assert transfer.amount is not None and transfer.amount.formatted == "0.49638602 ETH"


# -- 4. uint256 values reach the browser as strings -------------------------------------------

BIG = 9007199254740993  # 2**53 + 1: the first integer a JS number cannot hold


def test_uint256_values_are_strings_in_json() -> None:
    transfer = Transfer(
        standard="ERC-721", sender="0x1", recipient="0x2", token_id=BIG, via="event log #0"
    )
    call = CallFacts(contract="0x3", arguments={"tokenId": BIG, "small": 5, "ids": [BIG, 1]})
    dumped = json.loads(
        json.dumps(
            {
                "transfer": transfer.model_dump(mode="json"),
                "call": call.model_dump(mode="json"),
                "amount": format_amount(2**256 - 1, 18, "T").model_dump(mode="json"),
            }
        )
    )
    assert dumped["transfer"]["token_id"] == str(BIG)
    assert dumped["call"]["arguments"] == {"tokenId": str(BIG), "small": 5, "ids": [str(BIG), 1]}
    assert dumped["amount"]["raw"] == str(2**256 - 1)
    # Python callers keep integers.
    assert transfer.token_id == BIG and isinstance(Amount(**{**dumped["amount"]}).raw, int)


def test_browser_shows_the_exact_token_id() -> None:
    payload = Transfer(
        standard="ERC-721", sender="0x1", recipient="0x2", token_id=BIG, via="event log #0"
    ).model_dump_json()
    shown = subprocess.run(
        [
            "node",
            "-e",
            "const t = JSON.parse(process.argv[1]); console.log(`NFT #${t.token_id}`)",
            payload,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert shown == f"NFT #{BIG}"


# -- 5. provenance and failed reads stay visible ----------------------------------------------


class LogsDown(Patched):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(503, text="maintenance")
        return super().handle_request(request)


def test_events_read_from_the_receipt_cite_the_rpc(ethereum: NetworkConfig) -> None:
    facts = explain(ethereum, LogsDown(cassette("t2_usdc_transfer")), "t2_usdc_transfer")
    (event,) = facts.events
    kinds = {facts.source(source_id).kind for source_id in event.sources}
    assert SourceKind.RPC in kinds and SourceKind.EXPLORER not in kinds
    assert any(gap.topic == "events" and "RPC receipt" in gap.detail for gap in facts.gaps)
    (transfer,) = facts.transfers
    assert transfer.sources == event.sources


def test_failed_state_read_becomes_a_diagnosis_gap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="node overloaded")

    rpc = RpcClient(
        "https://rpc.test", HttpClient(transport=httpx.MockTransport(handler), max_retries=0)
    )
    facts = token_facts("transfer", {"to": "0x" + "d4" * 20, "value": 7}, sender="0x" + "a1" * 20)
    facts = facts.model_copy(
        update={
            "failure": facts.failure.model_copy(
                update={"revert": error_string("ERC20: transfer amount exceeds balance")}
            )
        }
    )
    diagnosis = diagnose(facts, rpc)
    assert diagnosis is not None and diagnosis.state_checks == []
    (gap,) = diagnosis.gaps
    assert "could not be read with eth_call" in gap.detail and "Balance of the sender" in gap.detail


# -- 6. "already filled" does not say by whom -------------------------------------------------

FILLED = {"diagnosis": {"category": "already_processed"}, "transaction": {"status": "failed"}}


@pytest.mark.parametrize(
    ("answer", "flagged"),
    [
        ("The relay had already been filled by another relayer [S1].", True),
        ("Someone else completed it first, so the sender lost the race [S1].", True),
        ("A relay já tinha sido preenchida por outra pessoa [S1].", True),
        ("It may have been another relayer or an earlier transaction of the sender [S1].", False),
        ("The relay had already been filled; who filled it is not known [S1].", False),
    ],
)
def test_attribution_of_an_already_processed_action(answer: str, flagged: bool) -> None:
    assert bool(check_answer(answer, FILLED, []).attribution_claims) is flagged


def test_attribution_only_applies_to_already_processed() -> None:
    context = {"diagnosis": {"category": "slippage"}}
    assert check_answer("Another user traded first [S1].", context, []).attribution_claims == []


def test_unproven_attribution_triggers_one_rewrite(ethereum: NetworkConfig) -> None:
    llm = FakeLLM(
        [
            "**Summary** The transaction failed: the relay was already filled by another "
            "relayer [S1].",
            "**Summary** The transaction failed: the relay had already been filled, and who "
            "filled it is not known [S1].",
        ]
    )
    assistant = Assistant(context_for(ethereum, cassette("f2_custom_error_proxy")), llm)
    report = assistant.analyze(CASES["f2_custom_error_proxy"]).report
    assert len(llm.calls) == 2 and "not by whom" in llm.calls[1][-1].content
    assert report.answer is not None and report.answer.check.attribution_claims == []
    assert "never say someone else did it" in system_prompt()
    assert not any("Another party" in cause for cause in report.diagnosis.likely_causes)


# -- 7. explorer URLs cannot carry credentials ------------------------------------------------

MINIMAL = """\
name: Local
chain_id: 31337
explorer:
  url: {explorer}
rpc:
  url: http://localhost:8545
"""


@pytest.mark.parametrize(
    "explorer",
    [
        "https://user:secret@explorer.example",
        "https://explorer.example/?apikey=secret",
        "https://explorer.example/#token=secret",
    ],
)
def test_explorer_url_with_credentials_is_rejected(tmp_path: Path, explorer: str) -> None:
    path = tmp_path / "net.yaml"
    path.write_text(MINIMAL.format(explorer=explorer))
    with pytest.raises(ConfigError, match="explorer's public URL"):
        load_network_config(path)


def test_public_explorer_url_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "net.yaml"
    path.write_text(MINIMAL.format(explorer="https://explorer.example/sub"))
    assert load_network_config(path).explorer.base == "https://explorer.example/sub"


# -- 8. the demo reads the provider the same way the CLI does ---------------------------------


@pytest.mark.parametrize(
    ("dotenv", "environment", "expected"),
    [
        ("LLM_PROVIDER=anthropic\n", {}, "anthropic"),
        (
            "LLM_PROVIDER=anthropic\n",
            {"LLM_PROVIDER": "openai"},
            "openai",
        ),  # env wins, as in the CLI
        ("", {}, "ollama"),
    ],
)
def test_demo_resolves_the_provider_from_dotenv(
    tmp_path: Path, dotenv: str, environment: dict[str, str], expected: str
) -> None:
    script = (ROOT / "scripts" / "demo.sh").read_text()
    start = script.index("llm_setting() {")
    function = script[start : script.index("\n}\n", start) + 3]
    (tmp_path / ".env").write_text(dotenv)
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_")}
    env.update(environment, UV_PROJECT=str(ROOT))
    result = subprocess.run(
        ["bash", "-c", f"{function}\nllm_setting LLM_PROVIDER ollama"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == expected


# -- 9. state checks carry structured parts for the page's language ---------------------------


def test_state_checks_are_structured_and_translated(ethereum: NetworkConfig) -> None:
    holder, operator = "0x" + "a1" * 20, "0x" + "b2" * 20
    rpc, _ = recording_rpc({holder: 10}, {(holder, operator): 1})
    facts = token_facts(
        "transferFrom", {"from": holder, "to": "0x" + "d4" * 20, "value": 5}, sender=operator
    )
    diagnosis = diagnose(facts, rpc)
    assert diagnosis is not None
    balance, allowance = diagnosis.state_checks
    assert (balance.kind, balance.account, balance.account_role) == (
        "balance",
        holder,
        "token holder (from)",
    )
    assert (allowance.spender, allowance.spender_role, allowance.enough) == (
        operator,
        "caller",
        False,
    )
    assert balance.enough is True and balance.needed is not None

    # The model keeps the sentences only; the structured copies are for the page.
    context = build_llm_context(facts, diagnosis, [])
    check = context["diagnosis"]["state_checks"][0]
    assert "description" in check and "account_role" not in check

    script = (
        "import('./src/anychain/web/static/i18n.js').then((m) => {"
        "const pt = m.STRINGS.pt;"
        "console.log(pt.checkBalance(pt.roles['token holder (from)'] + ' 0xa1…a1', 'USDC'));"
        "console.log(m.translate('Balance of the sender 0x1 in USDC could not be read with "
        "eth_call (x), so it is not known whether retrying now would pass this check.', 'pt'));})"
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert out[0] == "Saldo do titular dos tokens (from) 0xa1…a1 em USDC"
    assert out[1].startswith("Não foi possível ler com eth_call: Saldo do remetente 0x1")

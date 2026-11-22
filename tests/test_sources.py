import pytest
from cases import CASES

from anychain.config import NetworkConfig
from anychain.errors import NotFoundError, RpcError
from anychain.http import HttpClient
from anychain.models import TxStatus
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient

USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
ACROSS_PROXY = "0x5c7bcd6e7de5423a257d81b442095a1a6ced35c5"
ACROSS_LOGIC = "0x456ac26e5ec083ee9889eba0d1a0a582502b8e84"


def explorer(config: NetworkConfig, http: HttpClient) -> BlockscoutClient:
    return BlockscoutClient(config.explorer.base, http)


def rpc(config: NetworkConfig, http: HttpClient) -> RpcClient:
    return RpcClient(str(config.rpc.url), http)


@pytest.mark.parametrize(
    ("case", "status", "log_count"),
    [
        ("t1_eth_transfer", TxStatus.SUCCESS, 0),
        ("t2_usdc_transfer", TxStatus.SUCCESS, 1),
        ("t3_uniswap_swap", TxStatus.SUCCESS, 5),
        ("f1_slippage", TxStatus.FAILED, 0),
        ("f2_custom_error_proxy", TxStatus.FAILED, 0),
        ("f3_unverified_contract", TxStatus.FAILED, 0),
    ],
)
def test_explorer_transaction_and_logs(
    case: str, status: TxStatus, log_count: int, ethereum: NetworkConfig, http: HttpClient
) -> None:
    client = explorer(ethereum, http)
    result = client.transaction(CASES[case])
    assert result.tx.hash == CASES[case]
    assert result.tx.status is status
    assert result.tx.fee and result.tx.fee > 0
    assert len(client.logs(CASES[case])) == log_count
    assert (result.revert is not None) == (status is TxStatus.FAILED)


@pytest.mark.parametrize("case", ["t1_eth_transfer"])
def test_explorer_keeps_third_party_tags(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    sender = explorer(ethereum, http).transaction(CASES[case]).sender
    assert sender.is_contract is False
    assert any("Phishing" in tag for tag in sender.tags)


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_explorer_proxy_and_custom_error(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    client = explorer(ethereum, http)
    result = client.transaction(CASES[case])
    assert result.revert is not None
    assert result.revert.signature == "RelayFilled()"
    assert result.revert.selector == "0x8f260c60"
    assert result.target is not None
    assert result.target.implementations[0].address == ACROSS_LOGIC

    proxy = client.contract(ACROSS_PROXY)
    logic = client.contract(ACROSS_LOGIC)
    assert proxy is not None and proxy.proxy_type == "eip1967"
    assert logic is not None and logic.is_verified and logic.abi
    assert logic.file_path == "contracts/spoke-pools/Ethereum_SpokePool.sol"


@pytest.mark.parametrize("case", ["t3_uniswap_swap"])
def test_explorer_internal_calls(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    calls = explorer(ethereum, http).internal_calls(CASES[case])
    assert len(calls) == 7
    assert {call.type for call in calls} == {"call", "staticcall"}
    assert any(call.value == 17_370_000_000_000_000 for call in calls)


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_explorer_token_metadata(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    token = explorer(ethereum, http).token(USDC)
    assert token is not None
    assert (token.symbol, token.decimals, token.type) == ("USDC", 6, "ERC-20")


@pytest.mark.parametrize("case", ["f3_unverified_contract"])
def test_explorer_unverified_contract(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    client = explorer(ethereum, http)
    target = client.transaction(CASES[case]).target
    assert target is not None and target.implementations
    logic = client.contract(target.implementations[0].address)
    assert logic is None or (not logic.is_verified and logic.abi is None)


@pytest.mark.parametrize("case", ["t2_usdc_transfer", "f1_slippage"])
def test_rpc_transaction_matches_explorer(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    from_explorer = explorer(ethereum, http).transaction(CASES[case]).tx
    from_rpc, logs = rpc(ethereum, http).transaction(CASES[case])
    for field in ("status", "block_number", "sender", "to", "value", "input", "gas_used", "fee"):
        assert getattr(from_rpc, field) == getattr(from_explorer, field), field
    assert from_rpc.timestamp == from_explorer.timestamp
    assert len(logs) == (1 if case == "t2_usdc_transfer" else 0)


@pytest.mark.parametrize("case", ["t2_usdc_transfer"])
def test_rpc_eth_call_reads_contract_state(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    client = rpc(ethereum, http)
    assert client.chain_id() == 1
    decimals = client.call(USDC, "0x313ce567")  # decimals()
    assert int(decimals, 16) == 6


@pytest.mark.parametrize("case", ["f2_custom_error_proxy"])
def test_rpc_reads_proxy_implementation(
    case: str, ethereum: NetworkConfig, http: HttpClient
) -> None:
    assert rpc(ethereum, http).implementation_address(ACROSS_PROXY) is not None


@pytest.mark.parametrize("case", ["f1_slippage"])
def test_rpc_errors_are_typed(case: str, ethereum: NetworkConfig, http: HttpClient) -> None:
    client = rpc(ethereum, http)
    with pytest.raises(NotFoundError):
        client.transaction("0x" + "00" * 32)
    with pytest.raises(RpcError):
        client.call(USDC, "0xdeadbeef")  # unknown selector reverts


def test_fee_paid_in_a_token_keeps_its_symbol() -> None:
    from anychain.sources.blockscout import _parse_transaction

    data = {
        "hash": "0x" + "ab" * 32,
        "status": "ok",
        "from": {"hash": "0x" + "11" * 20},
        "to": None,
        "fee": {"value": "1251677428192184"},
        "celo": {"gas_token": {"symbol": "USD₮", "decimals": "18"}},
    }
    tx = _parse_transaction(data).tx
    assert (tx.fee_token_symbol, tx.fee_token_decimals) == ("USD₮", 18)

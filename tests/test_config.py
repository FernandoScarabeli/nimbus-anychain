from pathlib import Path

import pytest

from anychain.config import AbiSourceKind, ConfigError, load_network_config

CONFIG_DIR = Path(__file__).parent.parent / "config"

MINIMAL = """
name: Local
chain_id: 31337
explorer: {url: "https://explorer.example"}
rpc: {url: "http://localhost:8545"}
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "network.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("path", sorted(CONFIG_DIR.glob("*.yaml")), ids=lambda p: p.name)
def test_shipped_configs_are_valid(path: Path) -> None:
    config = load_network_config(path)
    assert config.chain_id > 0
    assert config.explorer.base.startswith("https://")


def test_minimal_config_gets_defaults(tmp_path: Path) -> None:
    config = load_network_config(write(tmp_path, MINIMAL))
    assert config.abi_strategy == [AbiSourceKind.EXPLORER, AbiSourceKind.REPOSITORY]
    assert config.native_currency.symbol == "ETH"
    assert config.http.max_retries == 3
    assert config.repositories == []


def test_env_variables_are_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_RPC", "https://rpc.example/key")
    text = MINIMAL.replace("http://localhost:8545", "${MY_RPC}")
    assert str(load_network_config(write(tmp_path, text)).rpc.url) == "https://rpc.example/key"


def test_env_default_used_when_variable_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_RPC", "")
    text = MINIMAL.replace("http://localhost:8545", "${MY_RPC:-http://fallback:8545}")
    assert str(load_network_config(write(tmp_path, text)).rpc.url) == "http://fallback:8545/"


def test_missing_env_variable_without_default_fails(tmp_path: Path) -> None:
    text = MINIMAL.replace("http://localhost:8545", "${SURELY_NOT_SET_ANYWHERE}")
    with pytest.raises(ConfigError, match="SURELY_NOT_SET_ANYWHERE"):
        load_network_config(write(tmp_path, text))


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("abi_strategy: [explorer, explorer]", "unique"),
        ("abi_strategy: [etherscan]", "abi_strategy"),
        ("unknown_key: 1", "unknown_key"),
        ("repositories: [{url: 'https://gitlab.com/a/b'}]", "github.com"),
        (
            "repositories: [{url: 'https://github.com/a/b', contracts: {'0x12': 'A.sol'}}]",
            "invalid contract address",
        ),
    ],
)
def test_invalid_configs_are_rejected(tmp_path: Path, extra: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_network_config(write(tmp_path, MINIMAL + extra))


def test_invalid_url_and_chain_id_are_reported_together(tmp_path: Path) -> None:
    text = MINIMAL.replace("31337", "0").replace("https://explorer.example", "not a url")
    with pytest.raises(ConfigError) as error:
        load_network_config(write(tmp_path, text))
    assert "chain_id" in str(error.value)
    assert "explorer.url" in str(error.value)


def test_missing_file_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_network_config(tmp_path / "missing.yaml")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_network_config(write(tmp_path, "name: [unclosed"))


def test_repository_addresses_are_normalized(tmp_path: Path) -> None:
    text = MINIMAL + (
        "repositories:\n"
        "  - url: https://github.com/Uniswap/v2-periphery.git\n"
        "    contracts: {'0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D': contracts/R.sol}\n"
    )
    repo = load_network_config(write(tmp_path, text)).repositories[0]
    assert repo.slug == "Uniswap/v2-periphery"
    assert repo.url == "https://github.com/Uniswap/v2-periphery"
    assert "0x7a250d5630b4cf539739df2c5dacb4c659f2488d" in repo.contracts

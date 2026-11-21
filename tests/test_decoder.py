from eth_abi import encode

from anychain.abi.decoder import (
    AbiIndex,
    AbiOrigin,
    AbiProvenance,
    RevertKind,
    decode_call,
    decode_log,
    decode_revert,
)
from anychain.abi.signatures import event_topic, selector, signature
from anychain.models import Log

ALICE = "0x" + "a1" * 20
BOB = "0x" + "b2" * 20
TRANSFER_TOPIC = event_topic("Transfer(address,address,uint256)")
REPO = AbiProvenance(origin=AbiOrigin.REPOSITORY, detail="test")


def word(address: str) -> str:
    return "0x" + "00" * 12 + address[2:]


def test_signature_expands_nested_tuples() -> None:
    entry = {
        "name": "fill",
        "inputs": [
            {
                "type": "tuple[]",
                "components": [
                    {"type": "uint256"},
                    {"type": "tuple", "components": [{"type": "bool"}]},
                ],
            },
            {"type": "bytes32"},
        ],
    }
    assert signature(entry) == "fill((uint256,(bool))[],bytes32)"
    assert selector("transfer(address,uint256)") == "0xa9059cbb"


def test_decode_standard_erc20_transfer_call() -> None:
    data = "0xa9059cbb" + encode(["address", "uint256"], [BOB, 50_000_000]).hex()
    call = decode_call(AbiIndex.standard(), data)
    assert call is not None
    assert call.signature == "transfer(address,uint256)"
    assert [(p.name, p.value) for p in call.params] == [("to", BOB), ("value", 50_000_000)]
    assert call.provenance.origin is AbiOrigin.STANDARD


def test_unknown_or_malformed_calldata_is_not_decoded() -> None:
    assert decode_call(AbiIndex.standard(), "0x12345678") is None
    assert decode_call(AbiIndex.standard(), "0xa9059cbb00") is None
    assert decode_call(AbiIndex.standard(), "0x") is None


def test_erc20_and_erc721_transfer_are_told_apart_by_topic_count() -> None:
    index = AbiIndex.standard()
    erc20 = Log(
        address="0xtoken",
        topics=[TRANSFER_TOPIC, word(ALICE), word(BOB)],
        data="0x" + encode(["uint256"], [7]).hex(),
        index=0,
    )
    erc721 = Log(
        address="0xnft",
        topics=[TRANSFER_TOPIC, word(ALICE), word(BOB), "0x" + encode(["uint256"], [42]).hex()],
        index=1,
    )
    fungible, nft = decode_log(index, erc20), decode_log(index, erc721)
    assert fungible is not None and fungible.arg("value") == 7 and fungible.arg("from") == ALICE
    assert nft is not None and nft.arg("tokenId") == 42 and nft.arg("to") == BOB


def test_indexed_dynamic_values_stay_as_hashes() -> None:
    abi = [
        {
            "type": "event",
            "name": "Named",
            "inputs": [{"name": "label", "type": "string", "indexed": True}],
        }
    ]
    topic = "0x" + "cd" * 32
    event = decode_log(
        AbiIndex().add(abi, REPO),
        Log(address="0x1", topics=[event_topic("Named(string)"), topic], index=0),
    )
    assert event is not None and event.params[0].value == topic


def test_revert_error_string_and_panic() -> None:
    index = AbiIndex.standard()
    error = decode_revert(index, "0x08c379a0" + encode(["string"], ["too little received"]).hex())
    assert error.kind is RevertKind.ERROR_STRING
    assert error.message == "too little received"
    panic = decode_revert(index, "0x4e487b71" + encode(["uint256"], [0x11]).hex())
    assert panic.kind is RevertKind.PANIC
    assert panic.panic_code == 0x11 and "overflow" in (panic.message or "")


def test_revert_custom_error_unknown_and_empty() -> None:
    abi = [{"type": "error", "name": "RelayFilled", "inputs": []}]
    index = AbiIndex().add(abi, REPO)
    custom = decode_revert(index, "0x8f260c60")
    assert custom.kind is RevertKind.CUSTOM_ERROR and custom.signature == "RelayFilled()"
    assert custom.provenance == REPO
    assert decode_revert(AbiIndex(), "0x8f260c60").kind is RevertKind.UNKNOWN_SELECTOR
    assert decode_revert(index, "0x").kind is RevertKind.EMPTY
    assert decode_revert(index, None).kind is RevertKind.EMPTY


def test_first_source_wins_on_conflicts() -> None:
    entry = {"type": "error", "name": "Oops", "inputs": []}
    first = AbiProvenance(origin=AbiOrigin.EXPLORER)
    index = AbiIndex().add([entry], first).add([entry], REPO)
    assert index.errors[selector("Oops()")][1] == first

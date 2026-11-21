from anychain.abi.signatures import selector, signature
from anychain.abi.solidity import SourceIndex

SOURCE = """
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

type Amount is uint128;

interface IToken { function balanceOf(address who) external view returns (uint); }

library Types {
    enum Side { Buy, Sell }
    struct Order { address maker; uint amount; Side side; bytes32[] tags; }
}

contract Exchange {
    /* a comment with { braces } and function fake( */
    event Filled(address indexed maker, Types.Order order, string note) anonymous;
    error NotEnough(Amount wanted, IToken token);

    function fill(Types.Order[] calldata orders, address payable to) external returns (bool) {
        require(orders.length > 0, "no orders {");
        return true;
    }

    function quote(uint x) public pure returns (uint) { return x; }
}
"""


def build() -> SourceIndex:
    index = SourceIndex()
    index.add_file("contracts/Exchange.sol", SOURCE)
    return index


def test_definitions_have_contract_and_lines() -> None:
    index = build()
    (fill,) = index.find("function", "fill")
    assert fill.contract == "Exchange"
    assert (fill.start_line, fill.end_line) == (19, 22)
    assert "require" in index.lines(fill.file, fill.start_line, fill.end_line)
    assert not fill.is_view()
    assert index.find("function", "quote")[0].is_view()
    assert index.find("function", "fake") == []  # inside a comment


def test_user_types_resolve_to_abi_types() -> None:
    index = build()
    fill = index.abi_entry(index.find("function", "fill")[0])
    assert fill is not None
    assert signature(fill) == "fill((address,uint256,uint8,bytes32[])[],address)"
    assert fill["inputs"][0]["components"][0]["name"] == "maker"

    error = index.abi_entry(index.find("error", "NotEnough")[0])
    assert error is not None and signature(error) == "NotEnough(uint128,address)"


def test_events_keep_indexed_and_anonymous_flags() -> None:
    index = build()
    event = index.abi_entry(index.find("event", "Filled")[0])
    assert event is not None
    assert event["anonymous"] is True
    assert [param["indexed"] for param in event["inputs"]] == [True, False, False]
    assert signature(event) == "Filled(address,(address,uint256,uint8,bytes32[]),string)"


def test_real_world_selectors() -> None:
    index = SourceIndex()
    index.add_file(
        "Router.sol",
        "contract R { function swapExactTokensForTokens(uint amountIn, uint amountOutMin, "
        "address[] calldata path, address to, uint deadline) external returns "
        "(uint[] memory amounts) {} }",
    )
    entry = index.abi_entry(index.find("function", "swapExactTokensForTokens")[0])
    assert entry is not None
    assert selector(signature(entry)) == "0x38ed1739"


def test_mapping_parameters_are_skipped() -> None:
    index = SourceIndex()
    index.add_file("L.sol", "library L { function f(mapping(uint => uint) storage m) internal {} }")
    assert index.abi() == []

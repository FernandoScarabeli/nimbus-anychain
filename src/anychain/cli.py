"""Command-line entry point: ``anychain explain <tx-hash>``."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from dotenv import load_dotenv

from anychain.config import ConfigError, load_network_config
from anychain.context import ChainContext
from anychain.errors import AnychainError
from anychain.explainer import TransactionExplainer
from anychain.render import render_facts

DEFAULT_NETWORK = "config/ethereum.yaml"


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="anychain", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    explain = commands.add_parser("explain", help="explain a transaction")
    explain.add_argument("tx_hash")
    explain.add_argument(
        "--network",
        default=os.environ.get("ANYCHAIN_NETWORK", DEFAULT_NETWORK),
        help="network config file (default: $ANYCHAIN_NETWORK or %(default)s)",
    )
    explain.add_argument("--json", action="store_true", help="print the structured facts as JSON")
    explain.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        config = load_network_config(args.network)
        facts = TransactionExplainer(ChainContext.build(config)).explain(args.tx_hash)
    except (ConfigError, AnychainError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(facts.model_dump_json(indent=2) if args.json else render_facts(facts))
    return 0


if __name__ == "__main__":
    sys.exit(main())

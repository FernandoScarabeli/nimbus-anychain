"""Wiring: build every client for one network from its config."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from anychain.abi.resolver import AbiResolver
from anychain.config import NetworkConfig
from anychain.http import HttpClient
from anychain.replay import ReplayTransport, load_cassettes
from anychain.repository import DEFAULT_CACHE_DIR, RepositoryCatalog
from anychain.sources.blockscout import BlockscoutClient
from anychain.sources.rpc import RpcClient


@dataclass
class ChainContext:
    config: NetworkConfig
    http: HttpClient
    explorer: BlockscoutClient
    rpc: RpcClient
    repositories: RepositoryCatalog
    resolver: AbiResolver

    @classmethod
    def build(
        cls,
        config: NetworkConfig,
        http: HttpClient | None = None,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        repositories: RepositoryCatalog | None = None,
    ) -> ChainContext:
        replay = os.environ.get("ANYCHAIN_REPLAY")
        if http is None and replay:
            # Offline: recorded responses only; repositories would need git and the network.
            http = HttpClient(transport=ReplayTransport(load_cassettes(replay), strict=False))
            repositories = repositories or RepositoryCatalog([])
        http = http or HttpClient(
            timeout_seconds=config.http.timeout_seconds, max_retries=config.http.max_retries
        )
        explorer = BlockscoutClient(config.explorer.base, http)
        rpc = RpcClient(str(config.rpc.url), http, expected_chain_id=config.chain_id)
        repos = repositories or RepositoryCatalog.from_configs(config.repositories, cache_dir)
        return cls(
            config=config,
            http=http,
            explorer=explorer,
            rpc=rpc,
            repositories=repos,
            resolver=AbiResolver(config, explorer, rpc, repos),
        )

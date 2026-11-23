# Architecture

AnyChain answers one question about a transaction hash: what happened, and if it failed, why
and what to do next. The design rests on one rule.

**Facts and explanation are separate layers.** Deterministic code builds a structured,
verifiable record of the transaction from the explorer, the RPC node and the contract source.
The language model only receives that record and writes prose on top of it, citing the
sources the record carries. Anything the record does not contain, the model must say it does
not know.

This rule makes citations possible, keeps the model from inventing on-chain data, and lets
the tool degrade to a useful report when no model is available.

## Request flow

```mermaid
flowchart LR
    UI[Web page / CLI] --> API[FastAPI jobs]
    API --> A[Assistant]
    subgraph Deterministic
        A --> E[TransactionExplainer]
        E --> BS[Blockscout API v2]
        E --> RPC[JSON-RPC node]
        E --> R[AbiResolver]
        R --> BS
        R --> G[(Pinned repo checkouts)]
        A --> D[diagnose]
        D --> RPC
        A --> GR[Grounder]
        GR --> G
        A --> GN[gas_notes]
        A --> T[triage_questions]
    end
    A -->|facts JSON + sources| L[LLMClient]
    L --> O[Ollama / Anthropic / OpenAI-compatible]
    L --> C[check_answer]
```

1. **Collect.** `TransactionExplainer` reads the transaction, receipt, logs and internal
   calls from Blockscout. If the explorer fails, it falls back to the RPC node and records
   what was lost as a gap.
2. **Decode.** `AbiResolver` follows the `abi_strategy` in the network config: verified ABI
   from the explorer first, then the configured repositories, then standard fragments
   (ERC-20/721/1155, WETH, `Error(string)`, `Panic(uint256)`). Proxies are resolved to their
   implementation through the explorer or the EIP-1967 storage slot. Every decoded item keeps
   its provenance.
3. **Facts.** The result is a `TransactionFacts` object: parties, decoded call, transfers
   (only movements that took effect: a reverted or pending transaction has none, and
   `value_outcome` says whether the attached value was transferred, returned or not settled),
   events, failure, the sender's neighbouring transactions, fee details, gaps, and numbered
   sources `S1..Sn`. Each fact lists the sources it came from.
4. **Diagnose.** For failed transactions, `diagnose` classifies the revert payload (reason
   string, custom error name, panic code) into a category with a fixed playbook of likely
   causes and next steps. Exact reasons from known libraries map to a category with high
   confidence; keyword matches keep medium confidence and say so in the evidence, and negated
   reasons are matched first (`not paused` before `paused`). For balance and allowance
   failures it reads the current state with `eth_call` (holder and spender follow the ERC-20
   roles of the call), labelled as current state; a read that fails becomes a diagnosis gap.
5. **Ground.** `Grounder` finds the called function, the custom error definition and the
   line that reverted in two kinds of source: the explorer's verified source of the executed
   contract (the implementation behind a proxy) and the pinned repositories, with permalinks
   to the commit. The verified source is the reference for what ran. A repository function is
   confirmed only when it is identical to the deployed one after removing comments and
   whitespace; when it differs, the deployed function is quoted and the repository one is a
   `candidate`; without a verified source it stays a `candidate`, and a deployed compiler
   outside the file's `pragma` says the commit is not what ran (SushiSwap's
   `UniswapV2Router02` is not Uniswap's commit). A revert line is confirmed inside the
   confirmed function, or as the only place the deployed source raises that error (an
   internal function reached by the call). Candidates are labelled as such in the page, the
   source list and the model's context. It also
   adds pattern-based security notes (proxy admin, `tx.origin`, `delegatecall`, external calls
   without a visible reentrancy guard, unverified code, unlimited approvals, flagged
   addresses). These are leads for a review, not audit findings.
6. **Gas notes.** `gas_notes` applies a few rules to the facts: a reverted transaction that
   simulation would have caught, a high priority tip, a separate approval right before the
   call, revert strings where custom errors would be cheaper.
7. **Triage (optional).** Three fixed questions (who you are, what you need, how technical)
   pause the analysis before the model writes. The answers become a `user_context` block and
   pick the mode.
8. **Explain.** The assistant sends the facts as JSON with a system prompt for the chosen mode
   (`support`, `developer` or `auditor`). `check_answer` then verifies the reply: citations
   must point to known sources, any address or hash in the text must appear in the facts, and
   when the facts cannot tell whose balance or allowance was missing (no ABI for the executed
   contract), no sentence may blame a specific account without hedging. Token amounts in the
   text must match an amount in the facts (rounding and 1,234.5/1.234,5 notation allowed),
   and no sentence may say a failed or pending transaction succeeded. Every other number of
   100 or more (gas, fees, nonces, blocks) must match a number in the facts, so a cited
   "42,000 gas" for 21,000 fails, and a sentence that states a fact (a number, an address, a
   word like failed or paid) without a source id is listed; the page underlines it. An
   answer that fails
   these checks gets one rewrite round, logged as `llm_retry` with the reason. Problems that
   remain are reported next to the answer, not hidden.

Follow-up questions reuse the same conversation. The facts are sent once, with the first
question.

## Modules

| Module | Responsibility |
| --- | --- |
| `config.py` | Network YAML, validated with pydantic, with `${VAR:-default}` expansion |
| `http.py` | JSON client with timeouts, retries with backoff, and one log line per request |
| `sources/blockscout.py`, `sources/rpc.py` | Explorer and node clients, normalized into `models.py` |
| `abi/` | Selectors, decoding of calls, logs and reverts, a light Solidity scanner, the resolver |
| `repository.py` | Shallow, sparse git checkouts of the configured repos at pinned commits |
| `explainer.py`, `facts.py` | Building `TransactionFacts` |
| `diagnosis.py` | Failure categories, playbooks and state checks |
| `grounding.py` | Source snippets, revert sites and security notes |
| `gas.py`, `triage.py` | Gas notes and the triage questions |
| `prompt.py`, `assistant.py` | Prompt, modes, answer checks and the orchestration |
| `llm/` | `LLMClient` protocol and the Ollama, Anthropic and OpenAI-compatible clients |
| `observability.py` | JSON-line logs and per-analysis traces |
| `web/` | FastAPI app, background jobs and the single page |
| `cli.py` | `anychain explain`, `anychain chat`, `anychain serve` |

## Portability

Everything network-specific lives in one YAML file under `config/`: explorer URL, RPC URL,
native currency, ABI strategy and repositories (with optional address-to-file mappings for
contracts that are not verified on the explorer). The repository ships four networks
(Ethereum mainnet, Sepolia, OP Mainnet, Celo); Celo was added with its file alone. Chain
quirks that the explorer reports in a standard way are handled generically: Celo, for
example, lets users pay fees in a token, and the fee is shown in that token. Pointing the tool at a private network, such as
CloudWalk's, means adding one more file. The code does not change.

The LLM provider is chosen through environment variables (`LLM_PROVIDER`, `LLM_MODEL`,
`LLM_BASE_URL`). Each provider implements the same small `LLMClient` protocol, so there is no
framework between the code and the vendor.

## Graceful degradation

Missing data never becomes a guess. It becomes a `Gap` with what is needed to proceed:

- explorer down: the facts come from the RPC node, without labels, verified ABIs or internal calls
- more than 10 explorer pages of logs or internal calls: logs are re-read from the RPC receipt; whatever stays incomplete is a gap
- RPC node on another chain than `chain_id`: the analysis stops with an error; chain id unreadable: a gap
- no ABI: calls and errors are shown raw, and the report says how to decode them (verify the contract, or map it to a repository file)
- revert data unavailable: the call is re-run with `eth_call` at the previous block, labelled as a reproduction
- repository unavailable: the code quotes are skipped and the gap is listed
- no LLM, or the LLM fails: the page and the CLI still show the facts, the diagnosis and the sources, with the reason the explanation is missing

## API and page

`anychain serve` starts FastAPI on `127.0.0.1:8000`. An analysis runs in a worker thread in
two phases: the deterministic report (seconds), then the explanation (up to minutes on a local
model). `GET /api/analyses/{id}` returns the whole state after each step, including the live
trace, so the page shows the facts while the model writes. Questions are queued per
conversation. State is kept in memory; the page is plain HTML, CSS and JavaScript with no
build step. The OpenAPI docs are at `/api/docs`. Integers that do not fit a JavaScript number
(token ids, raw amounts, large decoded arguments) are sent as decimal strings.

## Observability

Every module logs through `logging` with an `event` field. Two sinks consume it:

- `logs/anychain.jsonl`: one JSON object per event (HTTP request, repository fetch, stage,
  LLM call with tokens and duration, answer check), tagged with the analysis `run_id`
- the trace attached to each analysis, scoped with a context variable so concurrent analyses
  do not mix; the CLI prints it with `--trace`, and the page shows it in a collapsible panel

Endpoints that can carry a key are POST endpoints: the RPC node (`/v2/<key>`) and LLM
providers (a key in the base URL). `HttpClient.post_json` logs, traces and raises with the
origin only (`scheme://host`), and `RpcClient` exposes only that origin, which is what reaches both sinks, error messages,
the source list and the model; a regression test checks all of them.

## Testing

The tests run offline against recorded responses ("cassettes") of six real mainnet
transactions: an ETH transfer, a USDC transfer, a Uniswap swap, a slippage revert, a custom
error behind a proxy, and a revert in unverified code. `ANYCHAIN_RECORD=1 uv run pytest`
refreshes them from the live services; they keep the explorer's verified sources, so code
grounding is tested against what was deployed. Recorded RPC answers from Celo (a fee paid in
USD₮) and OP Mainnet (a fee with an L1 data part) cover the RPC fallback on other networks.
The LLM is replaced by a fake client in tests. The same recordings drive the offline demo:
`anychain explain <hash> --replay tests/cassettes` (or `ANYCHAIN_REPLAY`) answers every
explorer and RPC request from them, and anything unrecorded fails like an unreachable service,
so the report degrades exactly as it would live.

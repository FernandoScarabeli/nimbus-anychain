# AnyChain Transaction Assistant

**English** · [Português](README.pt-BR.md)

Paste a transaction hash from any EVM network and get back what happened, why it failed (if
it did) and what to do next. Every statement links to its source: the explorer, the RPC node
or a pinned line of contract code. When the data is missing, the assistant says so and names
what it would need.

This is my solution to challenge 1.4 of the CloudWalk Nimbus program.

## Overview

- **Explains transactions:** calls, value and token transfers (native, ERC-20, ERC-721,
  ERC-1155 single and batch, value sent to a new contract), emitted events, fees in the asset
  they were paid in.
- **Diagnoses failures:** decodes revert strings, custom errors and panic codes, classifies
  the failure (slippage, allowance, permission, already processed, out of gas, ...), lists
  likely causes and next steps, and reads current balances or allowances with `eth_call`
  when they matter. Known reasons from widely used libraries (OpenZeppelin, Uniswap, Across)
  get high confidence; a category inferred from keywords keeps the raw reason, medium
  confidence, and respects negation (`Pausable: not paused` is not "paused").
- **Grounds answers in contract code:** finds the called function and the check that most
  likely reverted in the configured GitHub repositories, pinned to a commit, and adds
  pattern-based security notes. A revert line is presented as the failing check only when it
  sits inside the called contract's confirmed source; text or selector matches elsewhere are
  shown as *candidates*.
- **Runs on any EVM network:** a network is one YAML file (explorer, RPC, repositories, ABI
  strategy). Ethereum mainnet, Sepolia, OP Mainnet and Celo are included; Celo was added with
  its YAML file alone, as a check that nothing network-specific lives in the code.
- **Runs locally:** Ollama with `qwen3:14b` by default; Anthropic or any OpenAI-compatible
  API through environment variables. Without a model, you still get the full deterministic
  report.
- **Interfaces:** a web page with follow-up questions and a live trace, a local HTTP API and
  a CLI.

Extras from the challenge's bonus list:

- **Triage:** three short questions before concluding (who you are, what you need, how
  technical the answer should be).
- **Modes:** `support` (plain language), `developer` (technical) and `auditor` (security
  review).
- **Related transactions:** the sender's transactions just before and after, which shows
  retries and the approvals that prepared a call.
- **Gas notes:** rule-based suggestions, such as simulating before sending, using permit
  instead of a separate approve, a high priority fee, or revert strings that could be custom
  errors.
- **Vulnerability patterns:** `tx.origin`, `delegatecall`, `selfdestruct`, low-level calls
  with value, external calls without a visible reentrancy guard, upgradeable proxies,
  unverified code, unlimited approvals and addresses flagged by the explorer.

## Architecture

The design keeps facts and explanation apart.

1. **Facts (deterministic, no AI).** The explorer and the RPC node provide the transaction,
   receipt, logs and internal calls. Calls, events and reverts are decoded with the ABI
   strategy from the config: verified ABI from the explorer, then ABIs extracted from the
   configured repositories, then standard fragments. The diagnosis rules, the code grounding
   and the gas notes run on top. Everything ends up in one structured record where each fact
   points to numbered sources `S1..Sn`. Whatever could not be established is listed as a gap.
2. **Explanation (LLM).** The model receives only that record and writes the answer,
   citing `[S1]`, `[S2]`, and so on. Its reply is checked: unknown citations, addresses or
   hashes that are not in the facts, token amounts that match no amount in the facts, and
   sentences saying a failed or pending transaction succeeded are flagged next to the answer
   (and trigger one automatic rewrite).

```
hash ─▶ Blockscout + RPC ─▶ decode (explorer ABI → repo ABI → standard) ─▶ facts + sources
                                                                   │
                         diagnosis rules · repo grounding · gas notes · related txs
                                                                   │
                                     triage answers + mode ─▶ LLM ─▶ citation check ─▶ answer
```

The LLM sits behind a small `LLMClient` interface with Ollama, Anthropic and
OpenAI-compatible implementations. More detail is in [docs/architecture.md](docs/architecture.md).

```
config/            one YAML file per network
src/anychain/
  sources/         Blockscout and JSON-RPC clients
  abi/             decoding, ABI resolution, Solidity scanner
  explainer.py     builds the facts
  diagnosis.py     failure categories and playbooks
  grounding.py     code snippets and security notes
  gas.py           gas notes
  triage.py        triage questions
  prompt.py        prompt, modes, answer checks
  assistant.py     orchestration
  llm/             LLM providers
  web/             FastAPI app and the page
  cli.py           command line
tests/             offline tests on recorded responses of real transactions
```

## How to Run

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), git and, for AI
explanations, [Ollama](https://ollama.com).

```bash
git clone https://github.com/FernandoScarabeli/nimbus-anychain.git
cd nimbus-anychain
uv sync
cp .env.example .env
ollama pull qwen3:14b        # about 9 GB; any Ollama model works through LLM_MODEL
```

Web page and API:

```bash
uv run anychain serve        # http://127.0.0.1:8000, API docs at /api/docs
```

Command line:

```bash
uv run anychain explain 0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858
uv run anychain explain <hash> --mode developer --trace
uv run anychain explain <hash> --network config/sepolia.yaml --no-llm
uv run anychain chat <hash> --triage     # questions first, then follow-up questions
```

Tests:

```bash
uv run pytest                # offline, about 5 seconds
```

A local 14B model needs 45 seconds to 2 minutes per answer on a 12 GB GPU. The facts,
diagnosis and sources appear in a few seconds; the page shows them while the model writes.
To use a hosted model instead, set `LLM_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`, or
`LLM_PROVIDER=openai` with `OPENAI_API_KEY` (and `LLM_BASE_URL` for Groq, OpenRouter or
vLLM).

## Configuration

A network is a YAML file in `config/`. Switching networks, including a private one, means
adding a file and selecting it in the page or with `--network`. The code does not change.

```yaml
# config/ethereum.yaml
name: Ethereum Mainnet
chain_id: 1
native_currency:
  symbol: ETH
  decimals: 18

explorer:
  url: https://eth.blockscout.com          # any Blockscout instance (API v2)

rpc:
  url: ${ETHEREUM_RPC_URL:-https://eth.drpc.org}   # read from .env, with a default

# Where ABIs come from, in order. Anything not found degrades to raw data.
abi_strategy: [explorer, repository]

# Repositories pinned to a commit, so every citation points at the code that was read.
repositories:
  - url: https://github.com/Uniswap/v2-periphery
    ref: ed24991304291297c3b4a52818d02f46a17aa9a2
    paths: [contracts]
    contracts:                             # optional: address -> file, for unverified contracts
      "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D": contracts/UniswapV2Router02.sol
  - url: https://github.com/across-protocol/contracts
    ref: 08df779bcedc4a7b867494cb3e6e50ba5c57995c
    paths: [contracts]

http:
  timeout_seconds: 15
  max_retries: 3
```

The file is validated on load. Unknown keys, bad URLs and missing variables are reported
together. The explorer URL must be public (no user:password or query string): it appears in
the page and in citation links, and Blockscout needs no API key. Secrets such as a private RPC
URL with an API key stay in `.env`, and the full URL
never leaves the RPC client: sources, errors, logs, traces and the LLM context only show its
scheme and host (`https://eth-mainnet.g.alchemy.com`, never `/v2/<key>`). Before its first
request the RPC node's `eth_chainId` is compared with `chain_id`; a node on another chain stops
the analysis instead of mixing data from two networks.

Environment variables (`.env.example`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `ANYCHAIN_NETWORK` | `config/ethereum.yaml` | default network |
| `LLM_PROVIDER` | `ollama` | `ollama`, `anthropic` or `openai` |
| `LLM_MODEL` | `qwen3:14b` | model name for the provider |
| `LLM_BASE_URL` | provider default | Ollama host, or an OpenAI-compatible endpoint |
| `LLM_TIMEOUT_SECONDS` | `300` | request timeout for the model |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | | credentials for hosted providers |
| `ETHEREUM_RPC_URL`, `SEPOLIA_RPC_URL`, `OPTIMISM_RPC_URL`, `CELO_RPC_URL` | public nodes | RPC overrides |

## Demo Guide

```bash
scripts/demo.sh              # three transactions on the CLI, then the web page
scripts/demo.sh --no-serve   # CLI only
```

The script installs the dependencies, explains three mainnet transactions (one per mode)
with their traces, and starts the web page. If Ollama is not running it shows the
deterministic reports and says how to enable the explanations.

In the web page, try these Ethereum mainnet hashes:

| Case | Hash | What to look for |
| --- | --- | --- |
| ETH transfer | `0xe0094593d251113ab03820550f48c5136f2ab2fe80ab797cf0071517b9010e0a` | explorer labels that contradict each other, reported as labels |
| USDC transfer | `0x2fc8ba1a6228430fbb22b0162ab029530c1fcd3b9f4616eb737e21f8b05b4113` | the `to` field is the token contract, not the recipient |
| Uniswap swap | `0x43c2058ee95869e7eca1945fc6bd4f44da7fdb999a986d0f1115c02ff0ae4d0b` | ETH wrapped, swapped through a pair, router code quoted |
| Slippage revert | `0xc2a9444d3c9dd924c5c7cbbeae3c666ba243acc2a0021da4afaebbec042db77b` | the `require` line that failed, and the sender's later retries |
| Bridge fill already done | `0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858` | custom error behind a proxy, decoded through the implementation |
| Unverified contract | `0x85bb5b29bba2d2e9cb725d8fc07e77ec0ea0be1a4d103b78251617f09d33b387` | what can and cannot be concluded without an ABI |

The trace panel at the bottom of the page, the CLI flag `--trace`, and `logs/anychain.jsonl`
show every request, repository fetch and model call with its timing. Curated outputs and a
log excerpt are in [docs/examples](docs/examples).

## Example Conversations

Three real conversations with `qwen3:14b` on a laptop GPU, run from the CLI. The answers are
cut for length; the full transcripts, with sources and traces, are in
[docs/examples](docs/examples).

### 1. A bridge fill that someone else completed first (support mode)

```
$ uv run anychain chat 0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858 --mode support
```

> **Why it failed**
> The transaction failed because the relay had already been filled by another party. The
> code in the `SpokePool` contract checks if a relay has already been filled, and if so, it
> reverts the transaction with the `RelayFilled()` error [S6].
>
> **What to do next**
> - Check the status of the action (such as the relay or claim) before retrying.
>   Resubmitting the same transaction will fail again in the same way.
> - If you're using a wallet, consider simulating the transaction with `eth_call` or
>   `eth_estimateGas` before sending it. This can help you avoid spending gas on a transaction
>   that will fail [S1].

**Is it safe to send it again?**

> No, it is not safe to send the same transaction again. The error `RelayFilled()` indicates
> that the action (the relay) had already been completed by someone else before this
> transaction was processed. If you send the same transaction again, it will likely fail once
> more with the same error, and you will lose more gas fees without any benefit [S1][S6].

`[S6]` links to [`SpokePool.sol#L1739`](https://github.com/across-protocol/contracts/blob/08df779bcedc4a7b867494cb3e6e50ba5c57995c/contracts/spoke-pools/SpokePool.sol#L1739),
the line that reverted, found by matching the custom error behind the proxy.

### 2. A swap that hit its slippage limit (developer mode)

```
$ uv run anychain chat 0xc2a9444d3c9dd924c5c7cbbeae3c666ba243acc2a0021da4afaebbec042db77b --mode developer
```

> **Why it failed**
> The failure occurred because the actual output amount calculated by the UniswapV2Router02
> contract was less than the `amountOutMin` parameter specified in the transaction. This is
> enforced by the following line of code in the `swapExactTokensForTokens` function:
>
> ```solidity
> require(amounts[amounts.length - 1] >= amountOutMin, 'UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT');
> ```
>
> **Gas**
> - **Simulate before sending**: Running the same call with `eth_call` or `eth_estimateGas`
>   first would have shown the error before paying gas [S1].
> - **Separate approval transaction**: The sender sent an `approve` transaction right before
>   this call. Using EIP-2612 permit or Permit2 could save gas by combining the approval with
>   the swap in a single transaction [S3].

**Did the sender try again after this failure?**

> Yes, the sender attempted the same swap again shortly after this failure. The transaction
> with hash `0x7d6d00e6…be869` (nonce 1385) was sent 108 seconds after the failed transaction
> and had the same method (`swapExactTokensForTokens`) and target contract
> (`UniswapV2Router02`) [S3].

### 3. A revert inside an unverified contract (auditor mode)

```
$ uv run anychain chat 0x85bb5b29bba2d2e9cb725d8fc07e77ec0ea0be1a4d103b78251617f09d33b387 --mode auditor
```

> **Why it failed**
> The transaction failed because an account lacked the required balance or allowance, but the
> specific account that failed the check is not known. The revert reason explicitly states
> "insufficient balance" [S1]. The sender is one possible account that may have lacked the
> required funds, but without a verified ABI for the implementation contract, we cannot
> confirm which account or parameter triggered the balance check [S1].
>
> **Security review**
> - **Upgradeable proxy**: The target contract is a "TransparentUpgradeableProxy," which
>   means its logic can be upgraded by the admin. This introduces risks if the admin is not
>   trusted or if the upgrade process is not secure [S1].
> - **Unverified implementation**: The implementation contract at
>   `0xf24c4f65041832a4357c5d77c027ff915096ce70` is not verified, so its behavior cannot be
>   reviewed from code [S1].

**Which account did not have enough balance?**

> The facts do not specify which account lacked the required balance. The transaction failed
> with the error "insufficient balance," but without a verified ABI for the implementation
> contract, it is not possible to determine which account or parameter triggered the check
> [S1]. The sender, `0x56d2a7b5952eb9c5d6c7f49297dae81ac981bdd5`, is one possible candidate,
> but this cannot be confirmed from the available data [S1].

The model's first draft blamed the sender for the missing balance. A deterministic check
caught it: when the facts cannot tell whose funds were missing, a sentence that blames a
specific account without hedging triggers one automatic rewrite, logged as `llm_retry` in the
trace. The answer above is the rewrite.

## Limitations

- **Repository grounding is lexical.** Solidity is scanned with a light parser instead of a
  compiler, and nothing proves which bytecode ran at that block. When the executed contract
  has a known name, a same-selector function from another contract is not quoted at all.
  Code matched by selector only (for unnamed contracts), or a revert message found outside the called function, is marked as a *candidate* in
  the page, the sources and the model's context, and the model is told not to present it as
  the line that failed.
- **State checks read the current state.** Without an archive node, balances and allowances
  are read at the latest block, not at the time of the transaction, and are labelled that way.
- **Revert reasons depend on the explorer or an archive/tracing node.** When neither has
  them, the reason is reported as unknown.
- **Security notes are patterns, not an audit.** They point at lines worth reading.
- **Local models are slow and sometimes imprecise.** Answers are checked for citations,
  unknown identifiers and claims the facts cannot support (such as blaming a specific account
  for missing funds), with one automatic rewrite when a check fails. The facts are always shown
  next to the prose, but the wording can vary between runs, and the checks only cover these
  specific mistakes.
- **Related transactions** come from the explorer's address history around the transaction's
  block, so very busy senders may show none. A later call to the same method is called a retry
  only when its decoded arguments match too (deadline and minimum/maximum amounts may differ);
  when the explorer does not return its calldata, the arguments are reported as not compared.
- **Pagination is capped.** Logs and internal calls are read from the explorer for up to 10
  pages. If more exist, the logs are re-read from the RPC receipt, and anything still
  incomplete is listed as a gap.
- **Uint256 values in the API are strings.** Token ids, raw amounts and large decoded
  arguments are serialized as decimal strings so browsers do not round them.
- **Answer checks are narrow.** Amount checks only cover numbers followed by a token symbol
  that appears in the facts; status checks catch explicit success claims in English and
  Portuguese. The facts panel is the reference.
- **The explorer's chain is not verified.** The RPC node's chain id is checked against the
  config; the explorer URL is trusted as configured.
- **State lives in memory.** The server keeps the last 50 analyses; there is no database.

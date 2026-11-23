#!/usr/bin/env bash
# End-to-end demo on Ethereum mainnet: explains a token transfer, a failed swap and a failed
# bridge fill from the command line (one per explanation mode), then starts the web page.
#
#   scripts/demo.sh             # CLI demo, then the web page on http://127.0.0.1:8000
#   scripts/demo.sh --no-serve  # CLI demo only
#   scripts/demo.sh --offline   # no network, explorer, RPC or LLM: replays the recorded
#                               # responses in tests/cassettes (deterministic reports only)
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null; then
  echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi
offline=false
serve=true
for arg in "$@"; do
  case "$arg" in
    --offline) offline=true; serve=false ;;
    --no-serve) serve=false ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if $offline; then
  uv sync --quiet --offline 2>/dev/null || uv sync --quiet
else
  uv sync --quiet
fi
[ -f .env ] || cp .env.example .env

# Resolve the LLM settings exactly as the CLI does (environment first, then .env), so a
# provider chosen only in .env is honoured here too.
llm_setting() {
  uv run --quiet python -c 'import os, sys
from dotenv import load_dotenv
load_dotenv()
print(os.environ.get(sys.argv[1]) or sys.argv[2])' "$1" "$2"
}
provider="$(llm_setting LLM_PROVIDER ollama | tr '[:upper:]' '[:lower:]')"

llm_flag=()
ollama_url="$(llm_setting LLM_BASE_URL http://localhost:11434)"
if $offline; then
  echo "Offline replay: explorer and RPC answers come from tests/cassettes; no LLM is called."
  llm_flag=(--no-llm --replay tests/cassettes)
elif [ "$provider" = "ollama" ] && ! curl -sf "$ollama_url/api/tags" >/dev/null; then
  echo "Ollama is not reachable at $ollama_url; showing the deterministic reports only."
  echo "Start it (ollama serve) and pull the model (ollama pull qwen3:14b) for AI explanations."
  llm_flag=(--no-llm)
fi

explain() {
  local title=$1 hash=$2 mode=$3
  printf '\n\033[1m== %s (mode: %s)\033[0m\n\n' "$title" "$mode"
  uv run anychain explain "$hash" --network config/ethereum.yaml --mode "$mode" --trace \
    ${llm_flag[@]+"${llm_flag[@]}"}
}

explain "USDC transfer" \
  0x2fc8ba1a6228430fbb22b0162ab029530c1fcd3b9f4616eb737e21f8b05b4113 support
explain "Failed swap (slippage)" \
  0xc2a9444d3c9dd924c5c7cbbeae3c666ba243acc2a0021da4afaebbec042db77b developer
explain "Failed bridge fill (custom error behind a proxy)" \
  0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858 auditor

printf '\nEvery request, repository fetch and LLM call is logged in logs/anychain.jsonl\n'

if $serve; then
  printf '\nWeb page on http://127.0.0.1:8000 (Ctrl+C to stop)\n'
  exec uv run anychain serve
fi

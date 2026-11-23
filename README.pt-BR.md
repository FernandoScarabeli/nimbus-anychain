# AnyChain Transaction Assistant

[English](README.md) · **Português**

Cole o hash de uma transação de qualquer rede EVM e receba o que aconteceu, por que ela falhou
(se falhou) e o que fazer em seguida. Cada afirmação aponta para a sua fonte: o explorer, o nó
RPC ou uma linha fixada do código do contrato. Quando falta dado, o assistente diz isso e
informa o que precisaria para continuar.

Esta é a minha solução para o desafio 1.4 do programa CloudWalk Nimbus.

## Visão geral

- **Explica transações:** chamadas, transferências de valor e de tokens (nativas, ERC-20,
  ERC-721, ERC-1155 simples e em lote, valor enviado a um contrato criado), eventos emitidos e
  taxas no ativo em que foram pagas (a moeda de taxa na Celo, a taxa de dados da L1 nas redes
  OP Stack), inclusive quando só o nó RPC está disponível; uma taxa sem alguma parte aparece
  como parcial.
- **Diagnostica falhas:** decodifica mensagens de revert, custom errors e panic codes,
  classifica a falha (slippage, allowance, permissão, ação já processada, falta de gas, ...),
  lista causas prováveis e próximos passos, e lê saldos ou allowances atuais com `eth_call`
  quando eles importam. Motivos conhecidos de bibliotecas muito usadas (OpenZeppelin,
  Uniswap, Across) recebem confiança alta; uma categoria inferida por palavras-chave mantém o
  motivo bruto, confiança média e respeita a negação (`Pausable: not paused` não é "pausado").
- **Fundamenta as respostas no código do contrato:** cita a função chamada e a verificação
  que reverteu a partir do código verificado no explorer do contrato que de fato rodou (a
  implementação, no caso de proxies) e dos repositórios GitHub configurados, fixados num
  commit. O código do repositório só conta como o que rodou quando a função é idêntica ao
  código implantado; caso contrário, ou quando o compilador usado no deploy não atende ao
  `pragma` do arquivo, ele aparece como *candidato*. Notas de segurança baseadas em padrões
  apontam para as linhas.
- **Roda em qualquer rede EVM:** uma rede é um arquivo YAML (explorer, RPC, repositórios,
  estratégia de ABI). Ethereum mainnet, Sepolia, OP Mainnet e Celo já vêm incluídas; a Celo
  foi adicionada só com o arquivo YAML, como prova de que nada específico de rede fica no
  código.
- **Roda localmente:** Ollama com `qwen3:14b` por padrão; Anthropic ou qualquer API compatível
  com OpenAI por variáveis de ambiente. Sem modelo, o relatório determinístico completo
  continua disponível.
- **Interfaces:** uma página web com perguntas de acompanhamento e trace ao vivo, uma API HTTP
  local e uma CLI.

Extras da lista de bônus do desafio:

- **Triagem:** três perguntas curtas antes de concluir (quem você é, do que precisa, quão
  técnica deve ser a resposta).
- **Modos:** `support` (linguagem simples), `developer` (técnico) e `auditor` (revisão de
  segurança).
- **Transações relacionadas:** as transações do remetente logo antes e logo depois, o que
  mostra novas tentativas e os approves que prepararam uma chamada.
- **Notas de gas:** sugestões baseadas em regras, como simular antes de enviar, usar permit em
  vez de um approve separado, priority fee alta ou mensagens de revert que poderiam ser custom
  errors.
- **Padrões de vulnerabilidade:** `tx.origin`, `delegatecall`, `selfdestruct`, chamadas de
  baixo nível com valor, chamadas externas sem proteção visível contra reentrância, proxies
  atualizáveis, código não verificado, aprovações ilimitadas e endereços sinalizados pelo
  explorer.

## Arquitetura

O projeto mantém fatos e explicação separados.

1. **Fatos (determinísticos, sem IA).** O explorer e o nó RPC fornecem a transação, o recibo,
   os logs e as chamadas internas. Chamadas, eventos e reverts são decodificados com a
   estratégia de ABI da config: ABI verificado do explorer, depois ABIs extraídos dos
   repositórios configurados, depois fragmentos padrão. As regras de diagnóstico, o
   grounding no código e as notas de gas rodam por cima. Tudo termina num único registro
   estruturado em que cada fato aponta para fontes numeradas `S1..Sn`. O que não pôde ser
   estabelecido fica listado como lacuna.
2. **Explicação (LLM).** O modelo recebe só esse registro e escreve a resposta citando
   `[S1]`, `[S2]` e assim por diante. A resposta é verificada: citações desconhecidas,
   endereços ou hashes que não estão nos fatos, valores de token que não batem com nenhum
   valor dos fatos e frases dizendo que uma transação falha ou pendente teve sucesso são
   sinalizados ao lado da resposta (e disparam uma reescrita automática).

```
hash ─▶ Blockscout + RPC ─▶ decodificação (ABI do explorer → ABI do repo → padrão) ─▶ fatos + fontes
                                                                   │
                    regras de diagnóstico · grounding no repo · notas de gas · txs relacionadas
                                                                   │
                            respostas da triagem + modo ─▶ LLM ─▶ checagem de citações ─▶ resposta
```

O LLM fica atrás de uma interface pequena, `LLMClient`, com implementações para Ollama,
Anthropic e APIs compatíveis com OpenAI. Mais detalhes em
[docs/architecture.md](docs/architecture.md) (em inglês).

```
config/            um arquivo YAML por rede
src/anychain/
  sources/         clientes do Blockscout e de JSON-RPC
  abi/             decodificação, resolução de ABI, scanner de Solidity
  explainer.py     monta os fatos
  diagnosis.py     categorias de falha e playbooks
  grounding.py     trechos de código e notas de segurança
  gas.py           notas de gas
  triage.py        perguntas da triagem
  prompt.py        prompt, modos, checagem das respostas
  assistant.py     orquestração
  llm/             provedores de LLM
  web/             app FastAPI e a página
  cli.py           linha de comando
tests/             testes offline sobre respostas gravadas de transações reais
```

## Como rodar

Requisitos: Python 3.12+, [uv](https://docs.astral.sh/uv/), git e, para as explicações com
IA, [Ollama](https://ollama.com).

```bash
git clone https://github.com/FernandoScarabeli/nimbus-anychain.git
cd nimbus-anychain
uv sync
cp .env.example .env
ollama pull qwen3:14b        # cerca de 9 GB; qualquer modelo do Ollama funciona via LLM_MODEL
```

Página web e API:

```bash
uv run anychain serve        # http://127.0.0.1:8000, docs da API em /api/docs
```

Linha de comando:

```bash
uv run anychain explain 0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858
uv run anychain explain <hash> --mode developer --trace
uv run anychain explain <hash> --network config/sepolia.yaml --no-llm
uv run anychain chat <hash> --triage     # primeiro as perguntas, depois perguntas livres
```

Testes:

```bash
uv run pytest                # offline, cerca de 5 segundos
```

Um modelo local de 14B leva de 45 segundos a 2 minutos por resposta numa GPU de 12 GB. Os
fatos, o diagnóstico e as fontes aparecem em poucos segundos; a página mostra tudo isso
enquanto o modelo escreve. Para usar um modelo hospedado, defina `LLM_PROVIDER=anthropic` com
`ANTHROPIC_API_KEY`, ou `LLM_PROVIDER=openai` com `OPENAI_API_KEY` (e `LLM_BASE_URL` para
Groq, OpenRouter ou vLLM).

## Configuração

Uma rede é um arquivo YAML em `config/`. Trocar de rede, inclusive para uma rede privada, é
adicionar um arquivo e escolhê-lo na página ou com `--network`. O código não muda.

```yaml
# config/ethereum.yaml
name: Ethereum Mainnet
chain_id: 1
native_currency:
  symbol: ETH
  decimals: 18

explorer:
  url: https://eth.blockscout.com          # qualquer instância Blockscout (API v2)

rpc:
  url: ${ETHEREUM_RPC_URL:-https://eth.drpc.org}   # lido do .env, com um valor padrão

# De onde vêm os ABIs, em ordem. O que não for encontrado aparece como dado bruto.
abi_strategy: [explorer, repository]

# Repositórios fixados num commit, para que cada citação aponte para o código que foi lido.
repositories:
  - url: https://github.com/Uniswap/v2-periphery
    ref: ed24991304291297c3b4a52818d02f46a17aa9a2
    paths: [contracts]
    contracts:                             # opcional: endereço -> arquivo, para contratos não verificados
      "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D": contracts/UniswapV2Router02.sol
  - url: https://github.com/across-protocol/contracts
    ref: 08df779bcedc4a7b867494cb3e6e50ba5c57995c
    paths: [contracts]

http:
  timeout_seconds: 15
  max_retries: 3
```

O arquivo é validado ao carregar. Chaves desconhecidas, URLs inválidas e variáveis ausentes
são reportadas de uma vez. A URL do explorer precisa ser pública (sem usuário:senha nem query
string): ela aparece na página e nos links de citação, e o Blockscout não precisa de chave.
Segredos, como uma URL de RPC privada com chave de API, ficam no
`.env`, e a URL completa nunca sai do cliente RPC: fontes, erros, logs, traces e o contexto do
LLM mostram só o esquema e o host (`https://eth-mainnet.g.alchemy.com`, nunca `/v2/<chave>`).
Antes da primeira requisição, o `eth_chainId` do nó RPC é comparado com o `chain_id`; um nó de
outra rede interrompe a análise em vez de misturar dados de duas redes.

Variáveis de ambiente (`.env.example`):

| Variável | Padrão | Para que serve |
| --- | --- | --- |
| `ANYCHAIN_NETWORK` | `config/ethereum.yaml` | rede padrão |
| `LLM_PROVIDER` | `ollama` | `ollama`, `anthropic` ou `openai` |
| `LLM_MODEL` | `qwen3:14b` | nome do modelo no provedor |
| `LLM_BASE_URL` | padrão do provedor | host do Ollama, ou um endpoint compatível com OpenAI |
| `LLM_TIMEOUT_SECONDS` | `300` | timeout das chamadas ao modelo |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | | credenciais dos provedores hospedados |
| `ETHEREUM_RPC_URL`, `SEPOLIA_RPC_URL`, `OPTIMISM_RPC_URL`, `CELO_RPC_URL` | nós públicos | RPCs alternativos |

## Guia da demo

```bash
scripts/demo.sh              # três transações na CLI, depois a página web
scripts/demo.sh --no-serve   # só a CLI
scripts/demo.sh --offline    # sem rede nenhuma: reproduz as respostas gravadas
```

O script instala as dependências, explica três transações da mainnet (uma por modo) com seus
traces e sobe a página web. Se o Ollama não estiver rodando, ele mostra os relatórios
determinísticos e diz como ativar as explicações. O `--offline` não precisa de explorer, nó
RPC, repositório nem modelo: ele reproduz as respostas gravadas em `tests/cassettes` (as
mesmas dos testes) e mostra os relatórios determinísticos, então o fluxo básico pode ser
conferido em qualquer máquina. Vale para qualquer transação gravada:
`uv run anychain explain <hash> --replay tests/cassettes --no-llm`.

Na página web, experimente estes hashes da Ethereum mainnet:

| Caso | Hash | O que observar |
| --- | --- | --- |
| Envio de ETH | `0xe0094593d251113ab03820550f48c5136f2ab2fe80ab797cf0071517b9010e0a` | rótulos do explorer que se contradizem, apresentados como rótulos |
| Envio de USDC | `0x2fc8ba1a6228430fbb22b0162ab029530c1fcd3b9f4616eb737e21f8b05b4113` | o campo `to` é o contrato do token, não o destinatário |
| Swap na Uniswap | `0x43c2058ee95869e7eca1945fc6bd4f44da7fdb999a986d0f1115c02ff0ae4d0b` | ETH embrulhado, trocado num par, código do router citado |
| Revert por slippage | `0xc2a9444d3c9dd924c5c7cbbeae3c666ba243acc2a0021da4afaebbec042db77b` | a linha do `require` que falhou e as novas tentativas do remetente |
| Bridge já preenchida | `0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858` | custom error atrás de um proxy, decodificado pela implementação |
| Contrato não verificado | `0x85bb5b29bba2d2e9cb725d8fc07e77ec0ea0be1a4d103b78251617f09d33b387` | o que dá e o que não dá para concluir sem ABI |

O painel de trace no fim da página, a flag `--trace` da CLI e o arquivo `logs/anychain.jsonl`
mostram cada requisição, fetch de repositório e chamada ao modelo, com o tempo de cada um.
Saídas selecionadas e um trecho de log estão em [docs/examples](docs/examples).

## Conversas de exemplo

Três conversas reais com o `qwen3:14b` numa GPU de notebook, rodadas pela CLI. As respostas
foram cortadas para caber aqui e estão no idioma original (inglês); as transcrições completas,
com fontes e traces, estão em [docs/examples](docs/examples). A página web também responde em
português pelo seletor EN/PT.

### 1. Uma bridge que já tinha sido preenchida (modo support)

```
$ uv run anychain chat 0xb89f251566ba6216f219d301ad9d88d329c6f98cbedfbc8c2851aa96e558f858 --network config/ethereum.yaml --mode support
```

> **Why it failed**
> The error `RelayFilled()` indicates that the relay had already been completed [S1]. This can
> happen if the same action was executed earlier by the same sender or by a different account
> [S1]. The transaction was rejected by the blockchain to prevent duplicate actions [S1].
>
> **What to do next**
> - Check the status of the action (such as an order or relay) before resubmitting the
>   transaction [S1]. Resubmitting the same transaction will fail again for the same reason
>   [S1].
> - Only the gas fee was spent in this transaction, so no funds were lost [S1].
>
> **What is not known**
> - The exact reason why the relay was already filled (whether it was done by the same sender
>   or a different account) is not specified in the transaction data [S1].

**Is it safe to send it again?**

> No, it is not safe to send the same transaction again [S1]. The error `RelayFilled()` means
> the action had already been completed, and resubmitting it will fail again for the same
> reason [S1]. Sending it again would only result in paying more gas fees without any benefit
> [S1].

O revert só diz que o relay já foi preenchido, não por quem, então a resposta não culpa
ninguém. O primeiro rascunho falhou nas checagens e foi reescrito (o passo `llm_retry` no
trace).

### 2. Um swap que bateu no limite de slippage (modo developer)

```
$ uv run anychain chat 0xc2a9444d3c9dd924c5c7cbbeae3c666ba243acc2a0021da4afaebbec042db77b --network config/ethereum.yaml --mode developer
```

> **Why it failed**
> The transaction failed with the error message `"UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT"`
> [S1], which is triggered when the actual output amount is less than the minimum required
> (`amountOutMin`) [S2].
>
> **Gas**
> - **Simulate before sending**: Running the same call with `eth_call` or `eth_estimateGas`
>   first would have shown the error before paying gas [S1].
> - **Separate approval transaction**: The sender sent an `approve` transaction right before
>   this call. Using EIP-2612 permit or Permit2 could save gas by combining the approval with
>   the swap [S3].
>
> Sources: [S2] Verified source and ABI of UniswapV2Router02 (the explorer page of
> `0xd9e1…8b9f`)
> ! The answer states amounts that are not in the facts: 50,000 ETH.

**Did the sender retry it later?**

> Yes, the sender attempted to retry the transaction later. There is a subsequent transaction
> with the same method (`swapExactTokensForTokens`) and the same arguments, except for
> `amountOutMin` and `deadline`, which were adjusted [S3].

O router neste endereço é o fork da SushiSwap do `UniswapV2Router02`, compilado com
Solidity 0.6.12, então o `require` é citado do código verificado no explorer, não do commit da
Uniswap na config (que exige 0.6.6). A linha com `!` é a checagem da resposta funcionando: o
modelo chamou o `amountIn` bruto de "50,000 ETH", o que não está nos fatos, e o aviso aparece
junto da resposta.

### 3. Um revert dentro de um contrato não verificado (modo auditor)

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

O primeiro rascunho do modelo culpava o remetente pelo saldo que faltou. Uma checagem
determinística pegou isso: quando os fatos não dizem de quem era o saldo que faltou, uma frase
que culpa uma conta específica sem ressalva dispara uma reescrita automática, registrada como
`llm_retry` no trace. A resposta acima é a reescrita.

## Limitações

- **O grounding compara código-fonte, não bytecode.** O Solidity é lido com um parser leve.
  A referência do "código que rodou" é o código verificado no explorer do contrato executado,
  no momento da análise (num proxy atualizável, a implementação de hoje, que pode diferir da
  que estava ativa naquele bloco). O código do repositório só é confirmado quando a função é
  idêntica a ele, token por token; qualquer outro caso (sem código verificado, corpo
  diferente, compilador fora do `pragma`, só o seletor bate, revert achado por texto em outro
  lugar) vira *candidato* na página, nas fontes e no contexto do modelo, e o modelo é
  instruído a não apresentá-lo como a linha que falhou. Um revert é ligado a uma linha quando
  está dentro da função chamada, ou quando é o único lugar do código implantado que dispara
  aquele erro.
- **As checagens de estado leem o estado atual.** Sem um nó archive, saldos e allowances são
  lidos no bloco mais recente, não no momento da transação, e aparecem identificados assim.
- **O motivo do revert depende do explorer ou de um nó archive/com tracing.** Quando nenhum
  dos dois tem o motivo, ele é informado como desconhecido.
- **Notas de segurança são padrões, não auditoria.** Elas apontam linhas que vale a pena ler.
- **Modelos locais são lentos e às vezes imprecisos.** Toda resposta é conferida com os
  fatos: ids de fontes, endereços e hashes, valores por token, todos os outros números (gas,
  taxas, nonces, blocos), o status, quem não tinha saldo e quem concluiu uma ação antes, e
  frases factuais que não citam nada. Uma checagem que falha gera uma reescrita automática; o
  que continuar falhando aparece embaixo da resposta, e frases sem fonte ficam sublinhadas na
  página. Os campos críticos (status, valor, taxa, diagnóstico) sempre aparecem a partir dos
  fatos, fora do texto. Uma citação mostra de onde a afirmação deveria vir, não que a redação
  está certa.
- **Transações relacionadas** vêm do histórico do endereço no explorer em torno do bloco da
  transação, então remetentes muito movimentados podem não mostrar nenhuma. Uma chamada
  posterior ao mesmo método só é tratada como nova tentativa quando os argumentos decodificados
  também batem (prazo e valores mínimo/máximo podem mudar); quando o explorer não devolve o
  calldata, os argumentos aparecem como não comparados.
- **A paginação tem limite.** Logs e chamadas internas são lidos do explorer em até 10
  páginas. Se houver mais, os logs são relidos do recibo via RPC, e o que continuar incompleto
  aparece como lacuna.
- **Valores uint256 na API são strings.** IDs de token, valores brutos e argumentos grandes
  são serializados como texto decimal para o navegador não arredondá-los.
- **As checagens da resposta são baseadas em padrões.** Números abaixo de 100 e percentuais
  não são conferidos (costumam ser contados ou escritos por extenso, não copiados); as
  checagens de status e de autoria pegam afirmações explícitas em inglês e português. O painel
  de fatos é a referência.
- **Taxas em outros rollups.** No fallback via RPC, a taxa de dados da L1 que os recibos da
  OP Stack informam é somada; partes da taxa que o recibo não traz (taxa de operador da OP
  Stack, esquemas de outros rollups) deixam a taxa *parcial*, com uma lacuna dizendo isso. A
  taxa do explorer é usada sempre que ele está disponível.
- **A rede do explorer não é verificada.** O chain id do nó RPC é conferido com a config; a
  URL do explorer é usada como configurada.
- **O estado fica em memória.** O servidor guarda as últimas 50 análises; não há banco de
  dados.

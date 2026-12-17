# selfheal — scraper distribuído que conserta os próprios seletores

[![ci](https://github.com/matheuspperes/selfheal/actions/workflows/ci.yml/badge.svg)](https://github.com/SEU_USUARIO/selfheal/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12-3776ab?logo=python&logoColor=white)
![go](https://img.shields.io/badge/go-1.22%2B-00add8?logo=go&logoColor=white)
![terraform](https://img.shields.io/badge/IaC-terraform-844fba?logo=terraform&logoColor=white)
![custo](https://img.shields.io/badge/custo-R%24%200-2ea44f)

> Troque `SEU_USUARIO` pelo seu usuário do GitHub para ativar o badge de CI.

![demo](docs/demo.gif)

*(O GIF é gerado por `make demo-record`; veja [docs/demo.tape](docs/demo.tape).)*

## O problema

Scrapers quebram em silêncio: o site muda uma classe CSS e a coleta de dados para até alguém perceber e corrigir o
seletor na mão. Chamar um LLM a cada página resolveria, mas seria caro, lento e não determinístico.

## A solução

O **selfheal** trata o LLM como **último recurso**, e não como parte do caminho normal:

1. O worker extrai com o seletor em cache. Se falha, o seletor vira `SUSPECT`; uma segunda falha, confirmada por novo
   fetch, o marca como `BROKEN` (evita falso positivo).
2. O DOM é **podado** (≈ 97,8% menos tokens no layout v2 do demo) e um agente LangGraph propõe um seletor.
3. A proposta é **validada de forma determinística no DOM completo** (1 match, visível, tipo correto). O LLM sugere, o
   código decide.
4. O seletor é promovido por transação (`V(n+1) ACTIVE`, antigo `RETIRED`) com *fingerprint* do layout. O próximo job
   reutiliza o seletor **sem chamar IA**; só um worker chama o LLM por quebra (*single-flight*).

```mermaid
flowchart LR
    CLI["CLI Go"] -->|HTTPS + x-api-key| FURL["Lambda Function URL"]
    FURL --> SQS[["SQS + DLQ"]]
    FURL --> JOBS[("DynamoDB jobs")]
    SQS --> W["Worker Python<br/>(lease · healing)"]
    W <--> JOBS
    W <--> SEL[("DynamoDB selectors<br/>versões + fingerprint")]
    W --> SITE["Site alvo"]
    W --> LLM["LLMProvider<br/>Gemini · Groq"]
```

Diagramas completos (sequência do healing e máquinas de estado do job e do seletor): [docs/architecture.md](docs/architecture.md).

## Quickstart (3 comandos)

Pré-requisitos: Docker, Terraform ≥ 1.6, Python 3.12+, Go 1.22+. No Windows, use WSL2 ([docs/WINDOWS.md](docs/WINDOWS.md)).

```bash
cp .env.example .env && make install-dev      # 1) dependências
make demo-offline                              # 2) demo completa, sem chave e sem rede (LLM_PROVIDER=replay)
make demo                                      # 3) a mesma demo com LLM real (LLM_PROVIDER + chave no .env)
```

A demo sobe LocalStack, aplica o Terraform, semeia os seletores v1 e roda o **mesmo job três vezes**:

| # | Situação | Resultado esperado |
|---|---|---|
| 1 | layout v1 | `SUCCEEDED` |
| 2 | o site muda para o layout v2 | `HEALED` (`SELECTOR_BROKEN → DOM_PRUNED → HEAL_ATTEMPT → HEAL_VALIDATED → SELECTOR_PROMOTED`) |
| 3 | mesmo layout v2 | `SUCCEEDED` com `CACHE_HIT` e **nenhum** `HEAL_ATTEMPT` |

O script falha (exit ≠ 0) se qualquer estado ou evento esperado não aparecer, e imprime `selfheal metrics` no fim.
> `--offline` usa respostas **gravadas** (não é IA): prova o fluxo, não a qualidade de um modelo. Métricas de tokens e
> latência só valem com `make demo` (LLM real).

## Métricas medidas

Só entram aqui números que eu medi. As linhas marcadas com ⏳ dependem do LLM real e da sua máquina: rode `make demo` e
preencha antes de publicar.

| Métrica | Valor | Como foi medido |
|---|---|---|
| Redução de tokens do DOM (layout v2, 3 páginas) | **97,8%** (≈ 10,6 mil → ≈ 240 tokens, estimativa `chars/4`) | `make bench-pruning` |
| Redução agregada (6 páginas, v1 + v2) | **96,8%** (v1 ≈ 41%: páginas minúsculas) | `make bench-pruning` |
| Testes do worker | **501** passando, cobertura **95%** | `make test-worker` |
| Testes da Lambda / contratos / demo-target | **55** (98%) · **76** · **15** | `make test` |
| Testes da CLI Go | **111** (cobertura 85–98% por pacote) | `make cli-test` |
| MTTR do healing (quebra → promoção) | ⏳ `selfheal metrics` → `selector_healing.mttr_seconds` | `make demo` |
| Tokens de LLM por promoção | ⏳ `tokens.llm_per_promotion` | `make demo` |
| Taxa de sucesso do healing / `ai_avoided_ratio` | ⏳ `selector_healing.success_rate` / `ai_avoided_ratio` | `make demo` |
| Duração total da demo | ⏳ meta < 2 min (a 1ª execução baixa imagens) | `scripts/demo.sh` imprime o tempo |

Fórmulas e definições: [docs/metrics.md](docs/metrics.md).

## Decisões de projeto

| Decisão | Por quê | ADR |
|---|---|---|
| Worker **fora** da Lambda | Chromium, long polling e rate limit de LLM não cabem em 15 min / cold start | [0001](docs/adr/0001-worker-fora-da-lambda.md) |
| Idempotência em duas camadas | at-least-once exige tolerar duplicatas | [0002](docs/adr/0002-idempotencia-em-duas-camadas.md) |
| Lease com *fencing* + confirmação de quebra | evita dois workers no mesmo job e falsos positivos | [0003](docs/adr/0003-worker-lease-fencing-e-confirmacao-de-quebra.md) |
| Healing: poda, validação, single-flight | a IA propõe, o código valida; uma chamada por quebra | [0004](docs/adr/0004-healing-poda-validacao-single-flight.md) |
| SQS Standard + DLQ | simples, barato e free tier; vs FIFO/SNS/Kinesis/Step Functions | [0005](docs/adr/0005-sqs-vs-alternativas.md) |
| Cache de seletores com fingerprint | reutilizar curas sem confiar às cegas | [0006](docs/adr/0006-cache-de-seletores-com-fingerprint.md) |
| Poda de DOM | tokens, cota e risco de injeção | [0007](docs/adr/0007-poda-de-dom.md) |
| `LLMProvider` abstrato | os free tiers mudam; trocar é configuração | [0008](docs/adr/0008-llm-provider-abstrato.md) |
| CLI Go com polling | observabilidade sem servidor de streaming | [0009](docs/adr/0009-cli-go-polling-e-observabilidade.md) |

Custo: [docs/cost.md](docs/cost.md) explica por que é R$ 0 e como não sair do free tier (inclui o aviso de que o DynamoDB
*on-demand* não é Always Free). Referência de API, worker e CLI: [docs/guia-de-uso.md](docs/guia-de-uso.md).

## O que eu faria em produção

- **Worker em ECS/Fargate** (Spot) com *autoscaling* por profundidade da fila, em vez de rodar na máquina local.
- **Step Functions** para orquestrar jobs longos e *sagas* (extração → healing → revisão humana) com retries declarativos.
- **OpenTelemetry**: *traces* distribuídos (hoje o `trace_id` já atravessa API, fila e worker) e métricas em Prometheus/CloudWatch EMF, no lugar do `Scan` do `/metrics/summary`.
- **Guardrails de healing**: limite de custo por domínio/dia, *canary* do seletor novo em uma fração do tráfego, detecção de *drift* semântico (ex.: preço que passa a vir de outro elemento) e aprovação humana para campos críticos.
- **Avaliação offline do agente**: corpus versionado de pares (HTML antes/depois, campo esperado) rodando em CI para medir taxa de acerto, tokens e latência por modelo e por versão de prompt.
- **Segurança**: Function URL atrás de API Gateway/WAF com cotas por chave, segredos no Secrets Manager e DOM tratado como entrada não confiável (já há delimitadores com *nonce*).
- **DynamoDB**: TTL nos eventos, agregados incrementais (Streams) e `PROVISIONED` com *autoscaling*.

## Desenvolvimento

```bash
make test        # contratos, Lambda, worker, demo-target, CLI
make lint        # ruff, mypy --strict, go vet, golangci-lint
make integration # ponta a ponta em LocalStack
```

A CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) roda ruff + mypy + pytest, `go vet` + golangci-lint + `go test -race`,
`terraform fmt/validate`, build das imagens Docker e publica os binários da CLI como artefato.

# selfheal — scraper distribuído e auto-reparável

Motor de scraping orientado a eventos que **se conserta sozinho** quando o layout da página muda: o worker detecta o
seletor quebrado, poda o DOM, aciona um agente (LangGraph) que propõe um novo seletor, valida de forma determinística
e promove o resultado ao cache. Custo-alvo: **R$ 0** (AWS Always Free + LocalStack + LLM gratuito).

> **Estado:** Sprint 2 de 4 concluída — contratos, IaC, API de ingestão, alvo de demonstração e **worker resiliente (sem IA)**.
> Agente de healing (Sprint 3) e CLI Go (Sprint 4) ainda não existem: seletor quebrado hoje termina em `FAILED/SELECTOR_BROKEN`.

```
CLI (Go) ──HTTPS+x-api-key──▶ Lambda Function URL ──▶ SQS (+DLQ) ──▶ Worker (Sprint 2/3)
                                   │                                     │
                                   └────────────▶ DynamoDB ◀─────────────┘
                                                  jobs / selectors      ──▶ demo-target (FastAPI v1/v2)
```

## Estrutura

```
packages/contracts/   schemas JSON (gerados), modelos Pydantic, structs Go, exemplos válidos/inválidos
services/ingest_lambda/   API (POST /jobs, GET /jobs/{id}[/events], GET /metrics/summary, GET /healthz)
services/demo_target/     loja fictícia com layout v1/v2, /admin/layout e /admin/chaos
services/worker/          consumidor SQS: máquina de estados, fetcher, extrator, cache de seletores, eventos
infra/terraform/          modules/{queue,storage,ingest_lambda,observability} + envs/{localstack,aws}
docs/adr/                 decisões de arquitetura
```

## Quickstart (LocalStack, custo zero)

Pré-requisitos: Docker, Terraform ≥ 1.6, Python 3.12+, Go 1.22+.
**Windows:** siga [docs/WINDOWS.md](docs/WINDOWS.md) (WSL2 + `make`, ou PowerShell nativo com `.\tasks.ps1 <tarefa>`).

```bash
cp .env.example .env
make install-dev            # dependências Python (dev)
make up                     # LocalStack + demo-target
make tf-local-init
make tf-local-apply         # empacota a Lambda e provisiona SQS/DLQ/DynamoDB/SSM/Lambda; imprime SELFHEAL_API_URL
```

Testando a API:

```bash
export API=$(terraform -chdir=infra/terraform/envs/localstack output -raw function_url)   # ...sem barra final
export KEY=selfheal-local-dev-key

curl -s "$API/healthz"
curl -s -X POST "$API/jobs" -H "x-api-key: $KEY" -H 'content-type: application/json' -d '{
  "schema_version":"1.0",
  "idempotency_key":"demo-product-1-0000001",
  "target":{"url":"http://demo-target:8080/product/1","domain":"demo-target","page_type":"product_detail","render_mode":"http"},
  "extraction_spec":{"fields":[{"name":"title","type":"string"},{"name":"price","type":"decimal"}]}
}'                                                                # 202; repetir => 200 com o mesmo job_id
curl -s "$API/jobs/<job_id>" -H "x-api-key: $KEY"
curl -s "$API/jobs/<job_id>/events" -H "x-api-key: $KEY"
curl -s "$API/metrics/summary" -H "x-api-key: $KEY"
```

Alternando o layout do alvo (provoca a quebra de seletores):

```bash
curl -s -X POST localhost:8080/admin/layout -H 'content-type: application/json' -d '{"version":"v2"}'
curl -s -X POST localhost:8080/admin/chaos  -H 'content-type: application/json' -d '{"enabled":true,"every_n":3}'  # 503 a cada 3 requisições
```

## Worker (Sprint 2)

```bash
make tf-local-apply         # cria fila, DLQ e tabelas (se ainda não existirem)
make seed                   # semeia os seletores v1 do demo-target (idempotente)
make worker-up              # sobe o worker no compose;  make worker-logs  mostra os logs JSON
```

Depois envie um job pela API (veja acima) com `"domain":"demo-target"`, `"page_type":"product_detail"` e os campos
`title` (string), `price` (decimal) e `in_stock` (boolean, opcional). Com o layout v2 ativo o job termina em
`FAILED` com `error.code = SELECTOR_BROKEN`; para reabilitar, volte ao v1 e rode `make seed` de novo (cria a próxima versão do seletor).
Parar com `make worker-down` envia SIGTERM: o worker termina os jobs em andamento (até 30 s) antes de sair.

Configuração por variáveis de ambiente (veja `services/worker/src/worker/config.py`): `JOBS_TABLE`, `SELECTORS_TABLE`,
`QUEUE_URL`, `DLQ_URL`, `MAX_CONCURRENCY`, `BACKOFF_BASE_SECONDS`, `LEASE_SECONDS`, `USER_AGENT`, ...

## CLI (`cli/`, Go)

```bash
make cli-build                      # 1ª vez roda `go mod tidy` e gera cli/go.sum (faça commit dele); binário em cli/dist/
export SELFHEAL_API_URL=...  SELFHEAL_API_KEY=...      # ou ~/.config/selfheal/config.yaml (api_url, api_key)
selfheal demo switch-layout v1                         # demo-target (SELFHEAL_DEMO_URL, padrão http://localhost:8080)
selfheal run --url http://demo-target:8080/product/1 --page-type product_detail \
             --field title:string --field price:decimal --wait
selfheal demo switch-layout v2 && selfheal run ... --wait   # HEALED
selfheal watch <job_id>             # timeline ao vivo + painel "seletor antigo → novo / tokens economizados"
selfheal logs <job_id> -f | status <job_id> | metrics [--json] | config | version
```

Precedência de configuração: **flags > env > arquivo**. A chave é mascarada em `config` e redigida de qualquer erro.
Sem TTY (CI/pipe) `watch`, `metrics` e `status` caem para saída plana; `--json` está disponível; `NO_COLOR` é respeitado.
Códigos de saída: `0` ok · `1` erro · `2` uso/config inválidos · `3` job `FAILED` · `4` `--wait` estourou o tempo.
Testes: `make cli-test` (httptest + teatest, `-race`) · lint: `make cli-lint` · binários: `make cli-build-all`.

## Healing agêntico (Sprint 3)

Quando o seletor de um campo quebra (confirmado por duas extrações), o worker poda o DOM (`prune_dom`), pede ao LLM
uma proposta, **valida de forma determinística** no DOM completo e só então promove (nova versão `ACTIVE`, `source=llm`).
O job termina `HEALED` (`result.healed_fields`); se o grafo esgota as tentativas, termina `FAILED/HEAL_EXHAUSTED` e a
mensagem é copiada para a DLQ. O 2º job com o mesmo layout (mesmo fingerprint) usa o seletor curado: **sem chamada de IA**.
Eventos: `DOM_PRUNED`, `HEAL_ATTEMPT`, `HEAL_VALIDATED`, `SELECTOR_PROMOTED` (+ `CACHE_HIT reason=healed_by_peer`, `HEAL_DEDUPED`).

```bash
make bench-pruning     # redução de tokens da poda (meta ≥ 85%)
make test-live-llm     # opt-in: cura v1→v2 com o LLM real (exige LLM_PROVIDER + chave no .env)
curl -H "x-api-key: $SELFHEAL_API_KEY" "$SELFHEAL_API_URL/metrics/summary"   # URL da Function URL (terraform output)
```

Métricas (`/metrics/summary`, fórmulas em [docs/metrics.md](docs/metrics.md)): MTTR médio/p95, % de redução de tokens,
cache hit rate, taxa de sucesso do healing e tokens totais.

Configuração (no `.env`, nunca no código): `LLM_PROVIDER=gemini|groq`, `GEMINI_API_KEY`/`GROQ_API_KEY`, e opcionais
`LLM_MODEL`, `LLM_RPM`, `LLM_TPM` (veja `.env.example`). Decisões em [ADR 0004](docs/adr/0004-healing-poda-validacao-single-flight.md).

## Qualidade

```bash
make test       # contratos (+drift), Lambda e worker (moto, cobertura >= 85%), demo-target, contratos Go
make lint       # ruff, mypy --strict (Lambda e worker), go vet
make test-integration             # worker ponta a ponta SEM Docker (moto + demo-target em thread): cenários a–h
make integration                  # COMANDO ÚNICO em LocalStack: sobe o compose, aplica o Terraform e roda os cenários
make test-worker-browser          # Chromium real (precisa de `playwright install chromium`)
make tf-validate
make schemas    # regenera os JSON Schemas depois de mudar os modelos Pydantic
```

## Contrato da API

| Rota | Auth | Sucesso | Erros |
|---|---|---|---|
| `GET /healthz` | não | 200 | — |
| `POST /jobs` | `x-api-key` | **202** novo · **200** repetição idempotente | 400 JSON inválido · 401 · 409 chave reutilizada com outro payload · 413 · **422** lista de erros · 500 |
| `GET /jobs/{id}` | `x-api-key` | 200 | 401 · 404 |
| `GET /jobs/{id}/events?limit=&after=` | `x-api-key` | 200 + `next_after` (cursor p/ `--follow`) | 400 · 401 · 404 |
| `GET /metrics/summary` | `x-api-key` | 200 (MTTR, redução de tokens, cache hit) | 401 |

Erro padrão: `{"error":{"code","message","trace_id"[,"details":[{"loc","msg","type"}]]}}`; o `x-trace-id` vai também no header.

## Custo e segurança — o que vale saber

- **Always Free:** SQS (1 M req/mês), Lambda (1 M req/mês), DynamoDB (25 GB + 25 RCU/WCU provisionados), CloudWatch (10 alarmes,
  5 GB de logs). Contas AWS criadas recentemente podem estar no *Free Plan* com créditos e prazo: confira a sua.
- **DynamoDB `PAY_PER_REQUEST` não entra na cota de capacidade do Always Free** (centavos nesta escala). Para ficar
  estritamente no gratuito: `dynamodb_billing_mode = "PROVISIONED"` (5/5 por tabela).
- A Function URL é pública por definição (`auth_type NONE`); a barreira é a `x-api-key` (tempo constante, no SSM). Use
  `lambda_reserved_concurrency` para limitar abuso, e o AWS Budget (US$ 1) alerta por e-mail.
- `terraform.tfstate` do ambiente `aws` contém a API key gerada: não commite.
- LocalStack: a imagem está pinada em `3.8.1`; imagens mais novas podem exigir `LOCALSTACK_AUTH_TOKEN`.

Decisões: [ADR 0001](docs/adr/0001-worker-fora-da-lambda.md) · [ADR 0002](docs/adr/0002-idempotencia-em-duas-camadas.md) · [ADR 0003](docs/adr/0003-worker-lease-fencing-e-confirmacao-de-quebra.md) · [ADR 0004](docs/adr/0004-healing-poda-validacao-single-flight.md)

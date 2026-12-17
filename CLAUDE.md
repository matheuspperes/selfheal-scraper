# CLAUDE.md — selfheal

Monorepo de scraping **auto-reparável** (self-healing), custo R$ 0 (AWS Always Free / LocalStack).
Portfólio: quando o layout do site muda e o seletor quebra, o worker pede a um LLM um novo seletor,
valida de forma determinística no DOM completo e promove o seletor com segurança.

Idioma: respostas ao usuário em **português (pt-BR)**; docs (`docs/`, ADRs) e README em **inglês**.
Ambiente do usuário: Windows + **WSL2/Ubuntu**, projeto em `~/dev/selfheal`. Tudo roda no WSL.

## Regras obrigatórias (valem para qualquer mudança)

- Clean Code; tipagem estrita (`mypy --strict` no Python, `go vet` no Go).
- Erros de domínio explícitos (tipos próprios), nada de `except Exception` mudo.
- Logs estruturados em JSON, sempre com `trace_id`.
- Nenhum segredo no código (`.env` fora do git; SSM em AWS). Menor privilégio no IAM.
- Idempotência em tudo que é reentrega (SQS é at-least-once).
- Testes automatizados para toda mudança; não reduzir cobertura (worker ~95%).
- Ao entregar: arquivos COMPLETOS (sem `...`), caminho de cada arquivo, comandos de validação e checklist de critérios de aceite.
- Seja econômico: mudanças mínimas e focadas; não reformatar código que não foi pedido.

## Arquitetura

```
CLI (Go) ──HTTP──▶ Lambda Function URL (ingest, Python 3.12)
                      │ grava jobs (DynamoDB) + enfileira (SQS)
                      ▼
                  SQS (+DLQ, maxReceiveCount=3)
                      ▼
                  Worker Python 3.12 ──▶ demo-target (FastAPI, layouts v1/v2)
                      │  extrai com seletores do DynamoDB `selectors`
                      │  falhou? ▶ grafo LangGraph de healing ▶ LLMProvider
                      ▼
                  DynamoDB (jobs, selectors) + CloudWatch Logs
```

Estrutura:

```
packages/contracts/{schemas,python,go}   contratos (JSON Schema → Pydantic v2 + structs Go), chaves Dynamo, métricas
services/ingest_lambda                   API (POST /jobs, GET /jobs/{id}, /events, /metrics/summary)
services/worker                          consumer SQS, processor, healing (LangGraph), llm providers, observability
services/demo_target                     FastAPI com layout v1/v2 (simula mudança de site)
cli                                      Cobra + Bubbletea + Lipgloss
infra/terraform/{modules,envs/{localstack,aws}}
docs/{architecture,cost,metrics,guia-de-uso,linkedin}.md  +  docs/adr/0001..0009
scripts/ (demo.sh, record_demo.sh)   docker-compose.yml   Makefile   tasks.ps1   .github/workflows
```

### Contratos (schema_version "1.0")
`JobRequest`, `JobMessage` (job_id ULID, trace_id, attempt_hint), `JobRecord`
(status `QUEUED|RUNNING|SUCCEEDED|HEALED|FAILED`, `version` para lock otimista), `JobEvent`,
`SelectorRecord` (status `ACTIVE|SUSPECT|BROKEN|RETIRED`, fingerprint, confidence, contadores).

DynamoDB:
- `jobs`: PK=`JOB#<id>`, SK=`META` | `EVT#<ts>#<seq>`; idempotência em item `IDEM#<key>` (SK=META).
- `selectors`: PK=`SEL#<domain>#<page_type>`, SK=`FIELD#<name>#V<6 dígitos>`.

## O que já está implementado

- **Sprints 1–4 completas**: contracts, infra Terraform (localstack + aws), Lambda de ingestão, demo-target, worker completo, healing, CLI Go, docker-compose, demo, CI, docs, README EN/PT, material de LinkedIn.
- **Ingest Lambda**: núcleo puro `IngestService` + adaptador fino da Function URL; `x-api-key` com `hmac.compare_digest`; idempotência em 2 camadas (item IDEM# + hash do pedido numa transação; compensação se o SQS falhar); métricas calculadas dos eventos (`selfheal_contracts.metrics.summarize`).
- **Worker**: long polling SQS; lease com fencing (`attempts`) + heartbeat; `Action` enum (ACK/RETRY/DEAD_LETTER/POISON/DLQ/ABANDON); ciclo de vida de seletor em dois strikes (ACTIVE→SUSPECT→BROKEN); cache de seletor com fingerprint.
- **Healing (LangGraph)**: `load_context → prune_dom → propose_selector → validate_selector → promote | retry | fail_terminal`; lock single-flight no DynamoDB; promoção via `TransactWriteItems`; validador determinístico no DOM completo; prompt com nonce (anti prompt-injection).
- **LLM**: interface `LLMProvider` — Gemini Flash, Groq e `replay` (offline, determinístico, só conhece o layout v2; NÃO é IA; `LLM_PROVIDER=replay`).
- **Demo**: `make demo` / `make demo-offline`; `scripts/demo.sh` reseta o estado (`make -s down` + remove tfstate localstack).
- **Docs**: ADRs 0001–0009, `architecture.md`, `cost.md`, `metrics.md` (fórmulas), `guia-de-uso.md`, guia técnico de estudo (Claude Docs).
- **Git**: `git_commits.sh` (15 commits convencionais) existe, mas o usuário optou por **um único "Initial commit"**.
- **Tradução PT→EN de comentários/docstrings**: `packages/contracts` ✅ e `services/ingest_lambda` ✅ (AST idêntico, lint/test OK).

## Decisões-chave (ver `docs/adr/`)

- Fila + DLQ + visibilidade/heartbeat em vez de orquestrador pesado; reentrega tratada por idempotência e fencing.
- Seletor novo só é promovido após validação determinística no DOM completo (LLM propõe, código decide).
- `LLMProvider` como porta: troca de provedor sem tocar no grafo; `replay` permite CI/demo sem chave e sem rede.
- Contratos em JSON Schema como fonte única → gerados para Python e Go (`make schemas-check` falha se divergir).
- Métricas derivadas dos eventos (fonte única das fórmulas em `selfheal_contracts.metrics`).
- Custo zero: LocalStack no dev; AWS Always Free no deploy; sem recursos pagos.

## Comandos

```
make lint            # ruff + mypy --strict (Lambda e worker) + go vet
make test            # todos os testes Python (+ contracts)
make test-contracts | test-lambda | test-worker | test-go
make cli-lint cli-test   # Go (precisa de rede para o proxy de módulos e golangci-lint)
make tf-validate     # terraform validate (localstack e aws)
make demo | demo-offline | demo-record
make -C cli tidy     # gera cli/go.sum (commitar)
```

Rodar `make lint` e `make test` antes de qualquer entrega (ativar antes o venv: `. .venv/bin/activate`). Só rode `cli-*`/`tf-validate` se tocar em Go/infra.

## Convenção para tarefas de tradução (EN) — nível 1 concluído em 2026-12-16

Nível 1 = apenas **comentários e docstrings**; não alterar código, string literals, nomes, testes ou formatação.
Nível 2 (strings visíveis: erros/logs/CLI) e nível 3 (prompt do LLM, mensagens do validador, nomes de eventos)
**ficam em português de propósito**: o provider `replay` depende do prompt em PT (regex ``Campo: `name` ``).

Verificação obrigatória: hash da AST Python com docstrings neutralizadas (e AST Go sem comentários) idêntico
antes/depois; depois `make lint` + `make test`.

Ordem planejada:
1. `packages/contracts` ✅
2. `services/ingest_lambda` ✅ (62 itens; AST/tokenize idênticos; lint OK; 55 testes, cobertura 98,19%)
3. `services/worker` (exceto healing/llm) ✅ (33 arquivos; AST/tokenize idênticos; 501 testes; cobertura oscila 94,9–95,0% por linha de corrida em `healing/lock.py:89`)
4. `services/worker` healing + llm ✅ (169 itens + `scripts/bench_pruning.py`; prompt/validador/eventos seguem em PT; 501 testes). Docstrings usadas como `--help` (`description=__doc__`) também foram traduzidas, como em `generate.py`.
5. `services/demo_target` + `scripts/` ✅ (HTML v1/v2 intacto; `bash -n` OK; 15 testes, 100%)
6. `cli/` (Go) ✅ (`main.go` + `internal/`, 174 comentários; hash de tokens sem comentários idêntico; vet/build/test OK)
7. `infra/terraform` ✅ (somente linhas `#`; `description = "..."` intacto)
8. Makefile, tasks.ps1, docker-compose.yml, .env.example, `.github/workflows` ✅

Ficaram em PT de propósito (texto visível): linhas `## ` dos Makefiles (`make help`), comentário no fim da receita do Makefile
(make ecoa a linha), cabeçalho de `tasks.ps1` linhas 1–8 (`Show-Help` imprime).

## Próximos passos

1. ✅ Tradução nível 1 concluída (itens 1–8).
   Pendências achadas: `terraform fmt` acusa `infra/terraform/envs/localstack/versions.tf` (pré-existente; faz `make tf-validate`
   falhar antes do validate); `cli/` contém cópias soltas e divergentes do monorepo (`cli/services`, `cli/packages`, `cli/infra`,
   `cli/scripts`, `cli/docs`, ...) — a CLI real é só `main.go`, `internal/`, `Makefile`, `go.mod/go.sum`, `dist/`.
2. Rodar `make demo` real e preencher as métricas ⏳ do README (MTTR, tokens por promoção, taxa de sucesso, duração da demo).
3. ✅ Total de testes do worker confirmado em 2026-12-16: 501 passando (5 deselecionados: browser/live_llm), cobertura 95,01%; README correto. Obs.: `README.pt-BR.md` não existe no repo (o README só está em EN).
4. Trocar `YOUR_USERNAME` / `SEU_USUARIO` nos badges dos READMEs.
5. `make -C cli tidy` e commitar `cli/go.sum`; validar `make cli-lint cli-test` localmente.
6. Validar o build do Dockerfile do worker com o ajuste do Playwright (`libatomic1` + `python -m playwright install-deps chromium`).
7. Publicar no GitHub (commit único), ativar CI, publicar o post de LinkedIn (`docs/linkedin.md`).
8. Opcional: GIF da demo (`vhs` falhou no WSL; alternativa `asciinema` + `agg`).

## Notas para o agente

- O sandbox de onde o projeto veio não tinha Docker/LocalStack/`terraform apply`/LLM real — nada disso foi exercitado de ponta a ponta fora da máquina do usuário.
- Não commitar `.env`, `.mypy_cache`, `__pycache__`, `cli/dist/`.
- Ao editar arquivos "só de comentário", nunca reformatar; rodar a checagem de AST antes de entregar.
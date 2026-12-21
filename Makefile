# selfheal — monorepo shortcuts. `make help` lists the targets.
SHELL := /bin/bash
.DEFAULT_GOAL := help

PY        ?= python3
TF        ?= terraform
TF_LOCAL  := infra/terraform/envs/localstack
TF_AWS    := infra/terraform/envs/aws
LAMBDA    := services/ingest_lambda
DEMO      := services/demo_target
WORKER    := services/worker
CONTRACTS := packages/contracts
SCENARIO  := examples/real_scenario
CLIENT    := packages/client
AUTH_FLOW := examples/authenticated_workflow
ROTATE_EVERY_S ?= 300

.PHONY: help install-dev up down logs schemas schemas-check build-lambda \
        test test-contracts test-lambda test-demo test-go test-worker test-client test-examples scenario-rotate scenario-real scenario-auth test-worker-browser test-client-browser test-examples-browser test-live-llm bench-pruning cli-deps cli-tidy cli-build cli-build-all cli-test cli-lint \
        demo demo-offline demo-record test-integration test-integration-localstack integration worker-up worker-down worker-logs seed lint fmt \
        tf-fmt tf-validate tf-local-init tf-local-apply tf-local-destroy \
        tf-aws-init tf-aws-plan tf-aws-apply

help: ## Lista os alvos
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*## "}{printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install-dev: ## Instala dependências de desenvolvimento (Python)
	$(PY) -m pip install -r $(LAMBDA)/requirements-dev.txt -r $(DEMO)/requirements-dev.txt \
		-r $(WORKER)/requirements-dev.txt -r $(CONTRACTS)/python/requirements-dev.txt \
		-r $(CLIENT)/requirements-dev.txt ruff

# ---------------------------------------------------------------- local environment
up: ## Sobe LocalStack + demo-target (aguarda healthchecks)
	docker compose up -d --build --wait

down: ## Derruba o ambiente e remove volumes
	docker compose down -v --remove-orphans

logs: ## Segue os logs do compose
	docker compose logs -f --tail=100

worker-up: ## Sobe o worker no compose (depois de `make tf-local-apply` e `make seed`)
	docker compose --profile worker up -d --build worker

worker-down: ## Para o worker (SIGTERM: termina os jobs em andamento)
	docker compose --profile worker stop worker

worker-logs: ## Segue os logs JSON do worker
	docker compose --profile worker logs -f --tail=100 worker

seed: ## Semeia os seletores v1 do demo-target no DynamoDB (LocalStack)
	docker compose --profile worker run --rm --no-deps --entrypoint python worker -m worker.seed

# ---------------------------------------------------------------- CLI (Go)
cli-deps: ## Resolve as dependências da CLI e gera cli/go.sum (1ª vez; faça commit do go.sum)
	@[ -f cli/go.sum ] || $(MAKE) -C cli tidy

cli-tidy: ## Atualiza dependências e cli/go.sum
	$(MAKE) -C cli tidy

cli-build: cli-deps ## Compila a CLI em cli/dist/selfheal
	$(MAKE) -C cli build

cli-build-all: cli-deps ## Cross-compile: linux/darwin/windows x amd64/arm64 em cli/dist/
	$(MAKE) -C cli build-all

cli-test: cli-deps ## Testes da CLI (httptest + teatest, -race)
	$(MAKE) -C cli vet test

cli-lint: cli-deps ## golangci-lint da CLI
	$(MAKE) -C cli lint

# ---------------------------------------------------------------- contracts
schemas: ## Regenera packages/contracts/schemas a partir dos modelos Pydantic
	cd $(CONTRACTS)/python && $(PY) -m selfheal_contracts.generate

schemas-check: ## Falha se os schemas divergirem dos modelos (drift)
	cd $(CONTRACTS)/python && $(PY) -m selfheal_contracts.generate --check

build-lambda: ## Monta o pacote da Lambda (linux/x86_64, py3.12) para o Terraform
	$(PY) $(LAMBDA)/scripts/build_package.py

# ---------------------------------------------------------------- tests / quality
test: test-contracts test-lambda test-demo test-worker test-client test-examples test-go cli-test ## Roda todas as suítes (sem Docker)

test-client: ## selfheal_client (packages/client): unit tests with fakes, coverage >= 90%
	cd $(CLIENT) && $(PY) -m pytest -q

test-examples: ## Examples (real_scenario, authenticated_workflow): unit tests, coverage >= 90%
	cd $(SCENARIO) && $(PY) -m pytest -q
	cd $(AUTH_FLOW) && $(PY) -m pytest -q

test-contracts: schemas-check ## Contratos: Pydantic + drift + exemplos
	cd $(CONTRACTS)/python && $(PY) -m pytest -q

test-lambda: ## Lambda de ingestão (moto, cobertura >= 85%)
	cd $(LAMBDA) && $(PY) -m pytest -q

test-demo: ## demo-target
	cd $(DEMO) && $(PY) -m pytest -q

test-worker: ## Worker: unitários + integração em memória (moto), cobertura >= 85%
	cd $(WORKER) && $(PY) -m pytest -q

test-worker-browser: ## Worker: testes com Chromium real (precisa de `playwright install chromium`)
	cd $(WORKER) && $(PY) -m pytest -q -m browser --no-cov

test-client-browser: ## Client: real Chromium against local pages (needs `playwright install chromium`)
	cd $(CLIENT) && $(PY) -m pytest -q -m browser --no-cov

test-examples-browser: ## authenticated_workflow end to end in process: Chromium + demo-target + ingest + worker (moto, replay LLM)
	cd $(AUTH_FLOW) && $(PY) -m pytest -q -m browser --no-cov

test-live-llm: ## E2E com o LLM REAL (opt-in; lê .env; consome cota): cura v1->v2
	set -a; [ -f .env ] && . ./.env; set +a; cd $(WORKER) && $(PY) -m pytest tests/integration/test_live_llm.py -m live_llm -q --no-cov -rs

bench-pruning: ## Benchmark: redução de tokens da poda de DOM (falha se < 85%)
	cd $(WORKER) && $(PY) scripts/bench_pruning.py --min-reduction 0.85

test-integration: ## Integração do worker SEM Docker (SQS/DynamoDB em moto + demo-target em thread)
	cd $(WORKER) && $(PY) -m pytest tests/integration -q --no-cov

# Variables read by the suite in LocalStack mode (queue/tables created by Terraform).
LS_ENV := INTEGRATION_MODE=localstack AWS_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test \
          AWS_SECRET_ACCESS_KEY=test AWS_DEFAULT_REGION=us-east-1 DEMO_TARGET_URL=http://localhost:$${DEMO_TARGET_PORT:-8080}

test-integration-localstack: ## Integração contra LocalStack + demo-target do compose (exige `make up` + `make tf-local-apply`)
	-docker compose --profile worker stop worker   # o worker do compose competiria pelas mensagens
	cd $(WORKER) && $(LS_ENV) $(PY) -m pytest tests/integration -q --no-cov

integration: up tf-local-apply test-integration-localstack ## COMANDO ÚNICO: sobe tudo, provisiona e roda a integração em LocalStack

demo: ## Demo ponta a ponta com LLM real (precisa de LLM_PROVIDER + chave no .env): SUCCEEDED -> HEALED -> CACHE_HIT
	bash scripts/demo.sh

demo-offline: ## Demo determinística sem chave nem rede (LLM_PROVIDER=replay: respostas gravadas, NÃO é IA)
	bash scripts/demo.sh --offline

scenario-rotate: ## Scenario: demo-target rotates its layout every ROTATE_EVERY_S (300) s; submits a job every 60 s (needs the stack up + real LLM)
	$(PY) $(SCENARIO)/run.py --scenario rotate --rotate-every-s $(ROTATE_EVERY_S) --interval-s 60

scenario-real: ## Scenario: books.toscrape.com with wrong seeded selectors, healed by the real LLM (needs the stack up + real LLM)
	$(PY) $(SCENARIO)/run.py --scenario real --interval-s 60

scenario-auth: ## Scenario: log in to the demo-target, switch its layout, heal in the SAME session (needs the stack up; LLM_PROVIDER=replay works)
	$(PY) $(AUTH_FLOW)/run.py

demo-record: ## Grava docs/demo.gif com vhs (precisa de vhs, ttyd e ffmpeg)
	bash scripts/record_demo.sh

test-go: ## Contratos em Go
	cd $(CONTRACTS)/go && go vet ./... && go test ./...

lint: ## ruff + mypy --strict (Lambda e worker) + go vet
	ruff check .
	ruff format --check .
	cd $(LAMBDA) && $(PY) -m mypy app
	cd $(WORKER) && $(PY) -m mypy src tests
	cd $(SCENARIO) && MYPYPATH=../../$(CONTRACTS)/python $(PY) -m mypy --strict run.py tests
	cd $(CLIENT) && MYPYPATH=../contracts/python $(PY) -m mypy --strict selfheal_client tests
	cd $(AUTH_FLOW) && $(PY) -m mypy run.py tests
	cd $(CONTRACTS)/go && go vet ./...
	@command -v golangci-lint >/dev/null && $(MAKE) cli-lint || echo 'golangci-lint ausente: pulando o lint da CLI'

fmt: ## Formata Python (ruff) e Go (gofmt)
	ruff check --fix . && ruff format .
	gofmt -w $(CONTRACTS)/go

# ---------------------------------------------------------------- terraform
tf-fmt: ## terraform fmt -recursive
	$(TF) fmt -recursive infra/terraform

tf-validate: ## fmt -check + init -backend=false + validate nos dois ambientes
	$(TF) fmt -check -recursive infra/terraform
	@for env in $(TF_LOCAL) $(TF_AWS); do \
		echo "==> validate $$env"; \
		$(TF) -chdir=$$env init -backend=false -input=false >/dev/null && $(TF) -chdir=$$env validate || exit 1; \
	done

tf-local-init: ## terraform init (LocalStack)
	$(TF) -chdir=$(TF_LOCAL) init -input=false -upgrade

tf-local-apply: build-lambda ## Provisiona tudo no LocalStack (precisa de `make up`)
	$(TF) -chdir=$(TF_LOCAL) apply -auto-approve -input=false
	@echo; echo "SELFHEAL_API_URL=$$($(TF) -chdir=$(TF_LOCAL) output -raw function_url)"

tf-local-destroy: ## Destrói os recursos no LocalStack
	$(TF) -chdir=$(TF_LOCAL) destroy -auto-approve -input=false

tf-aws-init: ## terraform init (AWS real)
	$(TF) -chdir=$(TF_AWS) init -input=false

tf-aws-plan: build-lambda ## Plano na AWS real (confira ZERO recursos fora do free tier)
	$(TF) -chdir=$(TF_AWS) plan -input=false

tf-aws-apply: build-lambda ## Aplica na AWS real (pede confirmação)
	$(TF) -chdir=$(TF_AWS) apply -input=false

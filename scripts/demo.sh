#!/usr/bin/env bash
# End-to-end demo (LocalStack + Terraform + worker + CLI): proves the self-healing cycle in ~2 minutes.
#
#   1) job on layout v1            -> SUCCEEDED (seeded selectors)
#   2) switch to layout v2         -> the site "was redesigned"
#   3) same job                    -> HEALED   (SELECTOR_BROKEN -> pruning -> LLM -> validation -> SELECTOR_PROMOTED)
#   4) same job again              -> SUCCEEDED, CACHE_HIT and ZERO AI calls
#   5) selfheal metrics
#
# Usage: scripts/demo.sh            # real LLM (LLM_PROVIDER + key in .env)
#        scripts/demo.sh --offline  # LLM_PROVIDER=replay: deterministic, no key and no network (NOT AI; labeled)
# Variables: DEMO_BUDGET_S (default 120), SELFHEAL_BIN (CLI binary), DEMO_KEEP=1 (tear nothing down at the end).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

OFFLINE=0
for arg in "$@"; do
  case "$arg" in
    --offline) OFFLINE=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "argumento desconhecido: $arg" >&2; exit 2 ;;
  esac
done

BUDGET_S="${DEMO_BUDGET_S:-120}"
START=$(date +%s)
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then B=$'\033[1m'; G=$'\033[32m'; R=$'\033[31m'; D=$'\033[2m'; Z=$'\033[0m'; else B=""; G=""; R=""; D=""; Z=""; fi

step() { printf '\n%s▶ [%3ss] %s%s\n' "$B" "$(( $(date +%s) - START ))" "$*" "$Z"; }
ok()   { printf '  %s✓%s %s\n' "$G" "$Z" "$*"; }
die()  { printf '  %s✗ %s%s\n' "$R" "$*" "$Z" >&2; exit 1; }

need() { command -v "$1" >/dev/null 2>&1 || die "'$1' não encontrado no PATH ($2)"; }
need docker "https://docs.docker.com/get-docker/"
need terraform "https://developer.hashicorp.com/terraform/install"
need python3 "usado para o build da Lambda e para ler JSON"
docker info >/dev/null 2>&1 || die "o daemon do Docker não está acessível (no Windows, rode dentro do WSL2 com Docker Desktop integrado)"

# .env (optional): loads without overriding what already came from the environment.
if [ -f .env ]; then set -a; . ./.env; set +a; fi

if [ "$OFFLINE" = 1 ]; then
  export LLM_PROVIDER=replay
  printf '%s⚠ modo --offline: LLM_PROVIDER=replay (respostas gravadas, determinístico). Isto NÃO é uma chamada de IA.%s\n' "$B" "$Z"
else
  case "${LLM_PROVIDER:-}" in
    gemini|groq) ;;
    *) die "defina LLM_PROVIDER=gemini|groq e a chave no .env, ou rode com --offline" ;;
  esac
fi

# CLI: uses SELFHEAL_BIN, otherwise cli/dist/selfheal (builds if needed).
BIN="${SELFHEAL_BIN:-$ROOT/cli/dist/selfheal}"
if [ ! -x "$BIN" ]; then
  need go "compila a CLI (Go 1.22+)"
  step "Compilando a CLI"
  make -s -C cli build >/dev/null || die "falha ao compilar a CLI (rode 'make -C cli tidy' uma vez para gerar o go.sum)"
fi
selfheal() { "$BIN" "$@"; }

step "Reiniciando o ambiente (estado limpo = demo determinística)"
make -s down >/dev/null 2>&1 || true
rm -f infra/terraform/envs/localstack/terraform.tfstate infra/terraform/envs/localstack/terraform.tfstate.backup

step "Subindo LocalStack + demo-target"
make -s up >/dev/null
ok "healthchecks ok"

step "Provisionando com Terraform (LocalStack)"
terraform -chdir=infra/terraform/envs/localstack init -input=false >/dev/null
make -s tf-local-apply >/dev/null
SELFHEAL_API_URL="$(terraform -chdir=infra/terraform/envs/localstack output -raw function_url)"
export SELFHEAL_API_URL
export SELFHEAL_API_KEY="${SELFHEAL_API_KEY:-selfheal-local-dev-key}"
export SELFHEAL_DEMO_URL="http://localhost:${DEMO_TARGET_PORT:-8080}"
ok "API em $SELFHEAL_API_URL"

step "Semeando seletores v1 e subindo o worker"
selfheal demo switch-layout v1 >/dev/null
make -s seed >/dev/null
make -s worker-up >/dev/null
ok "worker no ar (LLM_PROVIDER=${LLM_PROVIDER:-<vazio>})"

RUN_ARGS=(run --url http://demo-target:8080/product/1 --page-type product_detail
          --field title:string --field price:decimal --wait --wait-timeout 90s --json)

json_get() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {}, {"d": d}))' "$1"; }

run_job() {  # run_job <label> <expected status>
  local out status id
  out="$(selfheal "${RUN_ARGS[@]}")" || die "$1: o comando falhou"
  status="$(printf '%s' "$out" | json_get 'd["status"]')"
  id="$(printf '%s' "$out" | json_get 'd["job_id"]')"
  [ "$status" = "$2" ] || die "$1: esperava $2, veio $status (job $id; veja: selfheal logs $id)"
  ok "$1 -> $status ($id)"
  LAST_JOB="$id"
}

step "1/3  Job no layout v1"
run_job "job 1" SUCCEEDED

step "2/3  O site muda para o layout v2 e o job roda de novo"
selfheal demo switch-layout v2 >/dev/null
run_job "job 2" HEALED
selfheal logs "$LAST_JOB"
HEALED_JOB="$LAST_JOB"
selfheal logs "$HEALED_JOB" --json | grep -q '"SELECTOR_PROMOTED"' || die "job 2 sem SELECTOR_PROMOTED"
ok "seletores promovidos para a v2"

step "3/3  Terceira execução: seletor curado em cache, sem IA"
run_job "job 3" SUCCEEDED
EVENTS="$(selfheal logs "$LAST_JOB" --json)"
printf '%s' "$EVENTS" | grep -q '"CACHE_HIT"' || die "job 3 sem CACHE_HIT"
if printf '%s' "$EVENTS" | grep -q '"HEAL_ATTEMPT"'; then die "job 3 chamou a IA (HEAL_ATTEMPT)"; fi
selfheal logs "$LAST_JOB"
ok "CACHE_HIT e nenhuma chamada de IA"

step "Métricas"
selfheal metrics

ELAPSED=$(( $(date +%s) - START ))
printf '\n%sdemo concluída em %ss%s\n' "$B" "$ELAPSED" "$Z"
[ "$ELAPSED" -le "$BUDGET_S" ] || printf '%saviso: acima do orçamento de %ss (a 1ª execução baixa imagens Docker e providers do Terraform)%s\n' "$D" "$BUDGET_S" "$Z"

if [ "${DEMO_KEEP:-0}" != 1 ]; then
  printf '%sPara derrubar o ambiente: make down%s\n' "$D" "$Z"
fi

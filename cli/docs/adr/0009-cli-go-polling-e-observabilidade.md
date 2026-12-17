# ADR 0009 — CLI em Go com cliente tipado, polling com backoff e fallback sem TTY

- **Status:** aceito (Sprint 4)
- **Contexto:** o produto precisa de uma interface de operação que funcione no terminal do dev e no CI, e que mostre o
  healing acontecendo. A API é só HTTP (Function URL), sem WebSocket/SSE.

## Decisão
- **Go + Cobra + Viper** (binário único e estático, cross-compile para 6 alvos). Precedência de configuração:
  flags > env (`SELFHEAL_API_URL`, `SELFHEAL_API_KEY`) > `~/.config/selfheal/config.yaml`. A chave é mascarada em
  `config`, redigida de mensagens de erro e o arquivo com chave legível por outros usuários gera aviso.
- `internal/api`: cliente HTTP tipado com `context`, timeout por tentativa, retry com *equal jitter* em 5xx/429/rede
  (respeita `Retry-After`; POST é seguro pela `idempotency_key`), erros com `errors.Is/As` e interface para mocks. Os
  structs vêm de `packages/contracts/go` (`replace` local) — o mesmo contrato validado contra os JSON Schemas.
- **Acompanhamento por polling** de `GET /jobs/{id}` e `/events?after=` com backoff (500 ms → 5 s, volta ao base a cada
  evento novo). Sem endpoint de streaming, polling é o mais simples e robusto; o cursor `after` evita reler eventos.
- **Bubbletea + Lipgloss** só onde há TTY. Sem TTY (CI/pipe) ou com `NO_COLOR`, `watch/logs/metrics` caem para saída
  plana estável (`chave: valor`, NDJSON com `--json`). Renderização são funções puras, testadas sem terminal (`teatest`).
- Códigos de saída: 0 ok · 1 erro · 2 uso/config · 3 job `FAILED` · 4 `--wait` estourou.

## Alternativas
| Opção | Por que não |
|---|---|
| Python (Typer/Rich) | exige runtime; distribuição pior para recrutadores/devs testarem |
| WebSocket/SSE na Lambda | Function URL não mantém conexões longas de forma barata; fora do free tier em volume |
| TUI sempre ligada | quebra CI e logs; o fallback plano é requisito |

## Consequências
- (+) `selfheal run --wait` serve de *smoke test* em pipelines (código de saída 3 se o job falhar).
- (−) Polling adiciona latência de até o intervalo (≤ 5 s) e requisições extras (dentro do free tier).

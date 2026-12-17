# ADR 0003 — Worker: lease com *fencing*, backoff por receive-count e confirmação de quebra

- **Status:** aceito (Sprint 2)
- **Contexto:** a SQS entrega *at-least-once*; workers podem morrer no meio de um job; um layout pode mudar (ou uma
  página vir defeituosa) e não queremos marcar um seletor como quebrado por um falso positivo.

## Decisões

### 1. Posse do job = `attempts` (fencing token) + `lease_expires_at`
- `acquire` é um `UpdateItem` condicional (`QUEUED` ou `RUNNING` com lease vencido, e `version` esperada). Quem ganha
  incrementa `attempts` e `version` e recebe o lease.
- Toda escrita posterior (`extend_lease`, `release`, `complete`) exige `attempts` igual ao do dono. Um worker que
  perdeu o lease (processo lento, GC, rede) **não consegue sobrescrever** o resultado do novo dono: recebe
  `LeaseLostError` e abandona a mensagem (`ABANDON`, sem delete).
- O *heartbeat* estende juntos o *visibility timeout* da mensagem e o lease do job, a cada 1/3 do menor deles.
- `release` não apaga o atributo: apenas vence o lease, o que torna o job reassumível imediatamente na próxima entrega.

### 2. Mensagens e erros
| Situação | Efeito |
|---|---|
| JSON/contrato inválido, job inexistente | `POISON`: copia para a DLQ com `poison_reason` e apaga da fila principal |
| Job já terminal | `DUPLICATE_IGNORED` + delete (no-op) |
| Job em posse de outro worker (lease válido) | `RETRY` após o tempo restante do lease (não conta como tentativa do job) |
| `TransientError` (timeout, rede, 5xx, 408/425/429) | libera o lease, `ChangeMessageVisibility` com *equal jitter* exponencial (respeita `Retry-After`) |
| `PermanentError` (4xx, URL inválida, página grande) | `FAILED` com `retryable=false` e delete |
| `SelectorBrokenError` | evento `SELECTOR_BROKEN`, seletor `BROKEN`, `FAILED` code `SELECTOR_BROKEN`, `retryable=false` |
| Exceção inesperada | tratada como transiente (`INTERNAL_ERROR`) |
| Transiente na última entrega (`ApproximateReceiveCount >= maxReceiveCount`) | job `FAILED` `RETRIES_EXHAUSTED`; visibilidade 0 → o próximo receive aciona o *redrive* da SQS e a mensagem vai à DLQ |

O worker **só apaga a mensagem depois** do estado final persistido. Se o delete falhar, a reentrega vira
`DUPLICATE_IGNORED`. O estado final é gravado **antes** do evento terminal (`JOB_SUCCEEDED`/`JOB_FAILED`): nunca se
registra um desfecho não persistido; leitores que dependem do evento devem tolerar essa janela de milissegundos.

### 3. Ciclo do seletor e confirmação de quebra ("two-strike")
`ACTIVE → SUSPECT` na 1ª falha, `SUSPECT → BROKEN` na 2ª consecutiva. Dentro do mesmo job, a 1ª falha dispara uma
**nova busca da página** e uma 2ª extração (`confirm_delay_seconds`); se a 2ª funciona, o seletor volta a `ACTIVE`
(`failure_count=0`) — absorve páginas defeituosas/parciais sem queimar uma tentativa da SQS. `SUSPECT` continua
utilizável; `BROKEN` não é servido (o `seed` cria a versão seguinte).

### 4. Valores inválidos também são sinal de quebra
Conversão **estrita** (`to_decimal` só aceita símbolo de moeda + número). Um seletor que passa a casar outro elemento
("Notebook Aurora 14" → preço 14) vira `invalid_value`, não um dado silenciosamente errado.

### 5. Segurança do fetch
Bloqueia destinos link-local/não especificados/multicast (inclui `169.254.169.254`, também após redirects e após
resolução de DNS). Loopback e redes privadas são permitidos porque o alvo de laboratório roda neles.

## Consequências / trade-offs
- Cada entrega "HELD" consome uma contagem de recebimento da SQS; com `maxReceiveCount=3` um job longo disputado por dois
  workers pode ir à DLQ. Mitigação: `VisibilityTimeout` ≥ lease e *heartbeat*.
- `DEAD_LETTER` depende do *redrive* da SQS (visibilidade 0 + novo receive) em vez de enviar à DLQ manualmente: preserva
  a semântica nativa e o `ApproximateReceiveCount`.
- Postura de IAM do worker (menor privilégio) ainda não está no Terraform: precisa de `sqs:ReceiveMessage/DeleteMessage/
  ChangeMessageVisibility/SendMessage(DLQ)`, `dynamodb:GetItem/UpdateItem/PutItem/Query/TransactWriteItems` nas duas tabelas.

# ADR 0002 — Idempotência em duas camadas

- **Status:** aceito (Sprint 1 implementa a camada 1; Sprint 2 a camada 2)
- **Contexto:** a SQS Standard entrega *at-least-once* e pode duplicar mensagens; clientes (CLI, scripts, retries de
  rede) também repetem requisições. Efeito colateral duplicado = job processado duas vezes (custo de IA, estado
  inconsistente).

## Decisão

**Camada 1 — ingestão (Lambda), por `idempotency_key`.**
`POST /jobs` grava, numa única `TransactWriteItems`, o item `JOB#<id>/META` **e** o item `IDEM#<key>/META`, ambos com
`attribute_not_exists(PK)`.

- Chave nova → `202`, publica na SQS.
- Chave repetida com o **mesmo** payload → `200` com o job original (`x-idempotent-replay: true`); **nada** é
  reenfileirado.
- Chave repetida com payload **diferente** (hash canônico sem a própria chave) → `409 IDEMPOTENCY_CONFLICT`.
- A transação cancelada é resolvida lendo `IDEM#<key>` com `ConsistentRead`, com *retry* e backoff para o caso de
  conflito transitório de transação (a outra requisição ainda não confirmou).
- Se a publicação na SQS falha, compensamos numa transação: job → `FAILED/ENQUEUE_FAILED` **e** remoção do
  `IDEM#`, para o cliente poder repetir com a mesma chave. Sem isso, um erro transitório "queimaria" a chave.
- `IDEM#` expira por TTL (24 h por padrão).

**Camada 2 — processamento (worker), por estado.**
Mensagens duplicadas são inevitáveis. O worker só processa se conseguir a transição condicional
`QUEUED → RUNNING` (`UpdateItem` com `ConditionExpression` + `version`, *optimistic locking*). Mensagem de job já em
estado terminal vira *no-op* com evento `DUPLICATE_IGNORED`. Um `lease_expires_at` permite reassumir jobs presos em
`RUNNING` após queda do worker.

## Alternativas consideradas

- **SQS FIFO com `MessageDeduplicationId`:** janela de deduplicação de só 5 min, throughput menor, e não protege
  contra reentrega após *visibility timeout*. Não substitui a camada 2.
- **Só a camada 2:** o cliente que repete o POST criaria dois jobs distintos.
- **Dois `PutItem` separados:** uma queda entre eles deixa job órfão ou chave sem job.

## Consequências

- (+) Criar job é atômico e seguro para retry; o `409` expõe bug de cliente em vez de mascará-lo.
- (+) Cada camada é testável isoladamente (`moto` para a 1; LocalStack + DLQ para a 2).
- (−) Um scan/listagem precisa ignorar itens `IDEM#` (já tratado em `scan_for_metrics`; há teste).
- (−) Cliente concorrente que repete enquanto o job original ainda está sendo publicado recebe `200` com status
  `QUEUED`; se a publicação original falhar, esse job passará a `FAILED` e o cliente deve consultá-lo.

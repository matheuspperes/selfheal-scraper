# ADR 0004 — Healing: poda de DOM, validação determinística e single-flight

- **Status:** aceito (Sprint 3, parte 1)
- **Contexto:** quando um seletor quebra, usar um LLM para propor outro é caro (tokens, rate limit do free tier) e
  perigoso (o HTML é conteúdo não confiável). A IA precisa ser o **último** recurso, usada **uma vez** por quebra, e o
  seu resultado precisa ser **verificado** por código determinístico antes de virar produção.

## Decisões

### 1. Poda (`healing/pruner.py`) — função pura
Remove script/style/noscript/svg/iframe/link/meta/template/head, comentários, elementos ocultos e atributos inúteis
(`style`, `on*`, `data-*` de tracking); mantém `id`, `class`, `name`, `role`, `itemprop`, `aria-*`, `data-testid`,
`href` curto. Colapsa espaços, trunca textos longos, descarta subárvores sem texto, limita profundidade/tamanho e
colapsa listas repetidas.
**Garantia:** um nó cujo texto/atributos contenham um `field_hint` é *protegido* e nunca é removido, truncado ou achatado
(teste de propriedade com HTML aleatório). O **fingerprint** é o sha256 da estrutura de tags + classes normalizadas
(sem texto, sem classes hash-like, irmãos idênticos colapsados): igual entre páginas do mesmo layout, diferente entre
layouts. Tokens = ⌈caracteres / 4⌉, aplicado igualmente ao bruto e ao podado (heurística; o consumo *real* vem da API).

### 2. Validação determinística (`healing/validator.py`) — a IA nunca é a palavra final
Um seletor só é promovido se: é CSS válido e não frágil (classe/id hash-like, `nth-*` profundo, caminho longo, `:contains`,
lista), casa **exatamente 1** elemento do DOM **completo**, o elemento é visível e não é `html/body`, o texto converte para
o tipo e passa na validação Pydantic (mesma função do extractor) e aparece no texto visível da página (cross-check).

### 3. Anti prompt-injection (`healing/prompts.py`, versão `heal-v1`)
DOM entre delimitadores com **nonce** aleatório; `<<<`/`>>>` dentro do DOM são neutralizados; instruções explícitas de
tratar o DOM como dado e responder só o JSON; comentários/scripts/ocultos já saem na poda; citações da página no
feedback são truncadas e sanitizadas. A defesa que realmente importa é a validação: um seletor "obediente" ao ataque
(`body`) é rejeitado pelo validador.

### 4. Cache-first e single-flight (`healing/service.py`, `healing/lock.py`)
1. **Reuso (a):** existe seletor utilizável **mais novo** ou com o **mesmo `dom_fingerprint`** e que **valida no DOM
   atual**? → reutiliza, sem IA (`CACHE_HIT`, `reason=healed_by_peer`).
2. **Single-flight (b):** lock por `(domain, page_type, field)` na tabela `selectors` (SK `HEALLOCK#<field>`), adquirido com
   `PutItem` condicional (`attribute_not_exists(PK) OR expires_at < :now`) e lease renovado a cada tentativa. Só o líder
   chama o LLM; os seguidores esperam a promoção e a reutilizam (`HEAL_DEDUPED`). Se o líder esgota as tentativas, grava
   `FAILED` com cooldown: os demais falham rápido, **sem** repetir a chamada de IA.
3. **Promoção:** `TransactWriteItems` (Put V(n+1) ACTIVE, `source=llm`, `dom_fingerprint` + Update da anterior → `RETIRED`).
   Perder a corrida vira `PromotionConflictError` e o líder adota o seletor do par.

### 5. LLM (`llm/`)
`LLMProvider.generate_structured(prompt, schema) -> (parsed, usage)`; Gemini (`google-genai`) e Groq (SDK oficial);
saída validada por Pydantic (`extra=forbid`); `usage` com tokens **reais** da resposta; `ManagedProvider` aplica rate limit
token-bucket (RPM e TPM), retry com backoff equal-jitter e respeita `Retry-After`. `LLM_PROVIDER` vazio desliga o
healing. Os limites padrão (RPM/TPM) são aproximações do free tier: **confira os da sua conta** (`LLM_RPM`, `LLM_TPM`).

## Armadilha registrada
`resource.meta.client` do boto3 já serializa tipos Python ↔ DynamoDB. Passar valores já serializados
(`{"S": ...}`) a `transact_write_items` causa serialização dupla (falha no moto e na AWS). Use valores Python puros.

## Consequências
- Custo de IA ≈ 1 chamada por (domínio, tipo de página, campo) por quebra de layout, não por job.
- A IA é capaz de *errar com confiança*; por isso a promoção exige validação e `confidence` é só informativa.
- IAM do worker (menor privilégio) segue pendente no Terraform e agora também precisa de
  `dynamodb:TransactWriteItems/DeleteItem` na tabela `selectors`.

## Integração e métricas (parte 2)
- `processor` captura a quebra confirmada, cura campo a campo e **reutiliza a página já baixada** para reextrair; `HEALED`
  se curou, `FAILED/HEAL_EXHAUSTED` + `Action.DLQ` (mensagem copiada à DLQ, job já terminal) se esgotou. Erros do LLM:
  transitório → retry com backoff (`LLM_UNAVAILABLE`); permanente → `FAILED/LLM_ERROR` sem retry.
- `max_heal_attempts=0` ou ausência de provider preserva o comportamento da Sprint 2 (`SELECTOR_BROKEN`).
- Métricas agregadas na Lambda a partir dos eventos (`selfheal_contracts.metrics`, fórmulas em `docs/metrics.md`).

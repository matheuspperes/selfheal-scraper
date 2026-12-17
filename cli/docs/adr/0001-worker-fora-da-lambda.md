# ADR 0001 — O worker roda fora da Lambda

- **Status:** aceito (Sprint 1)
- **Contexto:** o processamento de um job inclui renderização opcional com Playwright/Chromium, parsing de DOM
  grande e, na Sprint 3, uma chamada a LLM com rate limit. Precisamos de custo R$ 0 e de comportamento idêntico
  entre LocalStack e AWS.

## Decisão

- A **Lambda** fica restrita à borda: validar, gravar `QUEUED`, publicar na SQS e consultar estado/eventos/métricas
  (respostas em milissegundos, ~256 MB).
- O **worker** é um contêiner Docker de longa duração que faz *long polling* da SQS (`WaitTimeSeconds=20`).
  Roda local (Compose) e pode migrar para ECS/Fargate sem mudar o código.

## Alternativas consideradas

| Opção | Por que não |
|---|---|
| Worker como Lambda (trigger SQS) | Chromium + Playwright estoura limite de pacote (250 MB descompactado) ou exige imagem de contêiner; cold start de segundos; timeout máximo de 15 min força hacks; o *rate limit* do LLM free tier não combina com concorrência elástica; LocalStack executa Lambdas em contêineres extras (lento no laptop). |
| Step Functions orquestrando tudo | Fora do Always Free em volume relevante (cobra por transição de estado) e acopla o fluxo ao AWS real, quebrando o ambiente de testes local. Fica listado como "o que eu faria em produção". |
| Fargate desde já | Não é gratuito. Guardado para o roadmap. |

## Consequências

- (+) Controle total de concorrência (semáforo no consumer) e do *visibility timeout* via heartbeat.
- (+) Playwright instalado de forma convencional; imagem Docker única para dev e produção.
- (+) A Lambda continua pequena, barata e testável com `moto`.
- (−) Alguém precisa hospedar o worker; na demo ele roda na máquina do dev (aceitável para o portfólio).
- (−) Mais uma peça operacional (liveness, shutdown gracioso) — tratada na Sprint 2 (SIGTERM, heartbeat, DLQ).

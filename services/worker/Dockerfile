# syntax=docker/dockerfile:1.7
# Contexto de build = raiz do monorepo (precisa de packages/contracts):
#   docker build -f services/worker/Dockerfile -t selfheal-worker .

# ---- estágio 1: dependências Python em um venv isolado (sem ferramentas de build no estágio final) ----------------
FROM python:3.12-slim-bookworm AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY services/worker/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt

# ---- estágio 2: runtime enxuto, usuário não-root, Chromium do Playwright instalado ---------------------------------
FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    HOME=/tmp \
    BROWSER_NO_SANDBOX=1

COPY --from=builder /opt/venv /opt/venv

# Bibliotecas de sistema do Chromium (apt) + o próprio Chromium, em caminho legível pelo usuário não-root.
# Passos separados e `python -m playwright` (não depende do PATH): se algum falhar, o log aponta qual.
# O driver Node do Playwright precisa de libatomic1 antes mesmo de `install-deps` rodar.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1
RUN python -m playwright install-deps chromium
RUN python -m playwright install chromium \
 && chmod -R a+rX /opt/pw-browsers \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin worker

WORKDIR /app
COPY packages/contracts/python/selfheal_contracts ./selfheal_contracts
COPY services/worker/src/worker ./worker

USER 10001
# SIGTERM (docker stop) inicia o shutdown gracioso: para de receber e conclui os jobs em andamento.
STOPSIGNAL SIGTERM
ENTRYPOINT ["python", "-m", "worker"]

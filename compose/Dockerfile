# =============================================================================
# CentralOps multi-stage image with Cython-compiled backend.
#
# Pipeline:
# frontend-deps  → frontend-build      (npm ci + Vite)
# backend-deps   → backend-compile     (Cython compiles app/*.py → app/*.so)
# → backend-test        (pytest sweep against the .so tree;
# build aborts on any failure)
# → final               (slim image; ships .so only, no .py
# source for compiled subtrees)
#
# Why: the final image is what gets distributed (on-prem or registry).
# Anyone who pulls it can ``docker run -it ... sh`` and inspect /app.
# Compiling the IP-bearing modules (collectors, services, providers,
# routers, core) to .so means a casual reader sees no Python source
# for those — only ELF binaries. Models/schemas/main.py stay as .py
# (low-IP-value, high metaclass/introspection risk).
#
# Build gate: ``final`` COPYs from ``backend-test``, so ``docker build``
# fails if the test sweep fails — there is no path to a released image
# whose compiled tree breaks behavior.
# =============================================================================

# ── Stage 1: Frontend dependencies ───────────────────────────────────────────
# `package-lock.json` é a fonte da verdade (não há `pnpm-lock.yaml` no repo).
# `npm ci` instala EXATAMENTE o que o lockfile trava — o `pnpm install
# --no-frozen-lockfile` anterior não tinha lockfile pnpm nenhum pra respeitar
# e resolvia semver fresco a cada build, podendo divergir do que o CI (que
# roda `npm ci`) testou. `package.json`+`package-lock.json` são copiados ANTES
# do resto do código para preservar o cache de camada: só re-executa `npm ci`
# quando uma dependência muda, não a cada edição de fonte.
FROM node:20 AS frontend-deps
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

# ── Stage 2: Frontend build ──────────────────────────────────────────────────
FROM frontend-deps AS frontend-build
ARG VITE_BACKEND_URL=/api
ENV VITE_BACKEND_URL=${VITE_BACKEND_URL}
COPY frontend/ .
RUN npm run build

# ── Stage 3: Backend runtime dependencies ────────────────────────────────────
# Slim image; produces the site-packages that the test/final stages reuse.
FROM python:3.11-slim AS backend-deps
WORKDIR /app
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# INSTALL_OTEL: bakeia os extras OTel (requirements-otel.txt) na imagem por
# padrão, para a imagem PUBLICADA suportar observabilidade "plug and play"
# (no-op em runtime quando OTEL_ENABLED=false → zero overhead). Build com
# --build-arg INSTALL_OTEL=false para uma imagem mínima sem opentelemetry-*.
ARG INSTALL_OTEL=true
# INSTALL_SINKS: mesma razão do INSTALL_OTEL, e o motivo é concreto. O catálogo
# de destinos oferece 17 kinds, mas 3 deles (s3, security_lake, chronicle)
# importam SDK que só existia em requirements-sinks.txt, que a imagem nunca
# instalava. O operador escolhia S3 na galeria e recebia "aioboto3 não
# instalado". Oferecer o que a imagem não entrega é pior que não oferecer.
#
# aiokafka já estava no lock, então kafka sempre funcionou. São exatamente
# estes três que ficavam de fora.
#
# Build com --build-arg INSTALL_SINKS=false para imagem mínima (o registro dos
# kinds continua; a indisponibilidade passa a ser reportada pelo catálogo, ver
# ``DestinationRegistration.requires_modules``).
ARG INSTALL_SINKS=true
COPY backend/requirements.txt backend/requirements.lock* backend/requirements-otel.txt backend/requirements-sinks.txt ./
RUN if [ -f requirements.lock ]; then \
      pip install --no-cache-dir -r requirements.lock; \
    else \
      pip install --no-cache-dir -r requirements.txt; \
    fi
RUN if [ "$INSTALL_OTEL" = "true" ]; then \
      pip install --no-cache-dir -r requirements-otel.txt; \
    fi
RUN if [ "$INSTALL_SINKS" = "true" ]; then \
      pip install --no-cache-dir -r requirements-sinks.txt; \
    fi
# Ferramentas de build que VÊM na imagem base (não estão no lock) e que o Trivy
# acusa como HIGH no site-packages copiado para a imagem final: força as versões
# CORRIGIDAS. wheel CVE-2026-24049 (escalada via wheel malicioso) → 0.46.2;
# jaraco.context CVE-2026-23949 (path traversal em tar) → 6.1.0.
RUN pip install --no-cache-dir --upgrade "setuptools>=78.1.1" "wheel>=0.46.2" "jaraco.context>=6.1.0"

# ── Stage 4: Cython compile ──────────────────────────────────────────────────
# Bullseye (not slim) — Cython needs gcc/g++/python3-dev to build .so.
# Source layout preserved as /build/backend/... so the compiled modules
# can be imported as either ``app.X`` (final image, cwd=/app) or as
# ``backend.app.X`` (test stage, cwd=/build, used by the test suite).
FROM python:3.11-bullseye AS backend-compile
WORKDIR /build
COPY backend/requirements-build.txt /tmp/requirements-build.txt
# Pull runtime site-packages so any compile-time import probe (decorators,
# typing) can resolve — does not bloat this stage's image, it is discarded.
COPY --from=backend-deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
RUN pip install --no-cache-dir -r /tmp/requirements-build.txt
# ccache ANTES do COPY do código: camada estável, nunca re-executa por PR.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ccache \
 && rm -rf /var/lib/apt/lists/*
COPY backend/ ./backend/
COPY compose/cython-build.sh /usr/local/bin/cython-build.sh
# Compilação INCREMENTAL. Qualquer arquivo de backend/ que mude invalida esta
# camada inteira — antes isso recompilava os ~240 módulos do zero (8-10 min por
# PR). Dois caches por CONTEÚDO, montados fora da imagem (não entram em camada
# nenhuma, então não mudam o artefato):
#   - Cython ``cache=``: o ``.c`` de um ``.py`` inalterado sai do cache;
#   - ccache: o ``.o`` de um ``.c`` inalterado sai do cache.
# Só módulo de fato alterado paga gcc. Os caches vivem no estado do builder
# BuildKit. No CI o builder do runner hospedado nasce vazio a cada job, então o
# ci.yml guarda os dois diretórios no actions/cache e os injeta aqui pelos
# ``id``s abaixo (renomeou um ``id``, renomeie o ``cache-map`` do ci.yml). Num
# builder sem cache eles começam vazios e o resultado é IDÊNTICO, só mais lento.
# ``ccache -z`` antes do compile: sem ele o resumo do fim somava todos os runs
# que já passaram pelo cache e não dizia nada sobre ESTE.
RUN --mount=type=cache,id=centralops-ccache,target=/root/.ccache \
    --mount=type=cache,id=centralops-cython,target=/root/.cython-cache \
    chmod +x /usr/local/bin/cython-build.sh \
 && CCACHE_DIR=/root/.ccache ccache -z >/dev/null \
 && CC="ccache gcc" CCACHE_DIR=/root/.ccache CCACHE_MAXSIZE=3G \
    CYTHON_CACHE_DIR=/root/.cython-cache \
    BUILD_ROOT=/build/backend /usr/local/bin/cython-build.sh \
 && ccache --show-stats --verbose 2>/dev/null | grep -Ei "hit|miss|cache size" || true

# ── Stage 5: Compiled-image test sweep ───────────────────────────────────────
# Runs the 127-file pytest suite against the .so tree. Build fails on any
# regression — there is no path to ``final`` without this stage succeeding.
# Discarded from the final image graph (only its existence as a build
# dependency matters; nothing here is COPYed into the runtime image).
FROM python:3.11-slim AS backend-test
WORKDIR /build
COPY --from=backend-deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# pytest-xdist SÓ neste estágio (o ``final`` copia o venv de ``backend-deps``,
# não daqui). Camada estável: vem antes do código.
RUN pip install --no-cache-dir "pytest-xdist==3.8.0"
COPY --from=backend-compile /build/backend ./backend
# Top-level scripts/ contains reencrypt_secrets.py (a one-shot CLI), and
# backend/tests/test_reencrypt_secrets_script.py imports it as a bare
# module. Copy it here so the test resolves; not shipped to ``final``.
COPY scripts ./scripts
# test_e5_bulkhead.py::test_compose_dispatcher_consumes_all_shards lê
# ``parents[4]/compose/docker-compose.yml`` (= /build/compose/...) p/ machine-
# enforce o contrato dispatcher -Q ↔ shards. O stage só copiava backend/ →
# FileNotFoundError quebrava o gate (pré-existente em main). Copia o compose
# p/ o gate rodar no .so tree também. NÃO vai p/ ``final``.
COPY compose/docker-compose.yml ./compose/docker-compose.yml
COPY compose/cython-tests.sh /usr/local/bin/cython-tests.sh
RUN chmod +x /usr/local/bin/cython-tests.sh && /usr/local/bin/cython-tests.sh

# ── Stage 6: Final runtime image — API  ─────────────────────────
# Slim Python, uvicorn PURO. NÃO embarca mais nginx nem o SPA (dist) — isso
# foi para a imagem `frontend` (stage 7). Workers Celery rodam desta mesma
# imagem (build-once/run-many), só trocando o command/entrypoint. Backend code
# em /app (layout achatado que ``app.main:app`` / ``app.collectors.celery_app``
# esperam).
FROM python:3.11-slim AS final
WORKDIR /app

# curl: healthcheck do container (probe /readyz no uvicorn :8000). openssl:
# fallback de geração da APP_MASTER_KEY (start-api.sh) em dev. gettext-base e
# nginx saíram — não há mais nginx nesta imagem .
# apt-get upgrade: aplica patches de SO da base (Trivy-gate) — ex. libssh2-1t64
# CVE-2026-55200/CVE-2026-7598 (HIGH, fixáveis). Sem isso, os pacotes ficam na
# versão da imagem base mesmo após o apt-get install.
#
# SECURITY_EPOCH existe para INVALIDAR a camada abaixo. Sem ele o
# ``apt-get upgrade`` é uma promessa que o cache não cumpre: esta camada vem
# ANTES de qualquer COPY do nosso código, então nada no repositório a invalida,
# e o ``cache-to: type=gha,mode=max`` dos workflows a reusa indefinidamente —
# congelada nas versões de pacote do dia em que foi construída. Enquanto isso o
# Debian publica ``+debNuM`` e o Trivy-gate, que só roda no publish, acorda
# semanas depois bloqueando o release com CVE que o upgrade já resolveria.
# Foi o que travou o 2.11.0: 13 CVEs (3 CRITICAL) em gzip, libpcre2, libsqlite3,
# libssh2 e perl-base, todos com correção publicada e nenhum vindo do nosso
# código. O CI passa o run_id, então RE-RODAR o job puxa os patches do dia.
ARG SECURITY_EPOCH=dev
RUN echo "security epoch: ${SECURITY_EPOCH}" && \
    apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends openssl curl && \
    rm -rf /var/lib/apt/lists/*

# Ferramentas de empacotamento do Python do SISTEMA (/usr/local, da imagem base)
# que o Trivy acusa como HIGH: wheel CVE-2026-24049 e jaraco.context CVE-2026-23949
# (vendado no setuptools). O runtime usa /opt/venv, mas o scanner varre o FS todo
# — então corrigimos a cópia do sistema também. `python` aqui ainda é /usr/local
# (o PATH do venv só entra abaixo).
RUN python -m pip install --no-cache-dir --upgrade pip "setuptools>=78.1.1" "wheel>=0.46.2"

COPY --from=backend-deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# IMPORTANT: COPY from backend-test, not backend-compile. This wires the
# pytest sweep as a build-time gate — Docker BuildKit only reaches this
# COPY after backend-test exits 0.
# We copy from /build/backend (preserved layout) into /app (flattened
# layout used at runtime). The trailing slash on the source path is the
# key bit: it copies CONTENTS of /build/backend into /app.
COPY --from=backend-test /build/backend/ /app/

# Drop test artifacts and Python-source-only files that should not ship.
# /app/.venv: o venv de DEV (backend/.venv, py3.12) vaza para o contexto porque o
# .dockerignore só exclui `.venv` na raiz, não `backend/.venv`. Ele incha a imagem
# e injeta CVEs (msgpack 1.2.0). NÃO é usado em runtime (o app roda de /opt/venv).
RUN rm -rf /app/tests /app/conftest.py /app/pytest.ini /app/scripts \
           /app/requirements.txt /app/requirements.lock /app/requirements-build.txt \
           /app/.venv /app/.pytest_cache /app/.mypy_cache /app/.ruff_cache \
    && find /app/app -type d -name tests -prune -exec rm -rf {} + \
    && find /app -depth -type d -name '__pycache__' -exec rm -rf {} +

COPY scripts/start-api.sh /usr/local/bin/start-api.sh
COPY scripts/start-collector.sh /usr/local/bin/start-collector.sh
COPY scripts/cops-celery.sh /usr/local/bin/cops-celery
RUN sed -i 's/\r$//' /usr/local/bin/start-api.sh /usr/local/bin/start-collector.sh /usr/local/bin/cops-celery \
    && chmod +x /usr/local/bin/start-api.sh /usr/local/bin/start-collector.sh /usr/local/bin/cops-celery

# Remove o pip da imagem de RUNTIME. Nada aqui o usa — os entrypoints chamam
# uvicorn/celery direto de /opt/venv/bin — e mantê-lo custa duas coisas:
#
#  1. CVEs que não temos como corrigir. O pip VENDORIZA cópias de bibliotecas em
#     ``pip/_vendor/`` e as declara em ``pip/_vendor/vendor.txt``, que o Trivy lê
#     como se fossem pacotes instalados: hoje ``msgpack==1.1.2``
#     (GHSA-6v7p-g79w-8964) e ``setuptools==70.3.0`` (CVE-2025-47273), ambos HIGH.
#     A versão é escolhida pelo pip upstream — não há pin nosso que resolva, e os
#     setuptools de verdade da imagem estão em 83.0.0.
#  2. Superfície de ataque: um pip presente transforma execução de código
#     arbitrário em instalação de pacote arbitrário.
#
# Se algum dia um entrypoint precisar instalar algo em runtime, isto tem de ser
# revisto — mas instalar pacote em produção não deveria ser um requisito.
RUN python -m pip uninstall -y pip 2>/dev/null || true; \
    rm -rf /opt/venv/lib/python3.11/site-packages/pip \
           /opt/venv/lib/python3.11/site-packages/pip-*.dist-info \
           /opt/venv/bin/pip /opt/venv/bin/pip3 /opt/venv/bin/pip3.11 \
           /usr/local/lib/python3.11/site-packages/pip \
           /usr/local/lib/python3.11/site-packages/pip-*.dist-info \
           /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.11

# roda NON-ROOT (uid 10001, grupo 0 — compatível com runAsNonRoot
# do k8s e plataformas de uid arbitrário/OpenShift). Em prod a APP_MASTER_KEY vem
# do env e o DB é Postgres, então a API/worker NÃO escreve no volume. /app/data e
# o dir de logs são chown'd + g=u para que volumes nomeados NOVOS herdem a posse
# (dev SQLite/keygen seguem funcionando como non-root); volumes já existentes
# root-owned não são tocados, mas a API non-root não os escreve em prod (env key).
RUN useradd -r -u 10001 -g root -s /usr/sbin/nologin -d /app appuser \
    && mkdir -p /app/data /var/log/centralops/collectors /var/lib/centralops/syslog-spool \
    && chown -R 10001:0 /app /var/log/centralops/collectors /var/lib/centralops/syslog-spool \
    && chmod -R g=u /app /var/log/centralops/collectors /var/lib/centralops/syslog-spool
USER 10001

EXPOSE 8000
HEALTHCHECK NONE
# uvicorn como PID 1 (start-api.sh faz exec) → SIGTERM drena nativamente (O4).
CMD ["/usr/local/bin/start-api.sh"]

# ── Stage 7: Frontend runtime image  ──────────────
# nginx servindo o SPA estático (Vite dist) + reverse-proxy de /api → a API
# (uvicorn) via ${API_UPSTREAM}. Base nginx-unprivileged: roda NON-ROOT (uid 101)
# por design, escutando em 8080/8443 (portas altas — non-root não bind <1024).
# As portas do host (3000/3443) são mapeadas para 8080/8443 no compose.
# Release de UI desacoplado do backend: mudar a UI re-publica SÓ esta imagem.
FROM nginxinc/nginx-unprivileged:alpine AS frontend
USER root
# gettext = envsubst (render dos templates com lista explícita de vars);
# openssl = self-signed em ENABLE_HTTPS sem cert fornecido.
# apk upgrade: puxa os patches de OS-CVE da base (ex.: c-ares) — o Trivy gate
# barra HIGH/CRITICAL COM fix disponível, então mantemos os pacotes atualizados.
# SECURITY_EPOCH: mesma razão do estágio `final` — sem invalidar, esta camada
# fica congelada no cache e o `apk upgrade` nunca volta a rodar.
ARG SECURITY_EPOCH=dev
RUN echo "security epoch: ${SECURITY_EPOCH}" && \
    apk upgrade --no-cache && apk add --no-cache gettext openssl
COPY --from=frontend-build /app/dist/ /usr/share/nginx/html/
RUN mkdir -p /etc/nginx/templates /etc/nginx/ssl /etc/nginx/conf.d \
    && chown -R 101:0 /etc/nginx/ssl /etc/nginx/conf.d /usr/share/nginx/html \
    && chmod -R g=u /etc/nginx/ssl /etc/nginx/conf.d
COPY frontend/nginx.single.conf /etc/nginx/templates/nginx.http.conf.template
COPY frontend/nginx.single.https.conf /etc/nginx/templates/nginx.https.conf.template
COPY scripts/start-frontend.sh /usr/local/bin/start-frontend.sh
RUN sed -i 's/\r$//' /usr/local/bin/start-frontend.sh && chmod +x /usr/local/bin/start-frontend.sh
USER 101
EXPOSE 8080 8443
HEALTHCHECK NONE
CMD ["/usr/local/bin/start-frontend.sh"]

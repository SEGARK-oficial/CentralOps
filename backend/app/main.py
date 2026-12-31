import logging
import uuid
from contextlib import asynccontextmanager
import json

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import os

from .core import auth as app_auth
from .core.config import settings
from .core import api_tracing
from .core.logging_config import attach_redaction, configure_logging, set_correlation_id
from .db import models  # noqa: F401
from .db.database import SessionLocal
# Force Celery singleton instantiation in the FastAPI process so that any
# ``@shared_task`` ``.delay()`` call resolves the configured broker (Redis)
# instead of falling back to ``amqp://guest@localhost:5672`` (Celery's
# default app). The collector worker entrypoint imports this module via
# ``celery -A backend.app.collectors.celery_app worker`` and Beat does the
# same — but the API process never imported it before, so producers
# silently used Celery's default app and tasks went to a broker no one
# was listening on. See diagnóstico Erro A (Sophos partner sync).
from .collectors.celery_app import celery_app  # noqa: F401
from .collectors import otel_metrics
from .mcp.gateway import MCP_ENDPOINT_PATH, McpGateway, mcp_runtime
from .routers import (
    agent_ingest, agents, api_tokens, auth, aws_collector_identity, backfill, collector_config, collectors, config_bundle,
    dashboard, destinations, detections, drift, emails, enrichment, enrichment_config, health, history, identity_config,
    ingest, integration_daily_counts, integrations, internal, iris, mappings, mcp_config, ocsf, organizations, pipeline_health, providers,
    quarantine, queries, rest_connectors, results, routes, scheduled_queries,
    service_accounts, source_catalog, sso,
    syslog_sources,
)
from .services.audit import AuditService
from .services.scheduler import start_scheduler  # no-op (migrado para Celery Beat)


log_level = logging.DEBUG if settings.DEBUG_REQUESTS else logging.INFO
configure_logging(
    level=log_level,
    enable_wazuh_jsonl=settings.LOGGING_WAZUH_JSONL_ENABLED,
    wazuh_jsonl_path=settings.LOGGING_WAZUH_JSONL_PATH,
)

if settings.DEBUG_REQUESTS:
    debug_handler = logging.FileHandler("debug_requests.log")
    debug_handler.setLevel(logging.DEBUG)
    debug_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    # Formatter de texto puro: ``attach_redaction`` o envolve e redige a saída.
    attach_redaction(debug_handler)
    logging.getLogger().addHandler(debug_handler)

# o init de schema NÃO roda mais no import (schema-no-import
# impedia ``api`` em replicas>1 e acoplava o boot). Agora é etapa explícita —
# os entrypoints rodam ``python -m app.db.migrate`` ANTES de subir a app. Os
# testes garantem o schema via fixture de sessão no conftest. Ver app/db/migrate.py.
AUDIT_SKIP_PATHS = {
    "/api/auth/bootstrap",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/auth/status",
}
AUDIT_REDACTED_FIELDS = {
    # ── Secrets (sempre redactar) ──────────────────────────────────────
    "api_password",
    "api_username",
    "api_key",
    "authorization",
    "access_token",
    "bearer",
    "client_secret",
    "cookie",
    "indexer_password",
    "indexer_username",
    "manager_api_password",
    "manager_api_username",
    "master_key",
    "password",
    "refresh_token",
    #: campo write-only de ``POST/PATCH /collectors/enrichment/sources`` — a
    #: credencial em claro trafega UMA vez e não pode ficar no audit_logs.
    "secret",
    "secret_ref",
    "session",
    "smtp_password",
    "token",
    # ── Identificadores PII / cross-vendor (defense-in-depth) ──────────
    # Não são secrets, mas combinados com timestamp/IP no audit log
    # geram fingerprint do estoque de tenants. Em uma imagem pública +
    # log shipping para SIEM externo, vale redactar.
    "client_id",
    #: Access Key ID da identidade AWS do coletor (/api/aws/collector-identity).
    "access_key_id",
    "external_id",
    "iris_customer_id",
    "tenant_id",
}

#: SUFIXOS de nome de campo que denunciam credencial, independente do prefixo.
#:
#: A lista acima é de igualdade exata, e por isso perdia todo nome composto que
#: ninguém tinha previsto. Caso real: ``hec_token`` (destino Splunk HEC) não
#: estava lá, e ``token`` estar não ajudava, porque a comparação é exata. O
#: token inteiro ia para ``audit_logs.request_payload`` em texto claro.
#:
#: Trocar igualdade por sufixo fecha a classe em vez do caso. Todo
#: ``<qualquer_coisa>_token``, ``_password``, ``_secret``, ``_key``,
#: ``_credential`` e ``_passphrase`` passa a ser redactado sem precisar que
#: alguém lembre de cadastrar o campo novo.
#:
#: O custo é redactar um campo inofensivo cujo nome termine assim. Para uma
#: trilha de auditoria, redactar demais é erro barato e vazar é caro.
AUDIT_REDACTED_SUFFIXES = (
    "_token",
    "_password",
    "_secret",
    "_key",
    "_credential",
    "_credentials",
    "_passphrase",
    "_apikey",
    "_api_key",
)


def _e_campo_sensivel(key: str) -> bool:
    """Nome de campo denuncia credencial? Igualdade exata OU sufixo conhecido."""
    k = key.lower()
    return k in AUDIT_REDACTED_FIELDS or k.endswith(AUDIT_REDACTED_SUFFIXES)


def _redact_audit_payload(value):
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if _e_campo_sensivel(str(key)):
                redacted[key] = "[REDACTED]"
            else:
                redacted[key] = _redact_audit_payload(item)
        return redacted
    if isinstance(value, list):
        return [_redact_audit_payload(item) for item in value]
    return value


def _compact_json(value) -> str:
    serialized = json.dumps(value, ensure_ascii=False)
    if len(serialized) <= 4000:
        return serialized
    return f"{serialized[:4000]}... [truncated]"


def _serialize_request_payload(request: Request, body: bytes) -> str | None:
    payload = {}

    if request.query_params:
        query_payload = {}
        for key, value in request.query_params.multi_items():
            existing = query_payload.get(key)
            if existing is None:
                query_payload[key] = value
            elif isinstance(existing, list):
                existing.append(value)
            else:
                query_payload[key] = [existing, value]
        payload["query"] = _redact_audit_payload(query_payload)

    if body:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        parsed_body = None
        if not content_type or content_type == "application/json" or content_type.endswith("+json"):
            try:
                parsed_body = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed_body = None

        if parsed_body is None:
            payload["body"] = {"_omitted": f"unsupported content type: {content_type or 'unknown'}"}
        else:
            payload["body"] = _redact_audit_payload(parsed_body)

    if not payload:
        return None
    if set(payload.keys()) == {"body"}:
        return _compact_json(payload["body"])
    return _compact_json(payload)


async def _capture_request_payload(request: Request) -> tuple[Request, str | None]:
    body = b""
    try:
        body = await request.body()
    except Exception:
        body = b""

    body_sent = False

    async def receive():
        nonlocal body_sent
        if body_sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        body_sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    rebound_request = Request(request.scope, receive)
    return rebound_request, _serialize_request_payload(rebound_request, body)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ``start_scheduler()`` virou no-op: o scheduler de ``ScheduledQuery``
    # agora roda como tasks Celery em ``backend.app.collectors.scheduler_tasks``
    # disparadas pelo Beat (serviço ``collector-beat`` no docker-compose).
    # Chamada preservada só para log informativo — pode remover com segurança.
    start_scheduler()
    # Edição mal-configurada: licença paga concede multi_tenant/reseller mas
    # o pacote centralops_ee não ativou (sem scope resolver) → serviria FLAT em silêncio.
    # ``/readyz`` já falha (503) nesse caso; logamos AQUI no boot p/ o operador ver de
    # imediato nos logs de startup, sem depender do primeiro poll da probe.
    try:
        from .core import edition as _edition

        _integrity = _edition.enterprise_integrity_problem()
        if _integrity:
            logging.getLogger(__name__).error(
                "edição Enterprise MAL-CONFIGURADA — %s; /readyz falhará até o "
                "centralops_ee ativar (o app está servindo em modo FLAT).",
                _integrity,
            )
    except Exception:  # noqa: BLE001 — nunca bloquear o boot por causa do check
        logging.getLogger(__name__).debug(
            "check de integridade de edição no boot falhou (não-fatal)", exc_info=True
        )
    # Traces da API (opt-in): o provider nasce AQUI, por processo; o middleware já
    # foi instalado no import (``api_tracing.instrument_app``).
    try:
        api_tracing.start()
    except Exception:  # noqa: BLE001 — telemetria nunca bloqueia o boot
        logging.getLogger(__name__).warning("traces da API indisponíveis", exc_info=True)
    # Contadores da ingestão HTTP: sem isto eles só existiam nos processos de coleta.
    # No-op com o OTel desligado; nunca levanta.
    otel_metrics.init_metrics()
    # Servidor MCP embutido: os gerenciadores de sessão do SDK vivem no
    # lifespan (task group). Ficar "pronto" não significa "exposto" — o gate
    # em /api/mcp lê o toggle do banco a cada requisição.
    try:
        async with mcp_runtime(app) as runtime:
            app.state.mcp_runtime = runtime
            try:
                yield
            finally:
                app.state.mcp_runtime = None
    finally:
        api_tracing.stop()
        otel_metrics.shutdown()


app = FastAPI(
    title="CentralOps",
    lifespan=lifespan,
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)
# No-op com OTEL_API_TRACING_ENABLED desligado (default).
api_tracing.instrument_app(app)


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    """Lê X-Correlation-Id do request ou gera novo UUID v4.

    Propaga o CID via contextvar para que todos os logs emitidos durante
    o processamento do request incluam ``correlation_id``. O mesmo valor
    é devolvido no header ``X-Correlation-Id`` da response.

    Declarado ANTES dos demais middlewares para executar por último em
    request (o último ``@app.middleware`` declarado executa primeiro).
    """
    cid = request.headers.get("X-Correlation-Id") or str(uuid.uuid4())
    set_correlation_id(cid)
    try:
        response = await call_next(request)
        response.headers["X-Correlation-Id"] = cid
        return response
    finally:
        set_correlation_id(None)


@app.middleware("http")
async def request_locale_middleware(request: Request, call_next):
    """Resolve the request's UI language.

    The SPA sends the active locale on every API call via ``Accept-Language``.
    We parse it once into a contextvar so localized ApiError messages
    and emails render in the user's language for EVERY client — not just the SPA.
    Operational logs stay English.
    """
    from .core.request_locale import parse_accept_language, set_locale

    set_locale(parse_accept_language(request.headers.get("Accept-Language")))
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Adiciona headers de segurança padrão a todas as respostas.

    Adicionado ANTES do audit middleware (em Starlette o último @middleware
    declarado é o primeiro executado em request e último em response, logo este
    middleware envolve o audit_api_requests na cadeia de execução).

    - X-Content-Type-Options, X-Frame-Options, Referrer-Policy,
      Permissions-Policy: presentes em todos os ambientes.
    - Strict-Transport-Security (HSTS): somente em produção.
    - Content-Security-Policy: strict em produção, permissivo em dev
      (Vite + React DevTools usam unsafe-eval e ws:// para HMR).
    """
    response = await call_next(request)

    # Headers universais
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

    # HSTS somente em produção (HTTP não tem efeito; em dev pode atrapalhar)
    if settings.APP_ENV == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    # CSP — strict em produção, permissivo em dev
    if settings.APP_ENV == "production":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
    else:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self' ws://localhost:* http://localhost:*; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self' ws://localhost:* http://localhost:*"
        )

    return response


@app.middleware("http")
async def audit_api_requests(request: Request, call_next):
    if not request.url.path.startswith("/api") or request.method == "OPTIONS":
        return await call_next(request)
    # O gateway MCP audita por si: uma linha ``mcp.tool_call`` por ferramenta
    # (com nome, resultado e duração) e ``mcp.denied`` nas recusas — mais as
    # linhas normais das chamadas REST internas que cada ferramenta faz. Uma
    # linha genérica por POST JSON-RPC aqui seria ruído (initialize,
    # tools/list) e ainda leria o corpo inteiro para um payload que o
    # transporte do SDK já limita.
    if request.url.path == MCP_ENDPOINT_PATH:
        return await call_next(request)
    # Ingestão push: o corpo é log do cliente e chega em alto volume. Auditar
    # gravaria uma linha por lote, com trecho do conteúdo, e leria o corpo
    # inteiro antes de autenticar o token.
    if ingest.DATA_PATH_RE.fullmatch(request.url.path):
        return await call_next(request)

    request, request_payload = await _capture_request_payload(request)

    try:
        response = await call_next(request)
    except Exception as exc:
        if request.url.path not in AUDIT_SKIP_PATHS:
            db = SessionLocal()
            try:
                try:
                    AuditService(db).log_request(
                        request,
                        user=None,
                        user_id=getattr(request.state, "authenticated_user_id", None),
                        username=getattr(request.state, "authenticated_username", None),
                        user_role=getattr(request.state, "authenticated_user_role", None),
                        status_code=500,
                        request_payload=request_payload,
                        detail=f"Unhandled error: {type(exc).__name__}",
                    )
                except Exception as audit_exc:
                    logging.getLogger(__name__).warning("Failed to write audit log: %s", audit_exc)
            finally:
                db.close()
        raise

    if request.url.path not in AUDIT_SKIP_PATHS:
        db = SessionLocal()
        try:
            try:
                AuditService(db).log_request(
                    request,
                    user=None,
                    user_id=getattr(request.state, "authenticated_user_id", None),
                    username=getattr(request.state, "authenticated_username", None),
                    user_role=getattr(request.state, "authenticated_user_role", None),
                    status_code=response.status_code,
                    request_payload=request_payload,
                )
            except Exception as audit_exc:
                logging.getLogger(__name__).warning("Failed to write audit log: %s", audit_exc)
        finally:
            db.close()

    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Localized, coded API errors.
from .core.errors import ApiError, api_error_handler  # noqa: E402

app.add_exception_handler(ApiError, api_error_handler)

protected_api = [Depends(app_auth.require_authenticated_user)]

# Probes liveness/readiness — públicas, sem prefixo /api, sem
# auth. Incluídas ANTES do catch-all do SPA para que /livez e /readyz vençam
# o roteamento. O healthcheck do container bate direto no uvicorn (:8000).
app.include_router(health.router)

app.include_router(auth.router, prefix="/api")
app.include_router(sso.router, prefix="/api")  # SSO Entra — público (sem auth)
# New multi-integration routers
app.include_router(backfill.router, prefix="/api", dependencies=protected_api)
app.include_router(dashboard.router, prefix="/api", dependencies=protected_api)
app.include_router(organizations.router, prefix="/api", dependencies=protected_api)
app.include_router(iris.router, prefix="/api", dependencies=protected_api)
app.include_router(pipeline_health.router, prefix="/api", dependencies=protected_api)
# ANTES de integrations: ``/{integration_id}`` capturaria ``/daily-counts`` (422).
app.include_router(
    integration_daily_counts.router, prefix="/api", dependencies=protected_api
)
app.include_router(ocsf.router, prefix="/api", dependencies=protected_api)
app.include_router(integrations.router, prefix="/api", dependencies=protected_api)
# Internal service-to-service router — auth via X-Internal-Api-Key, NOT cookie/session.
app.include_router(internal.router, prefix="/api")
# Push-ingestion — o POST /api/ingest/{stream} autentica por TOKEN de
# ingestão (não por sessão), por isso fica FORA de ``protected_api``. As rotas de
# gestão de token aplicam ``require_admin_user`` por-rota.
app.include_router(ingest.router, prefix="/api")
# Registro, eventos e sinal dos agentes de borda: autenticam pela credencial do agente.
app.include_router(agent_ingest.router, prefix="/api")
app.include_router(agents.router, prefix="/api", dependencies=protected_api)
# Receptor syslog nativo: cadastro de fontes (CIDR → integração) e teste de linha.
app.include_router(syslog_sources.router, prefix="/api", dependencies=protected_api)
app.include_router(results.router, prefix="/api", dependencies=protected_api)
app.include_router(history.router, prefix="/api", dependencies=protected_api)
app.include_router(queries.router, prefix="/api", dependencies=protected_api)
app.include_router(scheduled_queries.router, prefix="/api", dependencies=protected_api)
# query-jobs (federated search) + correlation-rules are an
# Enterprise lock — their routers ship in centralops_ee and mount via activate(app).
# detections STAYS in the Community core (the scheduler also emits Detections; triage
# is base SOC). The QUERY_RUN/QUERY_SAVE permissions remain in the Core auth matrix.
app.include_router(detections.router, prefix="/api", dependencies=protected_api)
app.include_router(collectors.router, prefix="/api", dependencies=protected_api)
app.include_router(collector_config.router, prefix="/api", dependencies=protected_api)
app.include_router(destinations.router, prefix="/api", dependencies=protected_api)
# Enriquecimento em stream (ADR-LOCAL-0002): catálogo plugin-driven + tabelas do
# cliente e políticas versionadas, ambas ORG-ESCOPADAS (não existe recurso global).
app.include_router(enrichment.router, prefix="/api", dependencies=protected_api)
# Registrado DEPOIS de ``enrichment.router`` de propósito. Ambos vivem sob
# ``/collectors/enrichment``; se este viesse antes, o prefixo mais específico
# ``/config`` ainda resolveria, mas a ordem explícita documenta que não há
# colisão de rota — não existe ``/{id}`` no router de enriquecimento capaz de
# capturar "config" (as rotas com parâmetro são ``/tables/{id}`` e
# ``/policies/{id}``, em subárvores distintas).
app.include_router(
    enrichment_config.router, prefix="/api", dependencies=protected_api
)
app.include_router(destinations.lineage_router, prefix="/api", dependencies=protected_api)
app.include_router(routes.router, prefix="/api", dependencies=protected_api)
app.include_router(config_bundle.router, prefix="/api", dependencies=protected_api)
app.include_router(identity_config.router, prefix="/api", dependencies=protected_api)
# Servidor MCP embutido. O endpoint do protocolo (POST JSON-RPC, Streamable
# HTTP) é um app ASGI cru em rota EXATA — não um Mount — para que
# ``/api/mcp/config`` e ``/api/mcp/status`` (router abaixo, auditados pelo
# middleware como qualquer rota) continuem resolvendo pelo FastAPI. O
# gateway autentica por Bearer (PAT do analista) sozinho; ``protected_api``
# não se aplica porque aceitaria cookie de sessão.
app.add_route(MCP_ENDPOINT_PATH, McpGateway(app), methods=["GET", "POST", "DELETE"])
app.include_router(mcp_config.router, prefix="/api", dependencies=protected_api)
app.include_router(aws_collector_identity.router, prefix="/api", dependencies=protected_api)
app.include_router(providers.router, prefix="/api", dependencies=protected_api)
app.include_router(rest_connectors.router, prefix="/api", dependencies=protected_api)
app.include_router(source_catalog.router, prefix="/api", dependencies=protected_api)
app.include_router(mappings.router, prefix="/api", dependencies=protected_api)
app.include_router(quarantine.router, prefix="/api", dependencies=protected_api)
app.include_router(drift.router, prefix="/api", dependencies=protected_api)
app.include_router(emails.router, prefix="/api", dependencies=protected_api)
app.include_router(api_tokens.router, prefix="/api", dependencies=protected_api)
app.include_router(service_accounts.router, prefix="/api", dependencies=protected_api)

# GET /api/edition — observable edition + licensed features.
from .routers import edition as edition_api  # noqa: E402

app.include_router(edition_api.router, prefix="/api", dependencies=protected_api)

# /api/licenses — admin license activation: persist the signed token
# (encrypted) in the DB so the deploy reads it DB-first, no env editing required.
from .routers import licenses as licenses_api  # noqa: E402

app.include_router(licenses_api.router, prefix="/api", dependencies=protected_api)

# ── Enterprise edition activation ───────────────────────────
# Optional discovery seam: if the proprietary `centralops_ee` package is installed,
# it registers its routers/services/resolvers on top of the Community core (no-op
# when absent). Runs at import in the uvicorn process only, and HERE — after the
# core routers and BEFORE the SPA catch-all below — so EE /api routes are not
# shadowed by the catch-all. The Core never imports the EE beyond this guarded hook.
from .core import edition as edition_core  # noqa: E402 (after routers by design)

edition_core.activate_enterprise(app)
# Warm the edition cache at boot so feature gates and GET /api/edition are pure
# in-memory reads (no keyring file I/O on the first request). Fail-closed.
edition_core.refresh()

# Serve compiled frontend
static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "static")
if os.path.isdir(static_dir):
    assets_dir = os.path.join(static_dir, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/", include_in_schema=False)
    async def serve_index():
        return FileResponse(os.path.join(static_dir, "index.html"))

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str):
        if full_path.split("/", 1)[0] == "api":
            raise HTTPException(status_code=404, detail="Not Found")

        requested_path = os.path.abspath(os.path.join(static_dir, full_path))
        static_root = os.path.abspath(static_dir)
        try:
            is_inside_static = os.path.commonpath([static_root, requested_path]) == static_root
        except ValueError:
            is_inside_static = False

        if is_inside_static and os.path.isfile(requested_path):
            return FileResponse(requested_path)

        return FileResponse(os.path.join(static_dir, "index.html"))

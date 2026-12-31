"""Fontes syslog do receptor nativo (W3.2/W3.3) — ``/api/syslog``.

A fonte diz QUEM pode falar syslog conosco (CIDR de origem, porta/transporte de
escuta) e PARA ONDE vai (integração push + stream, decidido por conteúdo pelo
classificador). Toda validação que o receptor não pode fazer a tempo acontece
aqui, na escrita: CIDR válido e não-aberto, stream que a plataforma registra,
JMESPath que compila. O receptor recarrega a tabela a cada
``SYSLOG_SOURCE_REFRESH_S`` — não há hot-path entre esta API e ele.

Fonte com ``agent_id`` chega por um agente de borda, que autentica no lugar da rede:
aceita qualquer CIDR e só disputa origem com as outras fontes do mesmo agente.
"""

from __future__ import annotations

import ipaddress
import json
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..collectors import classify
from ..collectors import registry as collector_registry
from ..core import auth as app_auth
from ..core import tenant
from ..core.errors import ApiError
from ..db import database, models
from ..syslog.certs import load_client_cert
from ..syslog.parser import parse_syslog_line

router = APIRouter(prefix="/syslog", tags=["syslog"])

_TRANSPORTS = ("any", "udp", "tcp", "tls")


# ── schemas ────────────────────────────────────────────────────────────────

class ClassifierRule(BaseModel):
    when: str = Field(..., min_length=1, max_length=2000, description="JMESPath ou @detector")
    stream: str = Field(..., min_length=1, max_length=63)


class ClassifierConfig(BaseModel):
    rules: List[ClassifierRule] = Field(default_factory=list, max_length=50)


class SyslogSourceCreate(BaseModel):
    integration_id: int
    name: str = Field(..., min_length=1, max_length=120)
    source_cidr: str = Field(..., min_length=1, max_length=64)
    listen_port: Optional[int] = Field(None, ge=1, le=65535)
    transport: str = "any"
    default_stream: str = Field(..., min_length=1, max_length=63)
    classifier: Optional[ClassifierConfig] = None
    #: Certificado de cliente (PEM) que a fonte TLS tem de apresentar.
    client_cert_pem: Optional[str] = Field(None, max_length=16_384)
    #: Fuso IANA do equipamento; vale só para timestamp sem fuso. Vazio = UTC.
    timezone: Optional[str] = Field(None, max_length=64)
    #: Agente de borda por onde a fonte chega. null = direto no receptor.
    agent_id: Optional[int] = None
    enabled: bool = True


class SyslogSourceUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    source_cidr: Optional[str] = Field(None, min_length=1, max_length=64)
    listen_port: Optional[int] = Field(None, ge=0, le=65535)  # 0 = qualquer porta
    transport: Optional[str] = None
    default_stream: Optional[str] = Field(None, min_length=1, max_length=63)
    classifier: Optional[ClassifierConfig] = None
    client_cert_pem: Optional[str] = Field(None, max_length=16_384)  # "" ou null = deixa de exigir
    timezone: Optional[str] = Field(None, max_length=64)  # "" ou null = UTC
    agent_id: Optional[int] = None  # null = passa a chegar direto no receptor
    enabled: Optional[bool] = None


class ClientCertRead(BaseModel):
    sha256: str
    subject: str
    expires_at: datetime


class SyslogSourceRead(BaseModel):
    id: int
    organization_id: int
    integration_id: int
    platform: str
    name: str
    source_cidr: str
    listen_port: Optional[int]
    transport: str
    default_stream: str
    classifier: ClassifierConfig
    client_cert: Optional[ClientCertRead] = None
    timezone: Optional[str] = None
    agent_id: Optional[int] = None
    agent_name: Optional[str] = None
    enabled: bool
    created_at: datetime
    updated_at: datetime


class FactoryDetectorRead(BaseModel):
    name: str
    label: str
    when: str


class ClassifyTestRequest(BaseModel):
    line: str = Field(..., min_length=1, max_length=65536)
    classifier: Optional[ClassifierConfig] = None
    default_stream: Optional[str] = None


class ClassifyTestResponse(BaseModel):
    parsed: Dict[str, Any]
    stream: Optional[str]
    matched_rule: bool
    trace: List[Dict[str, Any]]


# ── helpers ────────────────────────────────────────────────────────────────

def _err(code: str, http: int, pt: str, en: str, es: str, **params: Any) -> ApiError:
    return ApiError(code, http, messages={"pt": pt, "en": en, "es": es}, params=params or None)


def _load_push_integration(db: Session, integration_id: int, user: models.AppUser) -> models.Integration:
    integ = db.get(models.Integration, integration_id)
    if integ is None:
        raise _err("syslog.integration_not_found", 404, "integração não encontrada", "integration not found", "integración no encontrada")
    tenant.require_subtree_access(user, integ.organization_id)
    reg = collector_registry.get_platform(integ.platform)
    if reg is None or reg.transport != "push":
        raise _err(
            "syslog.not_push_integration", status.HTTP_422_UNPROCESSABLE_ENTITY,
            "só integrações push (FortiGate, WEC, fonte genérica) recebem syslog",
            "only push integrations (FortiGate, WEC, generic source) accept syslog",
            "solo las integraciones push (FortiGate, WEC, fuente genérica) reciben syslog",
        )
    return integ


def _load_agent(db: Session, agent_id: int, organization_id: int, user: models.AppUser) -> models.EdgeAgent:
    agent = db.get(models.EdgeAgent, agent_id)
    if agent is None:
        raise _err("agents.not_found", 404, "agente não encontrado", "agent not found", "agente no encontrado")
    tenant.require_subtree_access(user, agent.organization_id, db)
    if agent.organization_id != organization_id:
        raise _err("syslog.agent_other_organization", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "o agente e a integração são de organizações diferentes",
                   "the agent and the integration belong to different organizations",
                   "el agente y la integración son de organizaciones diferentes")
    return agent


def _refuse_receiver_only(listen_port: Optional[int], client_cert_pem: Optional[str]) -> None:
    """Porta e certificado são da conversa com o receptor, que a fonte de agente não tem."""
    if listen_port or (client_cert_pem or "").strip():
        raise _err("syslog.not_for_agent_source", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "fonte de agente não usa porta de escuta nem certificado de cliente; quem autentica é o agente",
                   "an agent source does not use a listen port or a client certificate; the agent authenticates",
                   "la fuente de un agente no usa puerto de escucha ni certificado de cliente; quien autentica es el agente")


def _validate_cidr(raw: str, *, allow_open: bool = False) -> str:
    try:
        net = ipaddress.ip_network(str(raw).strip(), strict=False)
    except ValueError:
        raise _err("syslog.invalid_cidr", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "CIDR inválido: {cidr}", "invalid CIDR: {cidr}", "CIDR inválido: {cidr}", cidr=raw)
    if net.prefixlen == 0 and not allow_open:
        # Porta 514 não tem cabeçalho de autenticação: a rede É a credencial.
        raise _err("syslog.open_cidr", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "CIDR aberto ({cidr}) aceitaria syslog da internet inteira — restrinja à rede da fonte",
                   "open CIDR ({cidr}) would accept syslog from the whole internet — restrict it to the source network",
                   "CIDR abierto ({cidr}) aceptaría syslog de toda internet — restrínjalo a la red de la fuente", cidr=raw)
    return str(net)


def _validate_transport(t: Optional[str]) -> str:
    v = (t or "any").strip().lower()
    if v not in _TRANSPORTS:
        raise _err("syslog.invalid_transport", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "transporte inválido: {t} (use any, udp, tcp ou tls)", "invalid transport: {t} (use any, udp, tcp or tls)",
                   "transporte inválido: {t} (use any, udp, tcp o tls)", t=v)
    return v


def _validate_streams(platform: str, default_stream: str, classifier: Optional[ClassifierConfig]) -> None:
    known = set(collector_registry.supported_streams(platform))
    wanted = {default_stream, *[r.stream for r in (classifier.rules if classifier else [])]}
    missing = sorted(s for s in wanted if s not in known)
    if missing:
        raise _err("syslog.unknown_stream", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "stream(s) {streams} não existem para {platform}; crie-os antes (fonte genérica: Streams desta fonte)",
                   "stream(s) {streams} do not exist for {platform}; create them first (generic source: Streams of this source)",
                   "stream(s) {streams} no existen para {platform}; créelos antes",
                   streams=", ".join(missing), platform=platform)


def _validate_classifier(classifier: Optional[ClassifierConfig], default_stream: str) -> Optional[str]:
    cfg = classifier.model_dump() if classifier else None
    try:
        classify.compile_classifier(cfg, default_stream=default_stream)
    except classify.ClassifierError as exc:
        raise _err("syslog.invalid_classifier", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "classificador inválido: {error}", "invalid classifier: {error}", "clasificador inválido: {error}", error=str(exc))
    return json.dumps(cfg, separators=(",", ":")) if cfg and cfg.get("rules") else None


def _validate_client_cert(raw: Optional[str]) -> Optional[str]:
    if not (raw or "").strip():
        return None
    try:
        cert = load_client_cert(str(raw))
        if not cert.usable:
            raise _err("syslog.unusable_client_cert", status.HTTP_422_UNPROCESSABLE_ENTITY,
                       "o certificado está fora da validade ou não permite autenticação de cliente (clientAuth)",
                       "the certificate is outside its validity period or does not allow client authentication (clientAuth)",
                       "el certificado está fuera de vigencia o no permite la autenticación de cliente (clientAuth)")
        return cert.pem
    except ValueError:
        raise _err("syslog.invalid_client_cert", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "certificado de cliente inválido: cole um único certificado em PEM, sem a chave privada",
                   "invalid client certificate: paste a single PEM certificate, without the private key",
                   "certificado de cliente inválido: pegue un único certificado en PEM, sin la clave privada")


def _validate_timezone(raw: Optional[str]) -> Optional[str]:
    name = (raw or "").strip()
    if not name:
        return None
    # Pertinência exata, e não ``ZoneInfo(name)``: em disco que ignora caixa ele
    # aceitaria um nome que o receptor, em Linux, não encontra.
    if name not in available_timezones():
        raise _err("syslog.invalid_timezone", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "fuso inválido: {tz} (use um nome IANA, como America/Sao_Paulo)",
                   "invalid time zone: {tz} (use an IANA name, such as America/Sao_Paulo)",
                   "zona horaria inválida: {tz} (use un nombre IANA, como America/Sao_Paulo)", tz=name)
    return name


def _check_origin(db: Session, row: models.SyslogSource, user: models.AppUser) -> None:
    """A origem precisa identificar UMA integração. Chamar antes de gravar ``row``.

    Vale quando as duas disputam o mesmo tráfego e não têm certificados diferentes:

    * mesma rede, porta e transporte: empate;
    * fonte aberta dentro da rede de uma com certificado: a aberta é mais específica e
      ficaria com quem apresentasse o certificado certo;
    * pedaço da rede de uma organização que o usuário não administra: tomaria o tráfego.

    Só entre fontes do MESMO agente (ou só entre as diretas): duas redes iguais atrás de
    agentes diferentes são redes diferentes."""
    if row.client_cert_pem and row.transport != "tls":
        raise _err("syslog.client_cert_requires_tls", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "certificado de cliente só vale com transporte TLS", "a client certificate requires the TLS transport",
                   "el certificado de cliente solo vale con transporte TLS")
    if not row.enabled:
        return
    net = ipaddress.ip_network(row.source_cidr)
    others = (
        db.query(models.SyslogSource)
        .join(models.Integration, models.Integration.id == models.SyslogSource.integration_id)
        .filter(
            models.SyslogSource.enabled.is_(True), models.Integration.is_active.is_(True),
            models.SyslogSource.integration_id != row.integration_id,
            models.SyslogSource.agent_id.is_(None) if row.agent_id is None
            else models.SyslogSource.agent_id == row.agent_id,
        )
        .all()
    )
    for other in others:
        if row.client_cert_pem and other.client_cert_pem and row.client_cert_pem != other.client_cert_pem:
            continue
        other_net = ipaddress.ip_network(other.source_cidr, strict=False)
        if net.version != other_net.version or not net.overlaps(other_net):
            continue
        if row.listen_port and other.listen_port and row.listen_port != other.listen_port:
            continue
        if "any" not in (row.transport, other.transport) and row.transport != other.transport:
            continue
        clash = (net, row.listen_port, row.transport) == (other_net, other.listen_port, other.transport)
        if bool(row.client_cert_pem) != bool(other.client_cert_pem):
            opened, certified = (other_net, net) if row.client_cert_pem else (net, other_net)
            clash = opened.subnet_of(certified)
        if clash or (net.subnet_of(other_net) and not tenant.can_access_subtree(user, other.organization_id, db)):
            if row.agent_id is not None:
                raise _err("syslog.origin_in_use", status.HTTP_409_CONFLICT,
                           "a origem {cidr} já é de outra fonte deste agente", "origin {cidr} already belongs to another source of this agent",
                           "el origen {cidr} ya es de otra fuente de este agente", cidr=row.source_cidr)
            # Sem dizer de quem é a outra: pode ser de outro cliente.
            raise _err("syslog.origin_in_use", status.HTTP_409_CONFLICT,
                       "a origem {cidr} já é de outra fonte; para separar clientes com o mesmo IP, use TLS com um certificado de cliente em cada fonte (se as duas já existem, desative uma enquanto cadastra os certificados)",
                       "origin {cidr} already belongs to another source; to tell apart clients sharing an IP, use TLS with a client certificate on each source (if both already exist, disable one while adding the certificates)",
                       "el origen {cidr} ya es de otra fuente; para separar clientes con la misma IP, use TLS con un certificado de cliente en cada fuente (si ambas ya existen, desactive una mientras registra los certificados)",
                       cidr=row.source_cidr)


def _read_cert(row: models.SyslogSource) -> Optional[ClientCertRead]:
    if not row.client_cert_pem:
        return None
    cert = load_client_cert(row.client_cert_pem)
    return ClientCertRead(sha256=cert.sha256, subject=cert.subject, expires_at=cert.expires_at)


def _read(row: models.SyslogSource, platform: str, agent_name: Optional[str]) -> SyslogSourceRead:
    cfg = json.loads(row.classifier_json) if row.classifier_json else {}
    return SyslogSourceRead(
        id=int(row.id), organization_id=int(row.organization_id), integration_id=int(row.integration_id), platform=platform,
        name=row.name, source_cidr=row.source_cidr, listen_port=row.listen_port, transport=row.transport,
        default_stream=row.default_stream, classifier=ClassifierConfig(**cfg) if cfg else ClassifierConfig(),
        client_cert=_read_cert(row),
        timezone=row.timezone,
        agent_id=row.agent_id, agent_name=agent_name,
        enabled=bool(row.enabled), created_at=row.created_at, updated_at=row.updated_at,
    )


def _get_visible(db: Session, source_id: int, user: models.AppUser) -> models.SyslogSource:
    row = db.get(models.SyslogSource, source_id)
    if row is None:
        raise _err("syslog.source_not_found", 404, "fonte syslog não encontrada", "syslog source not found", "fuente syslog no encontrada")
    tenant.require_subtree_access(user, row.organization_id)
    return row


# ── catálogo de detectores + teste de linha ────────────────────────────────

@router.get("/classifiers", response_model=List[FactoryDetectorRead])
def list_factory_detectors(_: models.AppUser = Depends(app_auth.require_authenticated_user)) -> List[FactoryDetectorRead]:
    return [FactoryDetectorRead(name=k, label=v["label"], when=v["when"]) for k, v in classify.FACTORY_DETECTORS.items()]


@router.post("/classify-test", response_model=ClassifyTestResponse)
def classify_test(payload: ClassifyTestRequest, _: models.AppUser = Depends(app_auth.require_admin_user)) -> ClassifyTestResponse:
    """Dry-run: parseia UMA linha e mostra qual regra casou. Não persiste nada."""
    cfg = payload.classifier.model_dump() if payload.classifier else None
    try:
        clf = classify.compile_classifier(cfg, default_stream=payload.default_stream)
    except classify.ClassifierError as exc:
        raise _err("syslog.invalid_classifier", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "classificador inválido: {error}", "invalid classifier: {error}", "clasificador inválido: {error}", error=str(exc))
    parsed = parse_syslog_line(payload.line)
    ex = clf.explain(parsed)
    return ClassifyTestResponse(parsed=parsed, stream=ex["stream"], matched_rule=ex["matched_rule"], trace=ex["trace"])


# ── CRUD ───────────────────────────────────────────────────────────────────

@router.get("/sources", response_model=List[SyslogSourceRead])
def list_sources(
    integration_id: Optional[int] = Query(None),
    organization_id: Optional[int] = Query(None),
    agent_id: Optional[int] = Query(None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> List[SyslogSourceRead]:
    q = (
        db.query(models.SyslogSource, models.Integration, models.EdgeAgent.name)
        .join(models.Integration, models.Integration.id == models.SyslogSource.integration_id)
        .outerjoin(models.EdgeAgent, models.EdgeAgent.id == models.SyslogSource.agent_id)
    )
    if integration_id is not None:
        q = q.filter(models.SyslogSource.integration_id == integration_id)
    if organization_id is not None:
        q = q.filter(models.SyslogSource.organization_id == organization_id)
    if agent_id is not None:
        q = q.filter(models.SyslogSource.agent_id == agent_id)
    out = []
    for row, integ, agent_name in q.order_by(models.SyslogSource.id.asc()).all():
        if not tenant.can_access_subtree(user, row.organization_id):
            continue
        out.append(_read(row, integ.platform, agent_name))
    return out


@router.post("/sources", response_model=SyslogSourceRead, status_code=status.HTTP_201_CREATED)
def create_source(
    payload: SyslogSourceCreate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> SyslogSourceRead:
    integ = _load_push_integration(db, payload.integration_id, user)
    agent = None
    if payload.agent_id is not None:
        agent = _load_agent(db, payload.agent_id, integ.organization_id, user)
        _refuse_receiver_only(payload.listen_port, payload.client_cert_pem)
    cidr = _validate_cidr(payload.source_cidr, allow_open=agent is not None)
    transport = _validate_transport(payload.transport)
    _validate_streams(integ.platform, payload.default_stream, payload.classifier)
    classifier_json = _validate_classifier(payload.classifier, payload.default_stream)
    row = models.SyslogSource(
        organization_id=integ.organization_id, integration_id=integ.id, name=payload.name.strip(),
        source_cidr=cidr, listen_port=payload.listen_port, transport=transport,
        default_stream=payload.default_stream, classifier_json=classifier_json, enabled=payload.enabled,
        client_cert_pem=_validate_client_cert(payload.client_cert_pem),
        timezone=_validate_timezone(payload.timezone),
        agent_id=agent.id if agent is not None else None,
    )
    _check_origin(db, row, user)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _read(row, integ.platform, agent.name if agent is not None else None)


@router.patch("/sources/{source_id}", response_model=SyslogSourceRead)
def update_source(
    source_id: int,
    payload: SyslogSourceUpdate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> SyslogSourceRead:
    row = _get_visible(db, source_id, user)
    integ = db.get(models.Integration, row.integration_id)
    fields = payload.model_dump(exclude_unset=True)
    agent_id = fields["agent_id"] if "agent_id" in fields else row.agent_id
    agent = _load_agent(db, agent_id, integ.organization_id, user) if agent_id is not None else None
    if agent is not None:
        _refuse_receiver_only(fields.get("listen_port"), fields.get("client_cert_pem"))
        row.listen_port = None
        row.client_cert_pem = None
    row.agent_id = agent_id
    # De volta ao receptor, a rede passa a ser a credencial: a aberta deixa de valer.
    if fields.get("source_cidr") is not None or "agent_id" in fields:
        row.source_cidr = _validate_cidr(fields.get("source_cidr") or row.source_cidr, allow_open=agent is not None)
    if "transport" in fields and fields["transport"] is not None:
        row.transport = _validate_transport(fields["transport"])
    if "listen_port" in fields:
        row.listen_port = None if not fields["listen_port"] else int(fields["listen_port"])
    if "name" in fields and fields["name"]:
        row.name = fields["name"].strip()
    if "enabled" in fields and fields["enabled"] is not None:
        row.enabled = bool(fields["enabled"])
    default_stream = fields.get("default_stream") or row.default_stream
    classifier = payload.classifier if "classifier" in fields else (
        ClassifierConfig(**json.loads(row.classifier_json)) if row.classifier_json else None
    )
    if "default_stream" in fields or "classifier" in fields:
        _validate_streams(integ.platform, default_stream, classifier)
        row.classifier_json = _validate_classifier(classifier, default_stream)
        row.default_stream = default_stream
    if "client_cert_pem" in fields:
        row.client_cert_pem = _validate_client_cert(fields["client_cert_pem"])
    if "timezone" in fields:
        row.timezone = _validate_timezone(fields["timezone"])
    if fields.keys() & {"source_cidr", "transport", "listen_port", "client_cert_pem", "enabled", "agent_id"}:
        with db.no_autoflush:
            _check_origin(db, row, user)
    db.commit()
    db.refresh(row)
    return _read(row, integ.platform, agent.name if agent is not None else None)


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source(
    source_id: int,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> None:
    row = _get_visible(db, source_id, user)
    db.delete(row)
    db.commit()
    return None

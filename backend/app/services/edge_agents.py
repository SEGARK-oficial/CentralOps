"""Credenciais, estado e sinal de vida dos agentes de borda (``edge_agents``).

Duas credenciais, no molde de ``ingest_tokens``: o id vai no prefixo para achar a
linha em O(1), o segredo é o sufixo aleatório e só o SHA-256 fica no banco.

* **código de registro** (``coe_<id>_<aleatório>``): o operador copia da tela para o
  equipamento. Vale uma hora e uma vez.
* **token** (``coa_<id>_<aleatório>``): o agente recebe em troca do código e guarda.
  Não vence; morre com a revogação ou com o próximo registro.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from ..core.datetime_utils import ensure_naive_utc
from ..db import models

CODE_PREFIX = "coe"
TOKEN_PREFIX = "coa"
CODE_TTL = timedelta(hours=1)
#: Sinal a cada 60 s: três perdidos seguidos é silêncio, não atraso de rede.
SILENT_AFTER = timedelta(seconds=180)

# Id com no máximo 9 dígitos cabe no INTEGER do Postgres; acima disso a consulta
# levantaria em vez de não achar.
_CREDENTIAL_RE = re.compile(r"(coe|coa)_([1-9][0-9]{0,8})_[A-Za-z0-9_-]{20,128}")
_MAX_COUNT = 2**63 - 1
_TEXT_MAX = 255


# ── credenciais ────────────────────────────────────────────────────────────

def _hash(credential: str) -> str:
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _generate(prefix: str, agent_id: int) -> Tuple[str, str]:
    credential = f"{prefix}_{agent_id}_{secrets.token_urlsafe(32)}"
    return credential, _hash(credential)


def _agent_id_of(credential: str, prefix: str) -> Optional[int]:
    found = _CREDENTIAL_RE.fullmatch(credential or "")
    return int(found.group(2)) if found and found.group(1) == prefix else None


def _matches(stored: Optional[str], credential: str) -> bool:
    return bool(stored) and hmac.compare_digest(str(stored), _hash(credential))


def issue_code(agent: models.EdgeAgent, now: datetime) -> str:
    """Código novo (o anterior deixa de valer). Quem chama faz o ``commit``."""
    code, digest = _generate(CODE_PREFIX, int(agent.id))
    agent.enroll_code_hash = digest
    agent.enroll_expires_at = now + CODE_TTL
    return code


def redeem_code(
    db: Session, code: str, now: datetime, *, remote_ip: Optional[str], reported: Dict[str, Optional[str]],
) -> Optional[Tuple[models.EdgeAgent, str]]:
    """Troca o código por um token novo e grava. ``None`` = código inválido, vencido
    ou já usado, sem dizer qual.

    Quem decide o uso único é o ``UPDATE`` condicional: de duas trocas simultâneas, a
    segunda não acha mais o hash e altera zero linhas."""
    agent_id = _agent_id_of(code, CODE_PREFIX)
    agent = db.get(models.EdgeAgent, agent_id) if agent_id is not None else None
    if agent is None or not _matches(agent.enroll_code_hash, code):
        return None
    token, digest = _generate(TOKEN_PREFIX, int(agent.id))
    changed = db.execute(
        update(models.EdgeAgent)
        .where(
            models.EdgeAgent.id == agent.id,
            models.EdgeAgent.enroll_code_hash == _hash(code),
            models.EdgeAgent.enroll_expires_at > now,
        )
        .values(
            enroll_code_hash=None, enroll_expires_at=None, token_hash=digest,
            enrolled_at=now, revoked_at=None, remote_ip=remote_ip,
            # Outra instalação: os contadores da anterior não são dela.
            # Nem o último contato: quem registra é um comando, e o serviço pode não ter subido.
            last_seen_at=None,
            started_at=None, counters_at=None, received_events=None, kernel_drops=None, lost_events=None,
            queue_bytes=None, queue_capacity_bytes=None, oldest_batch_age_s=None, events_per_min=None,
            os_name=None, **{k: reported.get(k) for k in ("version", "hostname", "os", "arch")},
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed != 1:
        db.rollback()
        return None
    db.commit()
    db.refresh(agent)
    return agent, token


def find_by_token(db: Session, token: str) -> Optional[models.EdgeAgent]:
    """O agente dono do token, inclusive revogado (quem chama distingue 401 de 403)."""
    agent_id = _agent_id_of(token, TOKEN_PREFIX)
    agent = db.get(models.EdgeAgent, agent_id) if agent_id is not None else None
    return agent if agent is not None and _matches(agent.token_hash, token) else None


def revoke(db: Session, agent: models.EdgeAgent, now: datetime) -> None:
    """Mata token e código. ``UPDATE`` direto, e não pelo objeto carregado: um código
    emitido em paralelo não estaria nele e sobreviveria à revogação."""
    db.execute(
        update(models.EdgeAgent)
        .where(models.EdgeAgent.id == agent.id)
        .values(
            revoked_at=func.coalesce(models.EdgeAgent.revoked_at, now),
            enroll_code_hash=None, enroll_expires_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(agent)


# ── estado ─────────────────────────────────────────────────────────────────

def state_of(agent: models.EdgeAgent, now: datetime) -> str:
    if agent.revoked_at is not None:
        return "revoked"
    if agent.enrolled_at is None:
        return "pending"
    if agent.last_seen_at is not None and now - agent.last_seen_at <= SILENT_AFTER:
        return "online"
    return "silent"


def dropped_events(agent: models.EdgeAgent) -> Optional[int]:
    """Perdas desde ``started_at``; ``None`` se o agente nunca informou."""
    known = [int(v) for v in (agent.kernel_drops, agent.lost_events) if v is not None]
    return min(sum(known), _MAX_COUNT) if known else None


# ── o que o agente informa ─────────────────────────────────────────────────
#
# Leitura tolerante: um campo fora do formato vira "não informado". Recusar o sinal
# inteiro por causa dele faria um agente vivo aparecer como mudo.

def text_or_none(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    # Caractere de controle some: o Postgres recusa NUL em texto.
    clean = "".join(ch for ch in value if ch.isprintable()).strip()
    return clean[:_TEXT_MAX] or None


def count_or_none(value: Any) -> Optional[int]:
    if isinstance(value, float) and math.isfinite(value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, _MAX_COUNT)


def instant_or_none(value: Any) -> Optional[datetime]:
    """ISO-8601 → UTC naive, a convenção do banco. Sem fuso não vale: não dá para
    saber de quando é."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return ensure_naive_utc(parsed) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def apply_heartbeat(agent: models.EdgeAgent, report: Dict[str, Any], now: datetime, remote_ip: Optional[str]) -> None:
    """Aplica um sinal ao agente. Quem chama faz o ``commit``.

    ``received_events``, ``kernel_drops`` e ``lost_events`` contam desde
    ``started_at``: só se comparam com o sinal anterior da MESMA execução."""
    started_at = report.get("started_at") or agent.started_at
    received = report.get("received_events")
    same_run = agent.counters_at is not None and agent.started_at == started_at and not (
        received is not None and agent.received_events is not None and received < agent.received_events
    )
    before = (dropped_events(agent) or 0) if same_run else 0

    rate = None
    if same_run and received is not None and agent.received_events is not None:
        # Dois sinais colados (reenvio) dariam uma taxa absurda.
        elapsed = max((now - agent.counters_at).total_seconds(), 1.0)
        rate = min(round((received - agent.received_events) * 60 / elapsed), _MAX_COUNT)
    agent.events_per_min = rate
    agent.received_events = received
    for key in ("kernel_drops", "lost_events"):
        value = report.get(key)
        setattr(agent, key, value if value is not None else (getattr(agent, key) if same_run else None))
    if (dropped_events(agent) or 0) > before:
        agent.last_drop_at = now
    agent.started_at = started_at
    agent.counters_at = now

    for key in ("version", "hostname", "os", "os_name", "arch"):
        if report.get(key) is not None:
            setattr(agent, key, report[key])
    for key in ("queue_bytes", "queue_capacity_bytes", "oldest_batch_age_s"):
        setattr(agent, key, report.get(key))
    agent.last_seen_at = now
    agent.remote_ip = remote_ip


def utcnow() -> datetime:
    """Agora em UTC naive (com microssegundos), a convenção das colunas."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

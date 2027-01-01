"""O enriquecimento está respondendo? Leitura dos sinais que o motor grava.

Duas origens, as mesmas da aba de execução: os contadores por regra
(``observability_store``) e as últimas tentativas de consulta
(``collectors.enrich.activity``). Os leitores delas engolem falha de Redis e
devolvem zero, o que é certo para a coleta e errado para a tela: "não consegui
ler" e "zero" pedem ações opostas. Por isso toda leitura aqui devolve ``None``
quando o armazenamento não responde.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

#: ``degraded``: a consulta devia ter respondido e não respondeu. ``skipped``: a
#: chave não se aplica à fonte (IP interno numa lista pública), e não é falha.
OUTCOMES = ("hit", "miss", "skipped", "degraded", "error")
UNANSWERED = ("degraded", "error")

#: Ainda não é resultado: a carga terminará sozinha em segundo plano.
_PENDING_REASON = "loading"

#: Janela dos sinais recentes: a retenção dos contadores. Além disso o contador
#: já expirou, e uma tentativa de ontem não descreve o estado de agora.
RECENT_WINDOW_S = 3 * 3600

#: Falhas seguidas que bastam para dizer "parou", mesmo com acerto mais antigo na
#: janela: a credencial revogada agora há pouco ainda tem o sucesso de antes.
FAILURE_STREAK = 3


def utc_iso(value: Any) -> Optional[str]:
    """Data com fuso. As colunas são UTC sem fuso, e sem o sufixo o navegador
    as lê como hora local."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    moment: datetime = value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def store_available() -> bool:
    from ..collectors import observability_store as obs

    try:
        return bool(obs._redis().ping())
    except Exception:  # noqa: BLE001
        logger.debug("enrichment: armazenamento de métricas indisponível", exc_info=True)
        return False


def read_attempts(org_id: int, limit: int = 200) -> Optional[List[Dict[str, Any]]]:
    """Últimas tentativas, mais recente primeiro; ``None`` se não deu para ler."""
    from ..collectors.enrich import activity as enrich_activity

    entries = [e for e in enrich_activity.read_recent(org_id, limit) if isinstance(e, dict)]
    if not entries and not store_available():
        return None
    return entries


def read_rule_totals(
    org_id: int,
    rule_ids: Iterable[str],
    minutes: int,
    *,
    since: Optional[Mapping[str, float]] = None,
) -> Optional[Dict[str, Dict[str, float]]]:
    """``{regra: {desfecho: total}}``; ``None`` se não deu para ler.

    ``since`` encurta a janela da regra para os minutos INTEIROS depois do instante
    dado. O contador é por minuto: o minuto do próprio instante mistura o antes e o
    depois, e fica de fora.
    """
    from ..collectors import observability_store as obs

    now = time.time()
    totals: Dict[str, Dict[str, float]] = {}
    for rule_id in rule_ids:
        window = minutes
        if since and since.get(rule_id):
            window = min(minutes, int(now // 60) - int(since[rule_id] // 60))
        totals[rule_id] = {
            outcome: float(
                obs.read_window_total(
                    "enrich", f"{org_id}:{rule_id}", outcome, minutes=window, now=now
                )
            )
            if window > 0
            else 0.0
            for outcome in OUTCOMES
        }
    if not any(v for row in totals.values() for v in row.values()) and not store_available():
        return None
    return totals


def unanswered_of(row: Mapping[str, float]) -> float:
    return sum(row[outcome] for outcome in UNANSWERED)


def answered_of(row: Mapping[str, float]) -> float:
    return row["hit"] + row["miss"]


@dataclass(frozen=True)
class LookupState:
    """Como foram as últimas consultas de uma fonte, ou de uma regra local."""

    attempts: int = 0
    failures: int = 0
    #: Falhas seguidas, contadas a partir da mais recente.
    streak: int = 0
    #: Consultas externas que o provedor respondeu. Carga de tabela não entra:
    #: ela prova que a base abre, não que algum evento foi consultado.
    answered: int = 0
    last_reason: Optional[str] = None
    last_detail: Optional[str] = None
    last_ts: Optional[float] = None

    @property
    def failing(self) -> bool:
        return self.streak > 0 and (
            self.streak >= FAILURE_STREAK or self.streak == self.attempts
        )


def lookup_states(
    entries: List[Dict[str, Any]],
    rules: Iterable[Mapping[str, Any]],
    *,
    repaired_at: Optional[Mapping[str, float]] = None,
    now: Optional[float] = None,
) -> Dict[str, LookupState]:
    """Estado por FONTE citada; regra sem fonte entra pelo próprio nome.

    ``repaired_at`` traz quando cada fonte passou num teste de conexão. Falha
    anterior a um teste aprovado descreve a credencial antiga: contá-la manteria
    o alerta aceso depois do conserto, até o próximo lote.
    """
    moment = time.time() if now is None else now
    fixed = repaired_at or {}
    wanted = {str(r.get("source") or r["rule_id"]): r for r in rules}
    grouped: Dict[str, List[Dict[str, Any]]] = {key: [] for key in wanted}
    for entry in entries:
        key = str(entry.get("source") or entry.get("rule_id") or "")
        if key not in grouped or entry.get("reason") == _PENDING_REASON:
            continue
        ts = float(entry.get("ts") or 0.0)
        if ts < moment - RECENT_WINDOW_S or ts <= fixed.get(key, 0.0):
            continue
        grouped[key].append(entry)

    out: Dict[str, LookupState] = {}
    for key, rows in grouped.items():
        failed = [r for r in rows if not r.get("ok")]
        last = failed[0] if failed else {}
        out[key] = LookupState(
            attempts=len(rows),
            failures=len(failed),
            streak=next((i for i, r in enumerate(rows) if r.get("ok")), len(rows)),
            answered=sum(1 for r in rows if r.get("ok") and r.get("kind") == "remote_batch"),
            last_reason=last.get("reason"),
            last_detail=last.get("detail"),
            last_ts=(float(rows[0].get("ts") or 0.0) or None) if rows else None,
        )
    return out


def timestamp_of(value: Optional[datetime]) -> float:
    if value is None:
        return 0.0
    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return moment.timestamp()

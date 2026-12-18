"""Ciclo que termina "bem" sem sair do lugar — o detector, para qualquer coletor.

**O modo de falha (dez/2026).** Para não travar o stream num token de paginação
expirado, vários coletores encerram o ciclo pelo caminho de SUCESSO depois de um
4xx (``vendors/_cursor_selfheal.py``): descartam o token e recomeçam a janela no
ciclo seguinte. Isso pressupõe que o 4xx some quando a janela é relida. Quando ele
é DETERMINÍSTICO — resposta grande demais (413), operação que o fornecedor recusa
para aquela janela (400), página que sempre falha —, o ciclo seguinte toma o mesmo
4xx no mesmo lugar, e o seguinte, para sempre. Visto em produção: streams parados por
semanas, um ciclo "bem-sucedido" a cada poucos minutos, com ``last_error`` NULL,
``consecutive_failures`` 0 e "collection ok" no log. Quando o 4xx vinha depois da
1ª página, as anteriores eram reemitidas a cada ciclo; quando vinha na 1ª, o
stream era indistinguível de uma fonte sem eventos.

Nenhum indicador de saúde pegava, porque todos leem sinais que esse caminho zera:
``last_success_at`` é reescrito a cada ciclo, e watermark parado SEM
``last_run_capped`` é, por regra, "stream silencioso".

**O que este módulo faz.** Mantém, entre ciclos, a memória que faltava — por
(integração, stream) — e transforma dois padrões em ERRO visível, sem voltar o
cursor (o cursor curado continua sendo o certo a gravar):

1. **Cura repetida no mesmo ponto.** Toda auto-cura passa por
   ``record_cursor_heal`` (o ``log_stale_cursor`` dos coletores o chama). Três
   curas dentro de uma hora sem o cursor avançar = o 4xx não é token expirado.
2. **Releitura sem avanço.** Ciclo que emitiu eventos e terminou com o cursor
   BYTE A BYTE igual ao do início, com watermark temporal parado. Seis ciclos
   seguidos assim = o coletor relê a mesma janela.

"Avançar" é o watermark do fornecedor mudar (ou, sem watermark, o cursor mudar).
Stream silencioso não emite nada e não cura nada — nunca entra aqui. Backlog
paginando um run grande muda o cursor (página) a cada ciclo — também não.

A memória vive no Redis, best-effort: sem ela o detector só demora mais a falar,
nunca derruba um ciclo.
"""

from __future__ import annotations

import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Curas no MESMO ponto, dentro de ``HEAL_WINDOW_SECONDS``, que viram erro. Um
#: token que expira de verdade cura uma vez e o ciclo seguinte avança; três em uma
#: hora no mesmo lugar é um 4xx que não depende do token.
HEAL_LIMIT = 3
HEAL_WINDOW_SECONDS = 3600

#: Ciclos SEGUIDOS relendo a mesma janela (cursor idêntico, watermark parado,
#: eventos emitidos) que viram erro, e o mínimo de eventos para o ciclo contar. O
#: piso deixa de fora a borda de 1–2 eventos que alguns coletores ainda reemitem
#: num tenant quieto: isso é desperdício, não parada.
REREAD_LIMIT = 6
REREAD_MIN_EVENTS = 10

#: Memória entre ciclos. TTL longo o bastante para atravessar um fim de semana de
#: stream parado; curto o bastante para não acumular lixo de integração apagada.
STATE_KEY = "collect:progress:{integration_id}:{stream}"
STATE_TTL_SECONDS = 7 * 24 * 3600


# ── Registro das curas do ciclo ────────────────────────────────────────────

#: Curas registradas no ciclo em curso. O pipeline abre um registro novo antes de
#: chamar ``collect()``; quem cura grava nele. Lista MUTÁVEL de propósito: o
#: coletor pode rodar numa task filha (``wait_for``, ``gather``), que recebe uma
#: CÓPIA do contexto — rebindar a variável lá dentro não chegaria aqui, acrescentar
#: no mesmo objeto chega.
_CYCLE_HEALS: ContextVar[Optional[List[Dict[str, Any]]]] = ContextVar(
    "collector_cycle_heals", default=None
)


def open_heal_ledger() -> List[Dict[str, Any]]:
    """Começa o registro de curas de um ciclo e o devolve."""
    ledger: List[Dict[str, Any]] = []
    _CYCLE_HEALS.set(ledger)
    return ledger


def record_cursor_heal(*, status: int, token_field: str, resume_from: Any) -> None:
    """Anota que o coletor descartou um token e vai reler a janela.

    Fora de um ciclo (teste unitário de coletor, backfill sem registro aberto) é
    no-op.
    """
    ledger = _CYCLE_HEALS.get()
    if ledger is not None:
        ledger.append(
            {"status": int(status), "token_field": str(token_field), "resume_from": str(resume_from)}
        )


# ── Decisão ────────────────────────────────────────────────────────────────


@dataclass
class ProgressState:
    """O que o detector lembra de um (integração, stream) entre ciclos."""

    #: Posição alcançada: o watermark (ISO) ou, sem ele, a impressão do cursor.
    key: Optional[str] = None
    #: Epoch (s) das curas ainda dentro da janela, todas na posição ``key``.
    heals: List[float] = field(default_factory=list)
    #: Ciclos seguidos relendo a mesma janela.
    rereads: int = 0
    #: Último status HTTP de cura, para a mensagem de erro dizer qual 4xx é.
    last_status: Optional[int] = None

    def to_json(self) -> str:
        return json.dumps(
            {"key": self.key, "heals": self.heals, "rereads": self.rereads, "last_status": self.last_status},
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: Any) -> "ProgressState":
        try:
            data = json.loads(raw) if raw else {}
            return cls(
                key=data.get("key"),
                heals=[float(t) for t in data.get("heals") or []],
                rereads=int(data.get("rereads") or 0),
                last_status=data.get("last_status"),
            )
        except Exception:  # noqa: BLE001 — memória ilegível = memória vazia
            return cls()


def fingerprint(cursor: Optional[Dict[str, Any]]) -> str:
    """Forma canônica do cursor: duas posições iguais dão a mesma string."""
    return json.dumps(cursor or {}, sort_keys=True, separators=(",", ":"), default=str)


def _position(cursor: Optional[Dict[str, Any]], watermark: Optional[datetime]) -> str:
    if watermark is not None:
        return "wm:" + watermark.isoformat()
    return "fp:" + fingerprint(cursor)


def assess_cycle(
    state: ProgressState,
    *,
    cursor_before: Optional[Dict[str, Any]],
    cursor_after: Optional[Dict[str, Any]],
    watermark_before: Optional[datetime],
    watermark_after: Optional[datetime],
    events: int,
    heals: List[Dict[str, Any]],
    capped: bool,
    now: Optional[float] = None,
) -> "tuple[ProgressState, Optional[str]]":
    """Atualiza a memória com um ciclo que terminou sem exceção.

    Devolve ``(estado novo, mensagem de erro)``. Mensagem ``None`` = o ciclo
    pode ser gravado como sucesso; com mensagem, o pipeline grava o MESMO cursor
    mas como falha, para ``last_error``/``consecutive_failures`` contarem.

    Função pura: sem Redis, sem relógio implícito (``now`` injetável).
    """
    now = time.time() if now is None else now
    position = _position(cursor_after, watermark_after)

    if position != state.key:
        # O cursor andou: tudo o que estava contado era de outro ponto.
        state = ProgressState(key=position)

    # 1. Curas no mesmo ponto, dentro da janela.
    state.heals = [t for t in state.heals if now - t < HEAL_WINDOW_SECONDS]
    if heals:
        state.heals.append(now)
        state.last_status = heals[-1].get("status")

    # 2. Releitura: emitiu, mas o cursor voltou idêntico e o watermark não mexeu.
    reread = (
        events >= REREAD_MIN_EVENTS
        and not capped
        and watermark_after is not None
        and watermark_after == watermark_before
        and fingerprint(cursor_after) == fingerprint(cursor_before)
    )
    state.rereads = state.rereads + 1 if reread else 0

    if len(state.heals) >= HEAL_LIMIT:
        return state, (
            f"coleta sem progresso: o fornecedor recusou a paginação "
            f"{len(state.heals)} vezes na última hora (último HTTP {state.last_status}) "
            f"e o cursor não saiu de {_describe(position)}. Reler a janela não resolve "
            f"este erro — ele não é token expirado."
        )
    if state.rereads >= REREAD_LIMIT:
        return state, (
            f"coleta sem progresso: {state.rereads} ciclos seguidos relendo a mesma "
            f"janela ({events} eventos reemitidos no último) sem o cursor avançar de "
            f"{_describe(position)}."
        )
    return state, None


def _describe(position: str) -> str:
    kind, _, value = position.partition(":")
    return value if kind == "wm" else "o mesmo cursor"


# ── Memória (Redis, best-effort) ───────────────────────────────────────────


async def load_state(redis: Any, integration_id: int, stream: str) -> ProgressState:
    try:
        raw = await redis.get(STATE_KEY.format(integration_id=integration_id, stream=stream))
    except Exception:  # noqa: BLE001
        logger.debug("progress: leitura da memória falhou", exc_info=True)
        return ProgressState()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return ProgressState.from_json(raw)


async def save_state(redis: Any, integration_id: int, stream: str, state: ProgressState) -> None:
    try:
        await redis.set(
            STATE_KEY.format(integration_id=integration_id, stream=stream),
            state.to_json(),
            ex=STATE_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001
        logger.debug("progress: gravação da memória falhou", exc_info=True)

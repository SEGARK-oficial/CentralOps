"""Kaspersky Next XDR Expert (REST API ``/xdr/api/v1``: ``alerts``, ``incidents``, ``tenants``).

Os riscos que estes testes travam:

- **perder item** — janela maior que uma página (a API não tem ``pageSize`` e
  ordena DECRESCENTE: paginar com dado mudando desloca a lista), item atualizado
  no meio da leitura, rajada no mesmo instante, teto por ciclo sem retomada,
  throttling que reverte o lido, XDR antigo sem ``updatedAt`` (mudança de status
  que nunca chegaria), servidor que não aceita fração de segundo;
- **repetir item** — sobreposição reemitindo o que já saiu (só a VERSÃO nova sai);
- **vazar o token** — mensagem de erro ou teste de conexão com o segredo;
- **falar com o host errado** — redirect seguido, URL com caminho, http em claro;
- **OCSF errado** — classe/atividade/status fora do enum, ``null`` onde o campo
  deveria faltar.

Tudo afirmado pelo que o servidor falso recebeu e pelo que o coletor emitiu.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from . import _kaspersky_xdr_fixtures as F
from ..base import CollectorContext
from ..normalize import engine as E
from ..normalize.defaults import load_default_rules
from ..normalize.ocsf import validator as V
from ..registry import get, get_platform
from ..vendors import kaspersky_xdr as K


# ══ Dublês ═════════════════════════════════════════════════════════════


class _NoopDomainLimiter:
    def slot(self, domain):
        class _Ctx:
            async def __aenter__(self_inner):
                return None

            async def __aexit__(self_inner, *a):
                return False

        return _Ctx()


class _NoopRateLimiter:
    async def acquire(self, tenant_id, vendor):
        return None


class _Resp:
    def __init__(self, url: URL, status: int, body: Any, headers: Optional[Dict[str, str]] = None) -> None:
        self.url = url
        self.method = "GET"
        self.status = status
        self._body = body
        self.headers = CIMultiDictProxy(CIMultiDict(headers or {}))
        self.history = ()

    async def json(self, content_type=None):
        if isinstance(self._body, Exception):
            raise self._body
        return copy.deepcopy(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    """``session.get`` roteado para o ``FakeXdr``; registra headers e kwargs."""

    def __init__(self, server: F.FakeXdr) -> None:
        self.server = server
        self.requests: List[Dict[str, Any]] = []

    def get(self, url: str, *, params: Sequence[Tuple[str, str]], headers: Dict[str, str], **kwargs: Any) -> _Resp:
        parts = urlsplit(url)
        assert parts.path.startswith(K._API_PREFIX + "/"), url
        path = parts.path[len(K._API_PREFIX) + 1:]
        self.requests.append({"url": url, "path": path, "params": list(params), "headers": dict(headers), **kwargs})
        result = self.server.handle(path, params)
        status, body = result[0], result[1]
        hdrs = result[2] if len(result) > 2 else None
        return _Resp(URL(url), status, body, hdrs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _ctx(session, cursor: Optional[Dict[str, Any]] = None, *, bounded: bool = True) -> CollectorContext:
    return CollectorContext(
        integration_id=91,
        organization_id=4,
        platform="kaspersky_xdr",
        headers={},
        session=session,
        cursor=cursor,
        domain_limiter=_NoopDomainLimiter(),
        rate_limiter=_NoopRateLimiter(),
        redis=MagicMock(),
        bounded_per_cycle=bounded,
    )


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    state = {"base_url": F.BASE_URL, "token": F.TOKEN, "verify_ssl": True, "tenants": F.TENANT}
    monkeypatch.setattr(K, "_load_settings", lambda integration_id: dict(state))
    return state


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    waits: List[float] = []

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(K.asyncio, "sleep", _sleep)
    return waits


async def _run(server: F.FakeXdr, cursor: Optional[Dict[str, Any]] = None, *, cls=None, bounded: bool = True):
    cls = cls or (K.KasperskyXdrAlertsCollector if server.path == "alerts" else K.KasperskyXdrIncidentsCollector)
    session = FakeSession(server)
    collector = cls(_ctx(session, cursor, bounded=bounded))
    events = [ev async for ev in collector.collect()]
    return collector, events, session


def _q(params: Sequence[Tuple[str, str]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for k, v in params:
        out.setdefault(k, []).append(v)
    return out


def _near(value: str, expected: datetime, tolerance_s: int = 30) -> bool:
    got = F._parse(value)
    return abs((got - expected).total_seconds()) <= tolerance_s


def _ids(events: Sequence[Dict[str, Any]]) -> List[str]:
    return [e["InternalID"] for e in events]


# ══ Configuração (funções puras) ═══════════════════════════════════════


@pytest.mark.parametrize(
    "raw,ok",
    [
        ("https://api.xdr.example.com", True),
        ("https://api.xdr.example.com/", True),
        ("https://api.xdr.example.com/xdr/api/v1", True),
        ("https://api.xdr.example.com/xdr/api/v1/", True),
        ("https://api.xdr.example.com/xdr/api/v2.1/kuma", True),
        ("api.xdr.example.com", True),
        ("http://api.xdr.example.com", False),
        ("https://api.xdr.example.com/console", False),
        ("https://user:pass@api.xdr.example.com", False),
        ("", False),
    ],
)
def test_api_base_is_https_host_without_path(raw: str, ok: bool) -> None:
    if ok:
        parts = urlsplit(K.api_base(raw))
        assert (parts.scheme, parts.hostname, parts.path) == ("https", "api.xdr.example.com", "")
    else:
        with pytest.raises(K.KasperskyXdrConfigError):
            K.api_base(raw)


def test_token_accepts_a_pasted_bearer_prefix_and_never_echoes_it() -> None:
    assert K.check_token(f"  Bearer {F.TOKEN} ") == F.TOKEN
    for bad in ("", "curto", "com espaco no meio do token"):
        with pytest.raises(K.KasperskyXdrConfigError) as exc:
            K.check_token(bad)
        assert (bad.strip() or "§") not in str(exc.value)


def test_tenants_are_uuids_deduplicated_and_capped() -> None:
    assert K.parse_tenants("") == ()
    assert K.parse_tenants(f"{F.TENANT.upper()}; {F.TENANT}\n{F.TENANT_B}") == (F.TENANT, F.TENANT_B)
    with pytest.raises(K.KasperskyXdrConfigError):
        K.parse_tenants(f"{F.TENANT}, cliente-a")
    many = ", ".join(F.uid(i) for i in range(K._MAX_TENANTS + 1))
    with pytest.raises(K.KasperskyXdrConfigError):
        K.parse_tenants(many)


def test_platform_and_streams_are_registered() -> None:
    plat = get_platform("kaspersky_xdr")
    assert plat is not None and plat.required_secrets == ("client_secret",)
    assert {f.key for f in plat.auth_fields} == {"base_url", "client_secret", "tenant_id", "verify_ssl"}
    assert get("kaspersky_xdr", "alerts").collector_cls is K.KasperskyXdrAlertsCollector
    assert get("kaspersky_xdr", "incidents").collector_cls is K.KasperskyXdrIncidentsCollector


# ══ Coleta: janelas e cursor ═══════════════════════════════════════════


@pytest.mark.asyncio
async def test_cold_start_reads_the_last_day_by_updatedAt_with_the_token_only_in_the_header() -> None:
    server = F.FakeXdr("alerts", [F.alert(2, F.ago(minutes=5)), F.alert(1, F.ago(minutes=10))])
    collector, events, session = await _run(server)
    (req,) = session.requests
    q = _q(req["params"])
    assert q["tenantID"] == [F.TENANT] and q["timestampField"] == ["updatedAt"]
    assert _near(q["from"][0], F.ago(hours=24, seconds=60)) and _near(q["to"][0], F.ago(seconds=60))
    assert q["withAffected"] == ["true"] and q["withEvents"] == ["true"] and "page" not in q
    assert req["headers"]["Authorization"] == f"Bearer {F.TOKEN}"
    assert req["allow_redirects"] is False
    assert F.TOKEN not in str(req["params"]) and F.TOKEN not in req["url"]
    assert _ids(events) == [F.uid(1), F.uid(2)], "sai do mais antigo para o mais novo"
    cur = collector.ctx.cursor
    assert cur["ts"] == "updatedAt" and cur["caught_up"] is True and cur["since"] == q["to"][0]
    assert "watch" not in cur, "no modo updatedAt não há lista de acompanhamento"
    assert K.KasperskyXdrAlertsCollector.watermark_at(cur) == F._parse(cur["since"])


@pytest.mark.asyncio
async def test_a_window_larger_than_one_page_is_split_never_paged_and_nothing_is_lost() -> None:
    base = F.ago(hours=3)
    items = [F.alert(i, base + timedelta(seconds=30 * i)) for i in range(250)]
    server = F.FakeXdr("alerts", items)
    collector, events, session = await _run(server, {"since": F.iso(F.ago(hours=4)), "span": 21600})
    assert sorted(_ids(events)) == sorted(i["InternalID"] for i in items)
    assert len(events) == len(set(_ids(events))) == 250, "cada versão sai uma vez"
    assert all("page" not in _q(r["params"]) for r in session.requests), "janela é dividida, não paginada"
    assert collector.ctx.cursor["span"] < 21600, "a largura aprendida fica no cursor"
    assert collector.ctx.cursor["caught_up"] is True


@pytest.mark.asyncio
async def test_items_updated_while_the_cycle_reads_are_not_lost() -> None:
    """O pior caso da ordem decrescente: um item muda entre uma leitura e a próxima."""
    base = F.ago(hours=2)
    items = [F.alert(i, base + timedelta(seconds=20 * i)) for i in range(300)]
    server = F.FakeXdr("alerts", items)
    bumped: List[str] = []

    def mutate(srv: F.FakeXdr, call_no: int) -> None:
        # A cada pedido, um alerta antigo ainda não lido recebe uma versão nova.
        if call_no % 2 == 0 and len(bumped) < 20:
            target = items[len(bumped) * 7 + 150]
            new = copy.deepcopy(srv.items[target["InternalID"]])
            new["UpdatedAt"] = F.iso(F.ago(minutes=3))
            new["Status"] = "inProgress"
            srv.put(new)
            bumped.append(target["InternalID"])

    server.before = mutate
    cursor = {"since": F.iso(F.ago(hours=3)), "span": 21600}
    emitted: List[Dict[str, Any]] = []
    for cycle in range(3):
        collector, events, _ = await _run(server, cursor)
        emitted += events
        cursor = collector.ctx.cursor
        server.before = None  # só o 1º ciclo sofre mutação; os seguintes recolhem as versões novas
    assert bumped, "a mutação aconteceu durante a leitura"
    assert set(i["InternalID"] for i in items) <= set(_ids(emitted)), "nenhum alerta perdido"
    for iid in bumped:
        assert any(e["InternalID"] == iid and e["Status"] == "inProgress" for e in emitted), "a versão nova também sai"
    keys = [K.KasperskyXdrAlertsCollector.extract_message_id(None, e) for e in emitted]  # type: ignore[arg-type]
    assert len(keys) == len(set(keys)), "nenhuma versão repetida"


@pytest.mark.asyncio
async def test_overlap_rereads_recent_minutes_but_only_new_versions_come_out() -> None:
    a1 = F.alert(1, F.ago(minutes=2, seconds=10))
    server = F.FakeXdr("alerts", [a1])
    collector, first, _ = await _run(server)
    assert _ids(first) == [F.uid(1)]
    cursor = collector.ctx.cursor
    collector, second, session = await _run(server, cursor)
    q = _q(session.requests[0]["params"])
    assert F._parse(q["from"][0]) < F._parse(cursor["since"]), "relê a sobreposição"
    assert second == [], "a mesma versão não sai de novo"
    closed = dict(a1, UpdatedAt=F.iso(F.ago(minutes=1, seconds=30)), Status="closed", StatusResolution="truePositive")
    server.put(closed)
    collector, third, _ = await _run(server, collector.ctx.cursor)
    assert [(e["InternalID"], e["Status"]) for e in third] == [(F.uid(1), "closed")]


@pytest.mark.asyncio
async def test_a_burst_in_the_same_instant_is_paged_as_last_resort() -> None:
    same = F.ago(minutes=30)
    items = [F.alert(i, same) for i in range(150)]
    server = F.FakeXdr("alerts", items)
    collector, events, session = await _run(server, {"since": F.iso(F.ago(hours=1)), "span": 3600})
    assert sorted(_ids(events)) == sorted(i["InternalID"] for i in items)
    assert any(_q(r["params"]).get("page") == ["2"] for r in session.requests)


@pytest.mark.asyncio
async def test_cycle_cap_stops_with_a_resumable_cursor_and_no_overlap_on_resume() -> None:
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(days=100)), F.alert(2, F.ago(minutes=5))])
    collector, events, session = await _run(server, {"since": F.iso(F.ago(days=120)), "span": 86400})
    assert len(session.requests) == K._MAX_REQUESTS_PER_CYCLE
    assert collector.ctx.hit_cycle_cap is True
    cur = collector.ctx.cursor
    assert "caught_up" not in cur and F.ago(days=100) < F._parse(cur["since"]) < F.ago(days=60)
    assert _ids(events) == [F.uid(1)]
    collector, events2, session2 = await _run(server, cur)
    assert _q(session2.requests[0]["params"])["from"] == [cur["since"]], "retoma exatamente de onde parou"


@pytest.mark.asyncio
async def test_backfill_drains_the_range_without_cap_and_without_touching_the_poll_cursor() -> None:
    server = F.FakeXdr("alerts", [F.alert(i, F.ago(days=10, minutes=-i)) for i in range(5)])
    cursor = {"backfill_from_ts": F.iso(F.ago(days=70)), "backfill_to_ts": F.iso(F.ago(days=2))}
    collector, events, session = await _run(server, cursor, bounded=False)
    assert len(events) == 5 and len(session.requests) > K._MAX_REQUESTS_PER_CYCLE, "backfill não tem teto"
    assert F._parse(_q(session.requests[-1]["params"])["to"][0]) <= F.ago(days=2)
    assert collector.ctx.cursor == cursor


# ══ XDR sem updatedAt (1.1.9): lastSeen + acompanhamento ═════════════════


@pytest.mark.asyncio
async def test_old_xdr_falls_back_to_lastSeen_and_still_delivers_status_changes() -> None:
    # lastSeen fora da sobreposição de 1 h: só o acompanhamento pelo id traz a mudança.
    open_alert = F.alert(1, F.ago(hours=3), last_seen=F.ago(hours=3))
    server = F.FakeXdr("alerts", [open_alert], accepted_fields=("lastSeen", "firstSeen"))
    collector, events, session = await _run(server)
    assert _ids(events) == [F.uid(1)]
    assert [_q(r["params"])["timestampField"] for r in session.requests] == [["updatedAt"], ["lastSeen"]]
    cur = collector.ctx.cursor
    assert cur["ts"] == "lastSeen" and cur["ts_checked"]
    assert list(cur["watch"]) == [F.uid(1)], "o alerta aberto fica em acompanhamento"

    # O analista fecha o alerta: lastSeen NÃO muda, só UpdatedAt.
    server.put(dict(open_alert, UpdatedAt=F.iso(F.ago(minutes=1)), Status="closed", StatusResolution="falsePositive"))
    cur["watch_at"] = F.iso(F.ago(minutes=6))
    collector, events, session = await _run(server, cur)
    by_id = [r for r in session.requests if "id" in _q(r["params"])]
    assert by_id and _q(by_id[0]["params"])["id"] == [F.uid(1)] and "timestampField" not in _q(by_id[0]["params"])
    assert [(e["InternalID"], e["Status"]) for e in events] == [(F.uid(1), "closed")]
    assert "watch" not in collector.ctx.cursor, "fechado sai do acompanhamento"


@pytest.mark.asyncio
async def test_late_alert_with_an_old_lastSeen_is_caught_by_the_one_hour_overlap() -> None:
    server = F.FakeXdr("alerts", [], accepted_fields=("lastSeen",))
    collector, _, _ = await _run(server)
    cur = collector.ctx.cursor
    # Alerta criado agora a partir de eventos de 40 min atrás (correlação em janela).
    server.put(F.alert(7, F.ago(seconds=90), last_seen=F.ago(minutes=40)))
    collector, events, _ = await _run(server, cur)
    assert _ids(events) == [F.uid(7)]


@pytest.mark.asyncio
async def test_compat_mode_reprobes_updatedAt_daily_and_leaves_when_the_xdr_is_upgraded() -> None:
    server = F.FakeXdr("alerts", [F.alert(3, F.ago(minutes=4))])
    cur = {"since": F.iso(F.ago(minutes=10)), "ts": "lastSeen", "ts_checked": F.iso(F.ago(hours=25)),
           "caught_up": True, "watch": {F.uid(9): ["x", F.iso(F.ago(hours=1))]}}
    collector, events, session = await _run(server, cur)
    assert _q(session.requests[0]["params"])["timestampField"] == ["updatedAt"]
    assert collector.ctx.cursor["ts"] == "updatedAt" and "watch" not in collector.ctx.cursor
    # Re-sonda recente não repete: segue em lastSeen sem pedir updatedAt.
    server2 = F.FakeXdr("alerts", [], accepted_fields=("lastSeen",))
    cur2 = dict(cur, ts_checked=F.iso(F.ago(hours=1)))
    _, _, session2 = await _run(server2, cur2)
    assert all(_q(r["params"]).get("timestampField") == ["lastSeen"] for r in session2.requests)


@pytest.mark.asyncio
async def test_watch_list_drops_entries_older_than_the_ttl_and_ids_the_xdr_no_longer_returns() -> None:
    server = F.FakeXdr("alerts", [], accepted_fields=("lastSeen",))
    cur = {"since": F.iso(F.ago(minutes=5)), "ts": "lastSeen", "ts_checked": F.iso(F.ago(hours=1)),
           "caught_up": True, "watch_at": F.iso(F.ago(minutes=10)),
           "watch": {F.uid(1): ["x", F.iso(F.ago(days=8))], F.uid(2): ["x", F.iso(F.ago(days=1))]}}
    collector, events, _ = await _run(server, cur)
    assert events == [] and "watch" not in collector.ctx.cursor


# ══ Servidor que não aceita fração de segundo ═══════════════════════════


@pytest.mark.asyncio
async def test_server_without_fractional_seconds_switches_to_whole_seconds() -> None:
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(minutes=5))], fractions=False)
    collector, events, session = await _run(server, {"since": "2026-12-01T10:00:00.250Z"})
    assert _ids(events) == [F.uid(1)]
    assert collector.ctx.cursor["whole_seconds"] is True
    assert all("." not in v for r in session.requests[1:] for k, v in r["params"] if k in ("from", "to"))


# ══ Tenants ═════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_without_configured_tenants_it_discovers_them_once_and_caches_in_the_cursor(_settings) -> None:
    _settings["tenants"] = ""
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(minutes=5)), F.alert(2, F.ago(minutes=5), tenant=F.TENANT_B)])
    server.tenants = [{"ID": F.TENANT, "Name": "A"}, {"ID": F.TENANT_B, "Name": "B"}, {"Name": "sem id"}]
    collector, events, session = await _run(server)
    assert session.requests[0]["path"] == "tenants"
    assert _q(session.requests[1]["params"])["tenantID"] == [F.TENANT, F.TENANT_B]
    assert len(events) == 2 and collector.ctx.cursor["tenants"] == [F.TENANT, F.TENANT_B]
    collector, _, session = await _run(server, collector.ctx.cursor)
    assert all(r["path"] != "tenants" for r in session.requests), "cache de 1 h no cursor"


@pytest.mark.asyncio
async def test_tenant_discovery_denied_is_a_config_error_that_says_what_to_do(_settings) -> None:
    _settings["tenants"] = ""
    server = F.FakeXdr("alerts")
    server.responses = [(403, {"message": "access denied"})]
    with pytest.raises(K.KasperskyXdrConfigError, match="IDs de tenant"):
        await _run(server)


# ══ Erros, throttling e segredo ═════════════════════════════════════════


@pytest.mark.asyncio
@pytest.mark.parametrize("status,needle", [(403, "Tokens de API"), (401, "inválido ou expirado"), (404, "sem caminho")])
async def test_http_errors_are_client_response_errors_without_the_token(status: int, needle: str) -> None:
    server = F.FakeXdr("alerts")
    server.responses = [(status, {"message": f"access denied for {F.TOKEN}"})]
    with pytest.raises(K.KasperskyXdrApiError) as exc:
        await _run(server)
    assert exc.value.status == status and needle in exc.value.message
    assert F.TOKEN not in str(exc.value) and F.TOKEN not in repr(exc.value.request_info)
    assert "Authorization" not in str(exc.value.request_info.headers)


@pytest.mark.asyncio
async def test_redirect_is_refused() -> None:
    server = F.FakeXdr("alerts")
    server.responses = [(302, None, {"Location": "https://evil.example.net/"})]
    with pytest.raises(K.KasperskyXdrApiError, match="redirecionamento recusado"):
        await _run(server)


@pytest.mark.asyncio
async def test_short_throttling_waits_inside_the_cycle(_no_sleep) -> None:
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(minutes=5))])
    server.responses = [(429, {}, {"Retry-After": "4"})]
    _, events, _ = await _run(server)
    assert _ids(events) == [F.uid(1)] and _no_sleep == [4]


@pytest.mark.asyncio
async def test_long_throttling_before_any_progress_goes_to_celery_with_retry_after() -> None:
    server = F.FakeXdr("alerts")
    server.responses = [(429, {}, {"Retry-After": "120"})]
    with pytest.raises(K.KasperskyXdrRateLimitedError) as exc:
        await _run(server)
    assert exc.value.retry_after == 120


@pytest.mark.asyncio
async def test_throttling_after_progress_ends_the_cycle_keeping_what_was_read() -> None:
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(days=2, hours=12))])

    def throttle_second(srv: F.FakeXdr, call_no: int) -> None:
        if call_no == 2:
            srv.responses = [(503, {}, {"Retry-After": "300"})]

    server.before = throttle_second
    collector, events, _ = await _run(server, {"since": F.iso(F.ago(days=3)), "span": 86400})
    assert _ids(events) == [F.uid(1)]
    cur = collector.ctx.cursor
    assert "caught_up" not in cur and F._parse(cur["since"]) > F.ago(days=3) + timedelta(hours=23)


@pytest.mark.asyncio
async def test_bad_shape_is_a_contract_error() -> None:
    server = F.FakeXdr("alerts")
    server.responses = [(200, {"Total": 1, "Alerts": "não é lista"})]
    with pytest.raises(K.KasperskyXdrContractError):
        await _run(server)


@pytest.mark.asyncio
async def test_original_events_are_capped_with_the_real_total_kept() -> None:
    events_in = [{"n": i} for i in range(K._MAX_ORIGINAL_EVENTS + 15)]
    server = F.FakeXdr("alerts", [F.alert(1, F.ago(minutes=5), OriginalEvents=events_in)])
    _, events, _ = await _run(server)
    (ev,) = events
    assert len(ev["OriginalEvents"]) == K._MAX_ORIGINAL_EVENTS
    assert ev["OriginalEventsTotal"] == K._MAX_ORIGINAL_EVENTS + 15


# ══ Incidentes ══════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_incidents_stream_reads_incidents_by_updatedAt_with_affected_assets() -> None:
    server = F.FakeXdr("incidents", [F.incident(1, F.ago(minutes=8))])
    collector, events, session = await _run(server)
    (req,) = session.requests
    q = _q(req["params"])
    assert req["path"] == "incidents" and q["timestampField"] == ["updatedAt"]
    assert q["withAffected"] == ["true"] and "withEvents" not in q
    assert _ids(events) == [F.uid(10_001)]
    assert collector.ctx.cursor["ts"] == "updatedAt"


@pytest.mark.asyncio
async def test_incidents_on_a_server_without_updatedAt_fall_back_to_createdAt_and_watch_open_ones() -> None:
    server = F.FakeXdr("incidents", [F.incident(1, F.ago(minutes=8))], accepted_fields=("createdAt",))
    collector, events, _ = await _run(server)
    assert len(events) == 1 and collector.ctx.cursor["ts"] == "createdAt"
    assert list(collector.ctx.cursor["watch"]) == [F.uid(10_001)]


# ══ Teste de conexão ════════════════════════════════════════════════════


async def _probe(monkeypatch, server: F.FakeXdr, **cfg: Any):
    monkeypatch.setattr(K.aiohttp, "ClientSession", lambda **kw: FakeSession(server))
    base = {"base_url": F.BASE_URL, "client_secret": F.TOKEN, "tenant_id": F.TENANT, "verify_ssl": True}
    base.update(cfg)
    return await K._kaspersky_xdr_probe(base)


@pytest.mark.asyncio
async def test_probe_passes_and_reports_the_time_mode_of_each_stream(monkeypatch) -> None:
    server = F.FakeXdr("alerts", accepted_fields=("lastSeen",))
    server.handle = _route_both(server)  # type: ignore[assignment]
    res = await _probe(monkeypatch, server)
    assert res.ok, res.detail
    assert "alerts: ok, por lastSeen (compatibilidade)" in res.detail and "incidents: ok, por updatedAt" in res.detail
    assert F.TOKEN not in res.detail


def _route_both(server: F.FakeXdr):
    alerts, incidents = server, F.FakeXdr("incidents")
    original = F.FakeXdr.handle

    def handle(path, params):
        return original(incidents if path == "incidents" else alerts, path, params)

    return handle


@pytest.mark.asyncio
async def test_probe_fails_naming_the_stream_the_token_cannot_read(monkeypatch) -> None:
    server = F.FakeXdr("alerts")
    inner = _route_both(server)

    def handle(path, params):
        if path == "incidents":
            return 403, {"message": "access denied"}
        return inner(path, params)

    server.handle = handle  # type: ignore[assignment]
    res = await _probe(monkeypatch, server)
    assert not res.ok and "incidents: acesso negado" in res.detail and "alerts: ok" in res.detail


@pytest.mark.asyncio
async def test_probe_rejects_bad_config_without_network(monkeypatch) -> None:
    server = F.FakeXdr("alerts")
    res = await _probe(monkeypatch, server, base_url="http://api.xdr.example.com")
    assert not res.ok and server.calls == []


# ══ Mapping: OCSF ═══════════════════════════════════════════════════════


def _normalize(event_type: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    compiled = E.compile_rules(load_default_rules("kaspersky_xdr", event_type))
    n = E.apply_compiled(compiled, copy.deepcopy(raw)).output["normalized"]
    r = V.validate_normalized(n)
    assert r.valid, (r.reason, n)
    return n


def _no_nulls(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            assert v is not None, f"{path}.{k} é null"
            _no_nulls(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _no_nulls(v, f"{path}[{i}]")


def test_new_alert_is_a_detection_finding_with_rule_mitre_device_and_observables() -> None:
    raw = F.alert(1, datetime(2026, 12, 1, 10, 0, 0))
    n = _normalize("kaspersky_xdr.alert", raw)
    assert (n["class_uid"], n["activity_id"], n["type_uid"]) == (2004, 1, 200401)
    assert (n["severity_id"], n["status_id"], n["is_alert"], n["confidence_id"]) == (4, 1, True, 3)
    fi = n["finding_info"]
    assert fi["uid"] == raw["InternalID"] and fi["title"] == "Encoded PowerShell" and fi["product_uid"] == "1001"
    assert fi["attacks"] == [
        {"technique": {"uid": "T1059"}, "sub_technique": {"uid": "T1059.001"}},
        {"tactic": {"uid": "TA0002"}},
    ]
    assert fi["analytic"] == {"uid": "r-ps-enc", "name": "Encoded PowerShell", "type_id": 1, "type": "Rule"}
    assert fi["types"] == ["KEA", "IOA"]
    dev = n["device"]
    assert (dev["hostname"], dev["ip"], dev["os"]["type_id"], dev["groups"]) == (
        "srv-01.example.com", "192.0.2.10", 100, [{"name": "Servidores"}],
    )
    assert {(o["type_id"], o["value"]) for o in n["observables"]} == {
        (2, "198.51.100.7"), (8, F.SHA), (1, "srv-01.example.com"),
    }
    assert {r["type"] for r in n["resources"]} == {"host", "user"}
    assert n["metadata"]["tenant_uid"] == F.TENANT and n["metadata"]["product"]["vendor_name"] == "Kaspersky"
    u = n["unmapped"]["kaspersky_xdr"]
    assert u["attacker_assets"] == ["EXAMPLE\\jdoe"] and u["victim_assets"] == ["srv-01"]
    assert u["mitre_techniques"] == ["PowerShell"] and u["original_events_total"] == 1
    _no_nulls(n)


@pytest.mark.parametrize(
    "status,resolution,activity,status_id,detail",
    [
        ("inProgress", None, 2, 2, None),
        ("inIncident", None, 2, 2, "inIncident"),
        ("closed", "falsePositive", 3, 4, "falsePositive"),
    ],
)
def test_alert_lifecycle(status, resolution, activity, status_id, detail) -> None:
    extra = {"StatusResolution": resolution} if resolution else {}
    raw = F.alert(1, datetime(2026, 12, 1, 11, 0), created=datetime(2026, 12, 1, 10, 0), status=status, **extra)
    n = _normalize("kaspersky_xdr.alert", raw)
    assert (n["activity_id"], n["status_id"]) == (activity, status_id)
    assert n.get("status_detail") == detail
    _no_nulls(n)


def test_minimal_alert_still_maps_without_nulls() -> None:
    raw = {"ID": 9, "InternalID": F.uid(9), "TenantID": F.TENANT, "CreatedAt": "2026-12-01T10:00:00Z",
           "UpdatedAt": "2026-12-01T10:00:00Z", "Severity": "medium", "Status": "new"}
    n = _normalize("kaspersky_xdr.alert", raw)
    assert n["finding_info"]["title"] == "Kaspersky XDR alert" and n["severity_id"] == 3
    for absent in ("device", "observables", "resources", "status_detail", "confidence_id"):
        assert absent not in n
    _no_nulls(n)


def test_incident_is_an_incident_finding_with_priority_assignee_and_its_alerts() -> None:
    raw = F.incident(1, datetime(2026, 12, 1, 10, 0))
    n = _normalize("kaspersky_xdr.incident", raw)
    assert (n["class_uid"], n["activity_id"], n["type_uid"], n["status_id"]) == (2005, 1, 200501, 1)
    assert (n["severity_id"], n["priority_id"]) == (5, 3)
    assert n["assignee"] == {"name": "analista", "uid": "op-1"}
    assert n["finding_info"]["uid"] == raw["InternalID"] and n["finding_info"]["title"] == raw["Name"]
    assert n["finding_info_list"] == [{"uid": F.uid(1)}, {"uid": F.uid(2)}] and n["count"] == 2
    assert n["unmapped"]["kaspersky_xdr"]["creation_type"] == "auto"
    _no_nulls(n)


@pytest.mark.parametrize(
    "status,resolution,activity,status_id,verdict",
    [("hold", None, 2, 3, None), ("closed", "truePositive", 3, 5, 2), ("closed", "merged", 3, 5, 10)],
)
def test_incident_lifecycle_and_verdict(status, resolution, activity, status_id, verdict) -> None:
    extra = {"StatusResolution": resolution} if resolution else {}
    raw = F.incident(1, datetime(2026, 12, 1, 12, 0), created=datetime(2026, 12, 1, 10, 0), status=status, **extra)
    n = _normalize("kaspersky_xdr.incident", raw)
    assert (n["activity_id"], n["status_id"]) == (activity, status_id)
    assert n.get("verdict_id") == verdict
    _no_nulls(n)


def test_incident_without_alerts_lists_itself_and_uses_priority_as_severity() -> None:
    raw = {"ID": 3, "InternalID": F.uid(3), "TenantID": F.TENANT, "Name": "Manual",
           "CreatedAt": "2026-12-01T10:00:00Z", "UpdatedAt": "2026-12-01T10:00:00Z",
           "Priority": "medium", "Status": "new", "CreationType": "manual"}
    n = _normalize("kaspersky_xdr.incident", raw)
    assert n["finding_info_list"] == [{"uid": F.uid(3), "title": "Manual"}]
    assert (n["severity_id"], n["priority_id"], n["status_id"]) == (3, 2, 1)
    assert "count" not in n
    _no_nulls(n)

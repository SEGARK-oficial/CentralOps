"""Vicarius vRx (External Data API: ``incidentEvent``, ``taskEndpointsEvent``, ``endpoint``).

Os riscos que estes testes travam:

- **perder registro** — empate no instante do limite de página (a doc só tem
  ``>``), lote inteiro no mesmo instante (o keyset não anda), teto por ciclo sem
  retomada, throttling que reverte o lido, offset além de 10 000 (erro da API);
- **repetir registro** — empate relido no ciclo seguinte, retrato do inventário
  repetido dentro do mesmo retrato, chave de dedupe que muda depois do
  enriquecimento;
- **vazar a chave** — mensagem de erro, ``request_info`` ou teste de conexão;
- **falar com o host errado** — redirect seguido, http em claro;
- **OCSF errado** — classe/atividade/status fora do enum, ``null`` onde o campo
  deveria faltar, CVE fora de ``vulnerabilities[].cve``.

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

from . import _vicarius_vrx_fixtures as F
from ..base import CollectorContext
from ..normalize import engine as E
from ..normalize.defaults import load_default_rules
from ..normalize.ocsf import validator as V
from ..registry import get, get_platform
from ..vendors import vicarius_vrx as X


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
    """``session.get`` roteado para um ``FakeVrx`` por caminho."""

    def __init__(self, *servers: F.FakeVrx) -> None:
        self.servers = {s.path: s for s in servers}
        self.requests: List[Dict[str, Any]] = []

    def get(self, url: str, *, params: Sequence[Tuple[str, str]], headers: Dict[str, str], **kwargs: Any) -> _Resp:
        parts = urlsplit(url)
        assert parts.path.startswith(F.API_PREFIX + "/"), url
        path = parts.path[len(F.API_PREFIX) + 1:]
        self.requests.append({"url": url, "path": path, "params": list(params), "headers": dict(headers), **kwargs})
        server = self.servers.get(path) or next(iter(self.servers.values()))
        result = server.handle(path, params, headers)
        status, body = result[0], result[1]
        hdrs = result[2] if len(result) > 2 else None
        return _Resp(URL(url), status, body, hdrs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _ctx(session, cursor: Optional[Dict[str, Any]] = None, *, bounded: bool = True) -> CollectorContext:
    return CollectorContext(
        integration_id=77,
        organization_id=3,
        platform="vicarius_vrx",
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
    state = {"base_url": F.BASE_URL, "token": F.TOKEN, "verify_ssl": True}
    monkeypatch.setattr(X, "_load_settings", lambda integration_id: dict(state))
    return state


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    waits: List[float] = []

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(X.asyncio, "sleep", _sleep)
    return waits


_CLS = {
    X.EVENTS.path: X.VicariusEventsCollector,
    X.ACTIVITY.path: X.VicariusActivityCollector,
    "endpoint/search": X.VicariusAssetsCollector,
}


async def _run(server: F.FakeVrx, cursor: Optional[Dict[str, Any]] = None, *, bounded: bool = True):
    session = FakeSession(server)
    collector = _CLS[server.path](_ctx(session, cursor, bounded=bounded))
    events = [ev async for ev in collector.collect()]
    return collector, events, session


def _q(req: Dict[str, Any]) -> Dict[str, str]:
    return dict(req["params"])


def _ids(events: Sequence[Dict[str, Any]]) -> List[str]:
    return [e.get("_id") or e.get("vrxId") for e in events]


def _ago(**kw: Any) -> datetime:
    return F.now() - timedelta(**kw)


def _cursor_at(at: datetime, unit: str = "ns", **extra: Any) -> Dict[str, Any]:
    value = F.ns(at) if unit == "ns" else F.ms(at)
    return {"after": value, "since": X._iso(at), "auth": "token", **extra}


# ══ Configuração e registro ═════════════════════════════════════════════


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("acme", "https://acme.vicarius.cloud"),
        ("acme.vicarius.cloud", "https://acme.vicarius.cloud"),
        ("https://acme.vicarius.cloud/", "https://acme.vicarius.cloud"),
        ("https://acme.vicarius.cloud/vicarius-external-data-api/", "https://acme.vicarius.cloud"),
        ("https://acme.vicarius.cloud/dashboard/assets?tab=1", "https://acme.vicarius.cloud"),
        ("  https://ACME.vicarius.cloud  ", "https://acme.vicarius.cloud"),
    ],
)
def test_api_base_accepts_name_host_or_pasted_url(raw: str, expected: str) -> None:
    assert X.api_base(raw).lower() == expected


@pytest.mark.parametrize("raw", ["", "   ", "http://acme.vicarius.cloud", "ftp://acme.vicarius.cloud"])
def test_api_base_rejects_empty_and_cleartext(raw: str) -> None:
    with pytest.raises(X.VicariusConfigError):
        X.api_base(raw)


def test_token_accepts_a_pasted_bearer_prefix_and_never_echoes_it() -> None:
    assert X.check_token(f"Bearer {F.TOKEN}") == F.TOKEN
    for bad in ("", "short", "has space inside the key 123"):
        with pytest.raises(X.VicariusConfigError) as exc:
            X.check_token(bad)
        assert bad.strip() == "" or bad not in str(exc.value)


def test_platform_and_streams_are_registered() -> None:
    plat = get_platform("vicarius_vrx")
    assert plat is not None and plat.display_name == "Vicarius vRx" and plat.test_fn is X._vicarius_probe
    assert plat.icon_id == "vicarius"  # casa com BRAND_IDS do frontend (src/lib/brand-icons.tsx)
    assert plat.required_secrets == ("client_secret",)
    assert {"collect:events", "collect:activity", "collect:assets", "auth:test"} <= set(plat.capabilities)
    assert [f.key for f in plat.auth_fields] == ["base_url", "client_secret", "verify_ssl"]
    assert get("vicarius_vrx", "events").schedule == timedelta(minutes=5)
    assert get("vicarius_vrx", "activity").collector_cls is X.VicariusActivityCollector
    assert get("vicarius_vrx", "assets").collector_cls is X.VicariusAssetsCollector


def test_the_documented_quota_is_configured_for_the_distributed_limiter() -> None:
    from ...core.config import Settings

    limits = Settings.model_fields["RATE_LIMITS_BY_VENDOR"].default["vicarius_vrx"]
    assert 0 < limits["per_minute"] < 60


@pytest.mark.parametrize(
    "value,expected",
    [
        (1_785_000_000, "2026-07-25T17:20:00Z"),  # s
        (1_785_000_000_123, "2026-07-25T17:20:00.123Z"),  # ms
        (1_785_000_000_123_456, "2026-07-25T17:20:00.123456Z"),  # µs
        (1_785_000_000_123_456_789, "2026-07-25T17:20:00.123456Z"),  # ns (truncado ao µs)
        ("1785000000123", "2026-07-25T17:20:00.123Z"),
        (None, None), (0, None), (True, None), ("x", None),
    ],
)
def test_epoch_of_any_unit_becomes_iso(value: Any, expected: Optional[str]) -> None:
    assert X.epoch_to_iso(value) == expected


@pytest.mark.parametrize(
    "record,kind",
    [
        ({"incidentEventIncidentEventType": "DetectedVulnerability", "incidentEventVulnerability": {"a": 1}}, ("vulnerability", "detected")),
        ({"incidentEventIncidentEventType": "MitigatedVulnerability"}, ("vulnerability", "mitigated")),
        ({"incidentEventIncidentEventType": "Something", "incidentEventVulnerability": {"a": 1}}, ("vulnerability", "detected")),
        ({"incidentEventIncidentEventType": "ProcessMemoryAbuseProtected"}, ("detection", "protected")),
        ({"incidentEventIncidentEventType": "ProcessMemoryAbuseMonitored"}, ("detection", "monitored")),
        ({"incidentEventIncidentEventType": "NewAsset"}, ("event", "detected")),
        ({}, ("event", "detected")),
    ],
)
def test_event_kind_decides_by_vulnerability_object_then_name(record: Dict[str, Any], kind: Tuple[str, str]) -> None:
    assert X._event_kind(record) == kind


# ══ Eventos: keyset, empate, bloco denso ════════════════════════════════


@pytest.mark.asyncio
async def test_cold_start_reads_the_last_day_until_now_minus_settle_lag_with_the_key_only_in_the_header() -> None:
    inside = [F.cve_event(1, _ago(hours=23)), F.cve_event(2, _ago(minutes=30))]
    outside = [F.cve_event(3, _ago(hours=25)), F.cve_event(4, _ago(minutes=2))]
    server = F.FakeVrx(X.EVENTS.path, inside + outside)
    collector, events, session = await _run(server)
    assert _ids(events) == ["ie-00000001", "ie-00000002"]
    (req,) = session.requests
    q = _q(req)
    assert q["from"] == "0" and q["size"] == "500" and q["sort"] == "+analyticsEventCreatedAtNano"
    lo, hi = (int(c.split("<")[-1].split(">")[-1]) for c in q["q"].split(";"))
    assert q["q"].startswith("analyticsEventCreatedAtNano>") and ";analyticsEventCreatedAtNano<" in q["q"]
    assert abs(hi - F.ns(_ago(minutes=5))) < 60 * 10**9 and abs(lo + 1 - F.ns(_ago(hours=24, minutes=5))) < 60 * 10**9
    assert req["headers"]["vicarius-token"] == F.TOKEN and "Authorization" not in req["headers"]
    assert F.TOKEN not in req["url"] and all(F.TOKEN not in v for _, v in req["params"])
    assert req["allow_redirects"] is False
    cur = collector.ctx.cursor
    assert cur["after"] == hi and cur["auth"] == "token" and "seen" not in cur
    assert collector.ctx.hit_cycle_cap is False
    assert X.VicariusEventsCollector.watermark_at(cur) == X._from_native(hi, "ns")


@pytest.mark.asyncio
async def test_pages_walk_by_keyset_with_from_always_zero_and_nothing_lost() -> None:
    base = _ago(hours=3)
    records = [F.cve_event(i, base + timedelta(seconds=i)) for i in range(1, 1201)]
    server = F.FakeVrx(X.EVENTS.path, records)
    _, events, session = await _run(server, _cursor_at(_ago(hours=4)))
    assert _ids(events) == [r["_id"] for r in records]
    assert len(session.requests) == 3 and all(_q(r)["from"] == "0" for r in session.requests)
    second = _q(session.requests[1])["q"]
    assert second.startswith(f"analyticsEventCreatedAtNano>{records[499]['analyticsEventCreatedAtNano'] - 1};")


@pytest.mark.asyncio
async def test_a_tie_on_the_page_boundary_is_neither_lost_nor_repeated() -> None:
    base = _ago(hours=3)
    records = [F.cve_event(i, base + timedelta(seconds=i)) for i in range(1, 499)]
    tie_ns = F.ns(base + timedelta(seconds=600))
    records += [F.cve_event(1000 + i, base, nano=tie_ns) for i in range(5)]
    records += [F.cve_event(2000 + i, base + timedelta(seconds=700 + i)) for i in range(3)]
    server = F.FakeVrx(X.EVENTS.path, records)
    _, events, _ = await _run(server, _cursor_at(_ago(hours=4)))
    ids = _ids(events)
    assert sorted(ids) == sorted(r["_id"] for r in records) and len(ids) == len(set(ids))


@pytest.mark.asyncio
async def test_the_tie_memory_carries_to_the_next_cycle_only_the_new_one_comes_out() -> None:
    at = _ago(hours=1)
    tie = F.ns(at)
    old = [F.cve_event(i, at, nano=tie) for i in range(1, 4)]
    new = F.cve_event(9, at, nano=tie)
    server = F.FakeVrx(X.EVENTS.path, old + [new])
    cursor = {"after": tie, "since": X._iso(at), "seen": [r["_id"] for r in old], "auth": "token"}
    collector, events, session = await _run(server, cursor)
    assert _ids(events) == ["ie-00000009"]
    assert _q(session.requests[0])["q"].startswith(f"analyticsEventCreatedAtNano>{tie - 1};")


@pytest.mark.asyncio
async def test_a_full_page_in_the_same_instant_is_paged_by_offset_inside_it() -> None:
    at = _ago(hours=1)
    tie = F.ns(at)
    burst = [F.cve_event(i, at, nano=tie) for i in range(1, 1201)]
    after = [F.cve_event(5000, at + timedelta(seconds=5))]
    server = F.FakeVrx(X.EVENTS.path, burst + after)
    collector, events, session = await _run(server, _cursor_at(_ago(hours=2)))
    ids = _ids(events)
    assert sorted(ids) == sorted(r["_id"] for r in burst + after) and len(ids) == len(set(ids))
    dense = [_q(r) for r in session.requests if "==" in _q(r)["q"]]
    assert [d["from"] for d in dense] == ["0", "500", "1000"]
    assert all(d["q"] == f"analyticsEventCreatedAtNano=={tie}" for d in dense)
    assert "dense_from" not in collector.ctx.cursor


@pytest.mark.asyncio
async def test_dense_block_cut_by_the_cap_resumes_at_the_saved_offset() -> None:
    at = _ago(hours=1)
    tie = F.ns(at)
    burst = [F.cve_event(i, at, nano=tie) for i in range(1, 1201)]
    server = F.FakeVrx(X.EVENTS.path, burst)
    cursor = {"after": tie, "since": X._iso(at), "dense_from": 500, "auth": "token"}
    collector, events, session = await _run(server, cursor)
    assert _q(session.requests[0])["from"] == "500"
    assert _ids(events) == [r["_id"] for r in burst[500:]]


@pytest.mark.asyncio
async def test_cycle_cap_stops_signals_backlog_and_the_next_cycle_resumes_without_loss() -> None:
    base = _ago(hours=20)
    records = [F.cve_event(i, base + timedelta(seconds=i)) for i in range(1, 12_001)]
    server = F.FakeVrx(X.EVENTS.path, records)
    first, events1, session1 = await _run(server, _cursor_at(_ago(hours=21)))
    assert len(session1.requests) == X._MAX_REQUESTS_PER_CYCLE and first.ctx.hit_cycle_cap is True
    assert first.ctx.cursor["after"] == records[len(events1) - 1]["analyticsEventCreatedAtNano"]
    second, events2, _ = await _run(server, first.ctx.cursor)
    ids = _ids(events1) + _ids(events2)
    assert ids == [r["_id"] for r in records]


@pytest.mark.asyncio
async def test_backfill_drains_without_cap_and_leaves_the_poll_cursor_alone() -> None:
    base = _ago(days=3)
    records = [F.cve_event(i, base + timedelta(seconds=i)) for i in range(1, 12_001)]
    server = F.FakeVrx(X.EVENTS.path, records)
    cursor = {
        **_cursor_at(_ago(minutes=10)),
        "backfill_from_ts": (base - timedelta(hours=1)).isoformat() + "+00:00",
        "backfill_to_ts": (base + timedelta(days=1)).isoformat() + "+00:00",
    }
    collector, events, session = await _run(server, dict(cursor), bounded=False)
    assert len(events) == 12_000 and len(session.requests) > X._MAX_REQUESTS_PER_CYCLE
    assert collector.ctx.cursor == cursor and collector.ctx.hit_cycle_cap is False


@pytest.mark.asyncio
async def test_record_without_id_gets_a_stable_content_key_used_by_dedupe() -> None:
    raw = F.cve_event(1, _ago(hours=1))
    raw.pop("_id")
    server = F.FakeVrx(X.EVENTS.path, [raw])
    collector, (ev,), _ = await _run(server, _cursor_at(_ago(hours=2)))
    assert ev["vrxId"].startswith("sha1:")
    assert collector.extract_message_id(ev) == ev["vrxId"] == X._content_key(raw)


@pytest.mark.asyncio
async def test_unreadable_cursor_restarts_cold_instead_of_failing() -> None:
    server = F.FakeVrx(X.EVENTS.path, [F.cve_event(1, _ago(hours=2))])
    _, events, _ = await _run(server, {"after": "lixo", "since": "x"})
    assert _ids(events) == ["ie-00000001"]


# ══ Erros, throttling, autenticação e segredo ═══════════════════════════


@pytest.mark.asyncio
@pytest.mark.parametrize("status,needle", [(401, "chave de API recusada"), (403, "acesso negado"), (404, "nome do dashboard"), (500, "HTTP 500")])
async def test_http_errors_are_client_response_errors_without_the_key(status: int, needle: str) -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(status, {"message": f"denied for {F.TOKEN}"})] * 2
    with pytest.raises(X.VicariusApiError) as exc:
        await _run(server, _cursor_at(_ago(hours=1)))
    assert exc.value.status == status and needle in exc.value.message
    assert F.TOKEN not in str(exc.value) and F.TOKEN not in repr(exc.value.request_info)


@pytest.mark.asyncio
async def test_failed_result_code_with_http_200_is_an_error() -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(200, {"serverResponseResult": {"serverResponseResultCode": "FAILED",
                                                     "serverResponseResultMessage": f"bad query {F.TOKEN}"}})]
    with pytest.raises(X.VicariusContractError, match="FAILED") as exc:
        await _run(server, _cursor_at(_ago(hours=1)))
    assert F.TOKEN not in str(exc.value)


@pytest.mark.asyncio
async def test_bad_shape_is_a_contract_error() -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(200, {"serverResponseObject": "não é lista"})]
    with pytest.raises(X.VicariusContractError):
        await _run(server, _cursor_at(_ago(hours=1)))


@pytest.mark.asyncio
async def test_capitalized_envelope_is_accepted() -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(200, {"ServerResponseObject": [F.cve_event(1, _ago(hours=1))]})]
    _, events, _ = await _run(server, _cursor_at(_ago(hours=2)))
    assert _ids(events) == ["ie-00000001"]


@pytest.mark.asyncio
async def test_redirect_is_refused() -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(302, None, {"Location": "https://evil.example.net/"})]
    with pytest.raises(X.VicariusApiError, match="redirecionamento recusado"):
        await _run(server, _cursor_at(_ago(hours=1)))


@pytest.mark.asyncio
async def test_bearer_only_server_is_reached_by_the_fallback_and_remembered() -> None:
    server = F.FakeVrx(X.EVENTS.path, [F.cve_event(1, _ago(hours=1))], accept=("bearer",))
    collector, events, session = await _run(server, {"after": F.ns(_ago(hours=2))})
    assert _ids(events) == ["ie-00000001"]
    assert "vicarius-token" in session.requests[0]["headers"]
    assert session.requests[1]["headers"]["Authorization"] == f"Bearer {F.TOKEN}"
    assert collector.ctx.cursor["auth"] == "bearer"
    _, _, again = await _run(server, {**collector.ctx.cursor, "after": F.ns(_ago(hours=2))})
    assert "vicarius-token" not in again.requests[0]["headers"]


@pytest.mark.asyncio
async def test_a_remembered_scheme_is_not_retried_with_the_other_one() -> None:
    server = F.FakeVrx(X.EVENTS.path, accept=())
    with pytest.raises(X.VicariusApiError) as exc:
        await _run(server, _cursor_at(_ago(hours=1)))
    assert exc.value.status == 401 and len(server.calls) == 1


@pytest.mark.asyncio
async def test_short_throttling_waits_the_vendor_header_inside_the_cycle(_no_sleep) -> None:
    server = F.FakeVrx(X.EVENTS.path, [F.cve_event(1, _ago(hours=1))])
    server.script = [(429, {}, {"X-Rate-Limit-Retry-After-Seconds": "7"})]
    _, events, _ = await _run(server, _cursor_at(_ago(hours=2)))
    assert _ids(events) == ["ie-00000001"] and _no_sleep == [7]


@pytest.mark.asyncio
async def test_long_throttling_before_any_progress_goes_to_celery_with_retry_after() -> None:
    server = F.FakeVrx(X.EVENTS.path)
    server.script = [(429, {}, {"X-Rate-Limit-Retry-After-Seconds": "120"})]
    with pytest.raises(X.VicariusRateLimitedError) as exc:
        await _run(server, _cursor_at(_ago(hours=1)))
    assert exc.value.retry_after == 120


@pytest.mark.asyncio
async def test_throttling_after_progress_ends_the_cycle_keeping_what_was_read() -> None:
    base = _ago(hours=5)
    records = [F.cve_event(i, base + timedelta(seconds=i)) for i in range(1, 801)]
    server = F.FakeVrx(X.EVENTS.path, records)
    original = server.handle

    def handle(path, params, headers):
        if len(server.calls) == 1:
            server.calls.append({})
            return (429, {}, {"X-Rate-Limit-Retry-After-Seconds": "300"})
        return original(path, params, headers)

    server.handle = handle  # type: ignore[assignment]
    collector, events, _ = await _run(server, _cursor_at(_ago(hours=6)))
    assert len(events) == 500
    assert collector.ctx.cursor["after"] == records[499]["analyticsEventCreatedAtNano"]


@pytest.mark.asyncio
async def test_local_quota_timeout_is_treated_as_throttling() -> None:
    class _Exhausted:
        async def acquire(self, tenant_id, vendor):
            raise TimeoutError("rate_limit: deadline excedido")

    session = FakeSession(F.FakeVrx(X.EVENTS.path))
    ctx = _ctx(session, _cursor_at(_ago(hours=1)))
    ctx.rate_limiter = _Exhausted()
    with pytest.raises(X.VicariusRateLimitedError):
        [ev async for ev in X.VicariusEventsCollector(ctx).collect()]


# ══ Atividade (tarefas) ═════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_activity_walks_the_millisecond_field_and_derives_the_task_status() -> None:
    records = [F.task_event(1, _ago(hours=2), status="Failed"), F.task_event(2, _ago(hours=1), status="Succeeded")]
    server = F.FakeVrx(X.ACTIVITY.path, records)
    collector, events, session = await _run(server)
    q = _q(session.requests[0])
    assert q["sort"] == "+analyticsEventCreatedAt" and q["q"].startswith("analyticsEventCreatedAt>")
    assert [e["vrxTaskStatus"] for e in events] == ["Failed", "Succeeded"]
    assert len(str(collector.ctx.cursor["after"])) == 13  # ms
    assert X.VicariusActivityCollector.watermark_at(collector.ctx.cursor) is not None


# ══ Inventário ══════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_snapshot_walks_endpoint_id_and_waits_twelve_hours_for_the_next() -> None:
    records = [F.asset(i) for i in range(1, 1201)]
    server = F.FakeVrx("endpoint/search", records)
    collector, events, session = await _run(server)
    assert len(events) == 1200 and len({e["vrxSnapshotAt"] for e in events}) == 1
    assert [_q(r).get("q") for r in session.requests] == [None, "endpointId>525500", "endpointId>526000"]
    assert all(_q(r)["sort"] == "+endpointId" for r in session.requests)
    cur = collector.ctx.cursor
    assert set(cur) == {"done_at", "auth"}
    _, again, quiet = await _run(server, cur)
    assert again == [] and quiet.requests == []
    stale = {"done_at": X._iso(F.now() - timedelta(hours=13)), "auth": "token"}
    _, fresh, _ = await _run(server, stale)
    assert len(fresh) == 1200 and fresh[0]["vrxSnapshotAt"] != events[0]["vrxSnapshotAt"]


@pytest.mark.asyncio
async def test_snapshot_cut_by_the_cap_resumes_the_same_snapshot() -> None:
    records = [F.asset(i) for i in range(1, 12_001)]
    server = F.FakeVrx("endpoint/search", records)
    first, part1, _ = await _run(server)
    assert first.ctx.hit_cycle_cap is True and first.ctx.cursor["run"] and first.ctx.cursor["after"] == 535000
    second, part2, _ = await _run(server, first.ctx.cursor)
    assert len(part1) + len(part2) == 12_000
    assert {e["vrxSnapshotAt"] for e in part1 + part2} == {first.ctx.cursor["run"]}
    assert "run" not in second.ctx.cursor and second.ctx.cursor["done_at"] == first.ctx.cursor["run"]
    ids = [first.extract_message_id(e) for e in part1 + part2]
    assert len(ids) == len(set(ids))


@pytest.mark.asyncio
async def test_assets_without_endpoint_id_are_a_contract_error() -> None:
    raw = F.asset(1)
    raw.pop("endpointId")
    with pytest.raises(X.VicariusContractError):
        await _run(F.FakeVrx("endpoint/search", [raw]))


def test_inventory_has_no_temporal_watermark() -> None:
    assert X.VicariusAssetsCollector.watermark_at({"done_at": "2026-07-24T10:00:00Z"}) is None


# ══ Teste de conexão ════════════════════════════════════════════════════


def _servers(accept: Tuple[str, ...] = ("token",)) -> Tuple[F.FakeVrx, ...]:
    return (
        F.FakeVrx("endpoint/search", [F.asset(1)], accept=accept),
        F.FakeVrx(X.EVENTS.path, [F.cve_event(1, datetime(2026, 12, 1, 8, 0))], accept=accept),
        F.FakeVrx(X.ACTIVITY.path, [], accept=accept),
    )


async def _probe(monkeypatch, servers: Tuple[F.FakeVrx, ...], **cfg: Any):
    monkeypatch.setattr(X.aiohttp, "ClientSession", lambda **kw: FakeSession(*servers))
    base = {"base_url": F.BASE_URL, "client_secret": F.TOKEN, "verify_ssl": True}
    base.update(cfg)
    return await X._vicarius_probe(base)


@pytest.mark.asyncio
async def test_probe_passes_reporting_the_header_and_the_latest_event(monkeypatch) -> None:
    res = await _probe(monkeypatch, _servers())
    assert res.ok, res.detail
    assert "header vicarius-token" in res.detail and "eventos: ok, mais recente em 2026-12-01T08:00:00Z" in res.detail
    assert "atividade: ok, vazio" in res.detail and F.TOKEN not in res.detail


@pytest.mark.asyncio
async def test_probe_finds_the_bearer_scheme(monkeypatch) -> None:
    res = await _probe(monkeypatch, _servers(accept=("bearer",)))
    assert res.ok and "Authorization: Bearer" in res.detail


@pytest.mark.asyncio
async def test_probe_fails_on_a_rejected_key_without_echoing_it(monkeypatch) -> None:
    res = await _probe(monkeypatch, _servers(accept=()))
    assert not res.ok and "chave de API recusada" in res.detail and F.TOKEN not in res.detail


@pytest.mark.asyncio
async def test_probe_names_the_stream_that_fails(monkeypatch) -> None:
    servers = _servers()
    servers[2].script = [(403, {"message": "forbidden"})]
    res = await _probe(monkeypatch, servers)
    assert not res.ok and "atividade: acesso negado" in res.detail and "ativos: ok" in res.detail


@pytest.mark.asyncio
async def test_probe_rejects_bad_config_without_network(monkeypatch) -> None:
    servers = _servers()
    res = await _probe(monkeypatch, servers, base_url="http://corpnet.vicarius.cloud")
    assert not res.ok and all(s.calls == [] for s in servers)


# ══ Mapping: OCSF ═══════════════════════════════════════════════════════


def _normalize(event_type: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    compiled = E.compile_rules(load_default_rules("vicarius_vrx", event_type))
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



def test_detected_cve_is_a_vulnerability_finding_with_cve_cvss_device_and_product() -> None:
    n = _normalize("vicarius_vrx.event", F.emitted_event(F.cve_event(1, datetime(2026, 12, 1, 8, 0))))
    _no_nulls(n)
    assert (n["class_uid"], n["category_uid"], n["activity_id"], n["type_uid"]) == (2002, 2, 1, 200201)
    assert (n["status_id"], n["severity_id"], n["severity"]) == (1, 5, "Critical")
    assert n["time"] == 1_796_112_000_000
    (vuln,) = n["vulnerabilities"]
    assert vuln["cve"]["uid"] == "CVE-2024-3400"
    assert vuln["cve"]["cvss"] == [{"version": "3", "base_score": 10.0, "depth": "Base"}]
    assert vuln["severity"] == "Critical" and "is_fix_available" not in vuln
    assert n["finding_info"]["uid"] == "ie-00000001" and n["finding_info"]["title"].startswith("CVE-2024-3400 ")
    assert n["device"]["hostname"] == "SRV-APP01" and n["device"]["uid"].startswith("9f3c")
    assert n["unmapped"]["vicarius"]["product"] == "GlobalProtect"
    assert n["unmapped"]["vicarius"]["publisher"] == "Palo Alto Networks"
    assert n["metadata"]["uid"] == "ie-00000001" and n["metadata"]["product"]["vendor_name"] == "Vicarius"
    assert {"name": "device.hostname", "type": "Hostname", "type_id": 1, "value": "SRV-APP01"} in n["observables"]


def test_mitigated_cve_closes_the_finding() -> None:
    raw = F.cve_event(2, datetime(2026, 12, 1, 9, 0), kind="MitigatedVulnerability", sensitivity="High")
    n = _normalize("vicarius_vrx.event", F.emitted_event(raw))
    assert (n["activity_id"], n["type_uid"], n["status_id"], n["severity_id"]) == (3, 200203, 4, 4)
    assert n["vulnerabilities"][0]["is_fix_available"] is True


def test_cve_without_score_or_summary_still_maps_without_nulls() -> None:
    raw = F.cve_event(3, datetime(2026, 12, 1, 9, 0), score=None)
    del raw["incidentEventVulnerability"]["vulnerabilitySummary"]
    n = _normalize("vicarius_vrx.event", F.emitted_event(raw))
    _no_nulls(n)
    assert n["vulnerabilities"][0]["cve"] == {"uid": "CVE-2024-3400"}
    assert n["finding_info"]["title"] == "CVE-2024-3400 DetectedVulnerability"


@pytest.mark.parametrize("protected,status_id", [(True, 4), (False, 1)])
def test_process_memory_abuse_is_a_detection_finding(protected: bool, status_id: int) -> None:
    n = _normalize("vicarius_vrx.event", F.emitted_event(F.memory_event(4, datetime(2026, 12, 1, 9, 0), protected=protected)))
    _no_nulls(n)
    assert (n["class_uid"], n["activity_id"], n["type_uid"], n["status_id"], n["severity_id"]) == (2004, 1, 200401, status_id, 4)
    assert "vulnerabilities" not in n and n["device"]["hostname"] == "WS-FIN-07"


def test_inventory_change_event_is_a_base_event_without_finding_fields() -> None:
    n = _normalize("vicarius_vrx.event", F.emitted_event(F.new_asset_event(5, datetime(2026, 12, 1, 9, 0))))
    _no_nulls(n)
    assert (n["class_uid"], n["category_uid"], n["activity_id"], n["type_uid"], n["severity_id"]) == (0, 0, 0, 0, 1)
    assert "finding_info" not in n and "vulnerabilities" not in n
    assert n["metadata"]["event_code"] == "NewAsset"



@pytest.mark.parametrize(
    "status,status_id,severity_id",
    [("Failed", 2, 3), ("Succeeded", 1, 1), ("Notice", 99, 2)],
)
def test_task_result_is_a_scheduled_job_activity(status: str, status_id: int, severity_id: int) -> None:
    n = _normalize("vicarius_vrx.activity", F.emitted_activity(F.task_event(1, datetime(2026, 12, 1, 9, 0), status=status)))
    _no_nulls(n)
    assert (n["class_uid"], n["activity_id"], n["type_uid"]) == (1006, 6, 100606)
    assert (n["status_id"], n["severity_id"], n["status"]) == (status_id, severity_id, status)
    assert n["job"]["name"].startswith("2026-11 Cumulative Update")
    assert n["device"]["hostname"] == "WS-FIN-07" and n["device"]["os"] == {"name": "Windows 11 Pro", "type_id": 100}
    if status == "Failed":
        assert "0x80070643" in n["status_detail"]



def test_asset_is_a_device_inventory_info_with_os_risk_and_agent() -> None:
    n = _normalize("vicarius_vrx.asset", F.emitted_asset(F.asset(1)))
    _no_nulls(n)
    assert (n["class_uid"], n["category_uid"], n["activity_id"], n["type_uid"]) == (5001, 5, 2, 500102)
    dev = n["device"]
    assert (dev["type_id"], dev["hostname"], dev["is_managed"]) == (1, "SRV-DB01", True)
    assert dev["os"] == {"name": "Ubuntu 22.04.4 LTS", "type_id": 200}
    assert (dev["risk_score"], dev["risk_level"], dev["risk_level_id"]) == (712, "High", 3)
    assert dev["agent_list"][0]["type_id"] == 5 and dev["first_seen_time"] < dev["modified_time"]
    assert n["metadata"]["uid"] == f"{F.asset(1)['endpointHash']}@2026-12-01T09:00:00Z"
    assert n["unmapped"]["vicarius"]["alive"] is True


def test_minimal_asset_maps_without_nulls() -> None:
    raw = {"endpointId": 7, "endpointName": "HOST7"}
    n = _normalize("vicarius_vrx.asset", F.emitted_asset({**raw, "endpointHash": None}))
    _no_nulls(n)
    assert n["device"]["uid"] == "7" and n["device"]["type_id"] == 0 and "os" not in n["device"]

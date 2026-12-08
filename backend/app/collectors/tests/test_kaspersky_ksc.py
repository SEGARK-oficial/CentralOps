"""Kaspersky Security Center (KSC Open API: sessão KLOAPI, ``EventsSrvViewName``, ``FindIncidents``).

Os riscos que estes testes travam:

- **perder evento** — busca limitada aos "últimos N" (``EVP_MAX_EVENTS_SRCH_AREA``),
  ordem não explícita (o KSC devolve decrescente), teto por ciclo sem retomada,
  id menor que fica visível depois (commit atrasado), servidor ocupado que
  reverte o lido, sessão que expira no meio do ciclo;
- **repetir evento** — a sobreposição de ids reemitindo o que já saiu;
- **erro mudo** — ``PxgError`` com HTTP 200 lido como sucesso;
- **vazar credencial** — senha ou header ``KSCBasic`` em erro, log ou teste;
- **OCSF errado** — detecção que não vira Detection Finding, ``null`` em campo.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from . import _kaspersky_ksc_fixtures as F
from ..base import CollectorContext
from ..normalize import engine as E
from ..normalize.defaults import load_default_rules
from ..normalize.ocsf import validator as V
from ..registry import get, get_platform
from ..vendors import kaspersky_ksc as K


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
    def __init__(self, url: URL, status: int, body: Any, headers=None) -> None:
        self.url, self.method, self.status, self._body = url, "POST", status, body
        self.headers = CIMultiDictProxy(CIMultiDict(headers or {}))
        self.history = ()

    async def json(self, content_type=None):
        if self._body is None:
            raise ValueError("sem corpo")
        return copy.deepcopy(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    def __init__(self, server: F.FakeKsc) -> None:
        self.server = server
        self.kwargs: List[Dict[str, Any]] = []

    def post(self, url: str, *, json: Dict[str, Any], headers: Dict[str, str], **kwargs: Any) -> _Resp:
        path = urlsplit(url).path
        assert path.startswith("/api/v1.0/"), url
        self.kwargs.append(kwargs)
        result = self.server.handle(path[len("/api/v1.0/"):], json, headers)
        return _Resp(URL(url), result[0], result[1], result[2] if len(result) > 2 else None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _ctx(session, cursor=None, *, bounded=True, filters=None) -> CollectorContext:
    return CollectorContext(
        integration_id=92, organization_id=4, platform="kaspersky_ksc", headers={}, session=session,
        cursor=cursor, domain_limiter=_NoopDomainLimiter(), rate_limiter=_NoopRateLimiter(),
        redis=MagicMock(), bounded_per_cycle=bounded, filters=filters or {},
    )


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    state = {"base_url": F.BASE_URL, "username": F.USER, "password": F.PASSWORD, "vserver": "", "verify_ssl": False}
    monkeypatch.setattr(K, "_load_settings", lambda integration_id: dict(state))
    return state


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    waits: List[float] = []

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(K.asyncio, "sleep", _sleep)
    return waits


async def _run(server: F.FakeKsc, cls=K.KasperskyKscEventsCollector, cursor=None, **kw):
    session = FakeSession(server)
    collector = cls(_ctx(session, cursor, **kw))
    events = [ev async for ev in collector.collect()]
    return collector, events, session


def _methods(server: F.FakeKsc) -> List[str]:
    return [m for m, _, _ in server.calls]


# ══ Configuração ═══════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "raw,ok",
    [("https://ksc.example.com:13299", True), ("https://ksc.example.com:13299/api/v1.0", True),
     ("ksc.example.com:13299", True), ("http://ksc.example.com:13299", False),
     ("https://ksc.example.com/console", False), ("", False)],
)
def test_server_url(raw, ok) -> None:
    if ok:
        parts = urlsplit(K.server_url(raw))
        assert (parts.scheme, parts.hostname, parts.port, parts.path) == ("https", "ksc.example.com", 13299, "")
    else:
        with pytest.raises(K.KasperskyKscConfigError):
            K.server_url(raw)


def test_basic_authorization_internal_and_domain_accounts() -> None:
    assert K.basic_authorization(F.USER, F.PASSWORD) == F.AUTH
    dom = K.basic_authorization("EXAMPLE\\svc", "x")
    assert f'user="{F.b64("svc")}"' in dom and f'domain="{F.b64("EXAMPLE")}"' in dom and 'internal="0"' in dom
    upn = K.basic_authorization("svc@example.com", "x")
    assert 'internal="0"' in upn and "domain=" not in upn
    for user, pwd in (("", "x"), ("u", ""), ("\\u", "x")):
        with pytest.raises(K.KasperskyKscConfigError) as exc:
            K.basic_authorization(user, pwd)
        assert "x" != str(exc.value)


def test_unwrap_and_little_endian_ip() -> None:
    raw = {"type": "params", "value": {"a": {"type": "long", "value": 5}, "b": [{"type": "datetime", "value": "t"}],
                                       "c": {"type": "params", "value": None}}}
    assert K.unwrap(raw) == {"a": 5, "b": ["t"], "c": {}}
    assert K.ipv4_from_le(0x0A0200C0) == "192.0.2.10" and K.ipv4_from_le(0) is None and K.ipv4_from_le(True) is None


def test_platform_registration_and_severity_filter() -> None:
    plat = get_platform("kaspersky_ksc")
    assert {f.key for f in plat.auth_fields} == {"base_url", "client_id", "client_secret", "tenant_id", "verify_ssl"}
    reg = get("kaspersky_ksc", "events")
    (flt,) = reg.filters
    assert (flt.key, flt.default, flt.min, flt.max) == ("min_severity", 1, 1, 4)
    assert get("kaspersky_ksc", "incidents").collector_cls is K.KasperskyKscIncidentsCollector


# ══ Eventos ════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_cold_start_opens_a_session_reads_the_last_day_ascending_and_closes() -> None:
    server = F.FakeKsc([F.task_event(10, F.ago(hours=30)), F.virus_event(11, F.ago(hours=2)),
                        F.task_event(12, F.ago(hours=1))])
    collector, events, session = await _run(server)
    assert [e["event_db_id"] for e in events] == [11, 12]
    method, body, headers = server.calls[0]
    assert method == "Session.StartSession" and headers["Authorization"] == F.AUTH and "X-KSC-VServer" not in headers
    reset = next(b for m, b, _ in server.calls if m == "SrvView.ResetIterator")
    assert reset["wstrFilter"].startswith('(registration_time>T"')
    assert reset["pParams"] == {"EVP_MAX_EVENTS_SRCH_AREA": 0}
    assert reset["vecFieldsToOrder"] == [{"type": "params", "value": {"Name": "event_db_id", "Asc": True}}]
    assert all(h.get("X-KSC-Session") == "sess-1" for m, _, h in server.calls[1:])
    assert "Authorization" not in server.calls[1][2], "a senha só vai no StartSession"
    assert _methods(server)[-2:] == ["SrvView.ReleaseIterator", "Session.EndSession"]
    assert events[0]["KLEVP_EVENT_HOST_IP"] == "192.0.2.10" and isinstance(events[0]["event_db_id"], int)
    cur = collector.ctx.cursor
    assert cur["last_id"] == 12 and cur["recent"] == [11, 12]
    assert K.KasperskyKscEventsCollector.watermark_at(cur) is not None
    assert session.kwargs[0]["allow_redirects"] is False and session.kwargs[0]["ssl"] is False


@pytest.mark.asyncio
async def test_next_cycle_rereads_an_id_overlap_skips_what_left_and_catches_a_late_commit() -> None:
    server = F.FakeKsc([F.virus_event(1000, F.ago(minutes=5)), F.virus_event(1002, F.ago(minutes=4))])
    collector, first, _ = await _run(server)
    assert [e["event_db_id"] for e in first] == [1000, 1002]
    # 1001 só fica visível agora (transação mais longa no banco do KSC), e chega 1003.
    server.add_event(F.task_event(1001, F.ago(minutes=4)))
    server.add_event(F.task_event(1003, F.ago(minutes=1)))
    collector, second, _ = await _run(server, cursor=collector.ctx.cursor)
    reset = [b for m, b, _ in server.calls if m == "SrvView.ResetIterator"][-1]
    assert reset["wstrFilter"] == f"(event_db_id>{1002 - K._ID_OVERLAP})"
    assert [e["event_db_id"] for e in second] == [1001, 1003]
    assert collector.ctx.cursor["last_id"] == 1003


@pytest.mark.asyncio
async def test_without_search_area_zero_old_events_would_be_missed() -> None:
    """A armadilha que o ``EVP_MAX_EVENTS_SRCH_AREA=0`` fecha: o dublê limita aos últimos 100."""
    events = [F.task_event(i, F.ago(hours=10)) for i in range(1, 400)]
    server = F.FakeKsc(events, srch_area_default=100)
    collector, got, _ = await _run(server, cursor={"last_id": 0}, bounded=False)
    assert len(got) == 399


@pytest.mark.asyncio
async def test_cycle_cap_resumes_from_the_highest_id_emitted() -> None:
    total = K._CHUNK * (K._MAX_CHUNKS_PER_CYCLE + 3)
    server = F.FakeKsc([F.task_event(i, F.ago(hours=3)) for i in range(1, total + 1)])
    collector, first, _ = await _run(server, cursor={"last_id": 0})
    assert collector.ctx.hit_cycle_cap is True
    assert len(first) >= K._CHUNK * K._MAX_CHUNKS_PER_CYCLE
    cur = collector.ctx.cursor
    assert cur["last_id"] == first[-1]["event_db_id"]
    collector, second, _ = await _run(server, cursor=cur)
    ids = [e["event_db_id"] for e in first + second]
    assert ids == list(range(1, total + 1)), "nada perdido, nada repetido"


@pytest.mark.asyncio
async def test_min_severity_filter_is_pushed_to_the_ksc_query() -> None:
    server = F.FakeKsc([F.task_event(1, F.ago(minutes=5)), F.virus_event(2, F.ago(minutes=4))])
    _, events, _ = await _run(server, filters={"min_severity": 3})
    reset = next(b for m, b, _ in server.calls if m == "SrvView.ResetIterator")
    assert "(GNRL_EA_SEVERITY>2)" in reset["wstrFilter"]
    assert [e["event_db_id"] for e in events] == [2]


@pytest.mark.asyncio
async def test_virtual_server_goes_base64_in_the_session_header(_settings) -> None:
    _settings["vserver"] = "Cliente A"
    server = F.FakeKsc()
    await _run(server)
    assert server.calls[0][2]["X-KSC-VServer"] == F.b64("Cliente A")


@pytest.mark.asyncio
async def test_expired_session_mid_cycle_is_reopened_once() -> None:
    server = F.FakeKsc([F.virus_event(5, F.ago(minutes=5))])
    server.expire_session_on = "SrvView.GetRecordCount"
    _, events, _ = await _run(server)
    assert [e["event_db_id"] for e in events] == [5]
    assert len(server.sessions) == 2


@pytest.mark.asyncio
async def test_wrong_password_is_a_403_without_the_secret(_settings) -> None:
    _settings["password"] = "senha-errada-123"
    server = F.FakeKsc()
    with pytest.raises(K.KasperskyKscApiError) as exc:
        await _run(server)
    assert exc.value.status == 403 and "usuário ou senha inválidos" in exc.value.message
    text = str(exc.value) + repr(exc.value.request_info)
    assert "senha-errada-123" not in text and F.b64("senha-errada-123") not in text
    assert len(server.sessions) == 0


@pytest.mark.asyncio
async def test_pxg_error_with_http_200_is_never_read_as_success() -> None:
    server = F.FakeKsc()
    server.forced["SrvView.ResetIterator"] = [(200, {"PxgError": {"code": 1199, "module": "KLSTD", "message": "boom"}})]
    with pytest.raises(K.KasperskyKscContractError, match="1199"):
        await _run(server)
    assert "Session.EndSession" in _methods(server), "a sessão é encerrada mesmo no erro"


@pytest.mark.asyncio
async def test_busy_server_before_progress_goes_to_celery(_no_sleep) -> None:
    server = F.FakeKsc()
    server.forced["Session.StartSession"] = [(503, None, {"Retry-After": "120"})]
    with pytest.raises(K.KasperskyKscRateLimitedError) as exc:
        await _run(server)
    assert exc.value.retry_after == 120


@pytest.mark.asyncio
async def test_busy_server_after_progress_keeps_what_was_read(_no_sleep) -> None:
    server = F.FakeKsc([F.task_event(i, F.ago(hours=2)) for i in range(1, 1200)])
    calls = {"n": 0}
    orig = server.handle

    def handle(method, body, headers):
        if method == "SrvView.GetRecordRange":
            calls["n"] += 1
            if calls["n"] >= 2:  # ocupado de vez a partir do 2º bloco
                return 200, {"PxgError": {"code": 1195, "subcode": 2, "module": "KLSTD", "message": "unavailable"}}
        return orig(method, body, headers)

    server.handle = handle  # type: ignore[assignment]
    collector, events, _ = await _run(server, cursor={"last_id": 0})
    assert len(events) == K._CHUNK + 1 and collector.ctx.cursor["last_id"] == events[-1]["event_db_id"]
    assert _no_sleep == [K._DEFAULT_RETRY_AFTER] * K._INLINE_RETRIES


@pytest.mark.asyncio
async def test_backfill_uses_registration_time_and_leaves_the_cursor_alone() -> None:
    server = F.FakeKsc([F.virus_event(1, F.ago(days=5)), F.virus_event(2, F.ago(days=1))])
    cursor = {"backfill_from_ts": F.iso(F.ago(days=6)), "backfill_to_ts": F.iso(F.ago(days=3))}
    collector, events, _ = await _run(server, cursor=cursor, bounded=False)
    assert [e["event_db_id"] for e in events] == [1] and collector.ctx.cursor == cursor


# ══ Incidentes ═════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_incidents_new_ones_by_id_and_handled_ones_come_out_again() -> None:
    server = F.FakeKsc(incidents=[F.incident(7, F.ago(hours=3)), F.incident(8, F.ago(hours=2), handled=True)])
    collector, first, _ = await _run(server, K.KasperskyKscIncidentsCollector)
    assert [(i["KLINCDT_ID"], i["KLINCDT_IS_HANDLED"]) for i in first] == [(7, False), (8, True)]
    cur = collector.ctx.cursor
    assert cur["last_id"] == 8 and list(cur["watch"]) == ["7"]
    # Analista trata o 7 no console; o intervalo de acompanhamento venceu.
    server.incidents[0]["KLINCDT_IS_HANDLED"] = True
    cur["watch_at"] = F.iso(F.ago(minutes=6))
    collector, second, _ = await _run(server, K.KasperskyKscIncidentsCollector, cursor=cur)
    flts = [b["strFilter"] for m, b, _ in server.calls if m == "HostGroup.FindIncidents"]
    assert flts[-2:] == ["(KLINCDT_ID>8)", "(KLINCDT_ID=7)"]
    assert [(i["KLINCDT_ID"], i["KLINCDT_IS_HANDLED"]) for i in second] == [(7, True)]
    assert "watch" not in collector.ctx.cursor
    ids = [K.KasperskyKscIncidentsCollector.extract_message_id(None, i) for i in first + second]  # type: ignore[arg-type]
    assert len(ids) == len(set(ids))


# ══ Teste de conexão ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_probe_reports_counts_and_hides_the_password(monkeypatch) -> None:
    server = F.FakeKsc([F.virus_event(1, F.ago(hours=1))], [F.incident(1, F.ago(hours=1))])
    monkeypatch.setattr(K.aiohttp, "ClientSession", lambda **kw: FakeSession(server))
    ok = await K._kaspersky_ksc_probe({"base_url": F.BASE_URL, "client_id": F.USER, "client_secret": F.PASSWORD})
    assert ok.ok and "events: ok (1" in ok.detail and "incidents: ok (1" in ok.detail
    assert _methods(server)[-1] == "Session.EndSession"
    bad = await K._kaspersky_ksc_probe({"base_url": F.BASE_URL, "client_id": F.USER, "client_secret": "errada"})
    assert not bad.ok and "errada" not in bad.detail


# ══ Mapping ════════════════════════════════════════════════════════════


def _normalize(event_type: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    compiled = E.compile_rules(load_default_rules("kaspersky_ksc", event_type))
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


def _as_collected(rec: Dict[str, Any]) -> Dict[str, Any]:
    out = K.unwrap(F.wrap_record(rec))
    ip = K.ipv4_from_le(out.get("KLEVP_EVENT_HOST_IP_ADDRESS"))
    if ip:
        out["KLEVP_EVENT_HOST_IP"] = ip
    return out


def test_virus_found_is_a_detection_finding_with_file_hash_threat_and_device() -> None:
    n = _normalize("kaspersky_ksc.event", _as_collected(F.virus_event(11, F.ago(hours=1))))
    assert (n["class_uid"], n["activity_id"], n["type_uid"], n["severity_id"], n["status_id"]) == (2004, 1, 200401, 5, 1)
    assert n["finding_info"]["title"] == "Trojan.Win32.Agent.xyz" and n["finding_info"]["uid"] == "11"
    (ev,) = n["evidences"]
    assert ev["file"]["hashes"] == [{"algorithm_id": 3, "algorithm": "SHA-256", "value": F.SHA}]
    assert ev["user"] == {"name": "EXAMPLE\\jdoe"}
    assert (n["device"]["hostname"], n["device"]["ip"], n["device"]["groups"]) == ("WKS-042", "192.0.2.10", [{"name": "Estações"}])
    assert n["unmapped"]["kaspersky_ksc"]["detection_type"] == "Trojan"
    assert {o["type_id"] for o in n["observables"]} == {1, 2, 4, 7, 8}
    _no_nulls(n)


def test_network_attack_is_a_finding_titled_by_the_attack_without_file_evidence() -> None:
    n = _normalize("kaspersky_ksc.event", _as_collected(F.attack_event(12, F.ago(hours=1))))
    assert n["class_uid"] == 2004 and n["finding_info"]["title"] == "Intrusion.Win.MS17-010.o"
    assert "evidences" not in n and "detection_type" not in n.get("unmapped", {}).get("kaspersky_ksc", {})
    _no_nulls(n)


def test_task_event_is_a_base_event_without_finding_fields() -> None:
    n = _normalize("kaspersky_ksc.event", _as_collected(F.task_event(13, F.ago(hours=1))))
    assert (n["class_uid"], n["category_uid"], n["activity_id"], n["type_uid"], n["severity_id"]) == (0, 0, 0, 0, 1)
    for absent in ("finding_info", "evidences", "status_id", "is_alert"):
        assert absent not in n
    assert n["message"] == "Atualização de bancos concluída" and n["metadata"]["event_code"] == "KLPRCI_TaskState"
    _no_nulls(n)


@pytest.mark.parametrize("handled,activity,status_id", [(False, 1, 1), (True, 3, 4)])
def test_ksc_incident_is_an_incident_finding(handled, activity, status_id) -> None:
    raw = _as_collected(F.incident(7, F.ago(hours=3), handled=handled))
    raw[K.OBSERVED_AT] = F.iso(F.ago(minutes=1))
    n = _normalize("kaspersky_ksc.incident", raw)
    assert (n["class_uid"], n["activity_id"], n["status_id"], n["severity_id"]) == (2005, activity, status_id, 5)
    assert n["finding_info"]["title"] == "Epidemia de vírus" and n["finding_info_list"] == [{"uid": "7", "title": "Epidemia de vírus"}]
    assert n["actor"]["user"] == {"name": "jdoe", "uid": "15"} and n["device"]["hostname"] == "WKS-042"
    _no_nulls(n)

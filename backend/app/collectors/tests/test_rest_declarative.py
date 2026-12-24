"""Conector REST declarativo contra um servidor HTTP de verdade (loopback)."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web

from backend.app.collectors.base import CollectorContext
from backend.app.collectors.normalize import engine
from backend.app.collectors.rest_spec import ConnectorSpec, check_spec
from backend.app.collectors.vendors import rest_declarative as rest

NOW = int(time.time())


class _Domain:
    def slot(self, _domain):
        class _Ctx:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        return _Ctx()


class _Rate:
    def __init__(self) -> None:
        self.backoffs: List[int] = []

    async def acquire(self, *_a):
        return None

    async def backoff(self, _vendor, seconds):
        self.backoffs.append(seconds)


def _spec(auth: Dict[str, Any] | None = None, **stream: Any) -> ConnectorSpec:
    base = {"name": "logs", "path": "/v1/logs", "records_path": "items", "id_path": "id"}
    spec = ConnectorSpec.model_validate(
        {"auth": auth or {"type": "bearer"}, "streams": [{**base, **stream}]}
    )
    check_spec(spec)
    return spec


CURSOR = {"param": "since", "field": "ts", "format": "epoch_s", "lookback_minutes": 60}


class Harness:
    """Um servidor + N ciclos do coletor, levando o cursor de um para o outro."""

    def __init__(self, handler: Callable, spec: ConnectorSpec, monkeypatch) -> None:
        self.handler, self.spec, self.rate = handler, spec, _Rate()
        self.requests: List[web.Request] = []
        self.cursor: Dict[str, Any] | None = None
        self.base = ""
        self.creds = {"api_token": "k3y", "username": "ana.silva", "password": "s3nha",
                      "client_id": "cid", "client_secret": "sec"}
        self.port = 0  # o mesmo entre ciclos: a próxima URL salva traz a origem
        monkeypatch.setattr(rest, "load_credentials", lambda _id: (self.base, self.base, self.creds))

    async def _serve(self, action: Callable) -> Any:
        async def _entry(request: web.Request) -> web.StreamResponse:
            self.requests.append(request)
            result = self.handler(request)
            return await result if asyncio.iscoroutine(result) else result

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", _entry)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port, reuse_address=True)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        try:
            async with aiohttp.ClientSession() as session:
                return await action(session)
        finally:
            await runner.cleanup()

    def cycle(self, *, bounded: bool = True, window: tuple | None = None) -> List[Dict[str, Any]]:
        stream = self.spec.streams[0]
        cls = type("C", (rest.RestDeclarativeCollector,), {
            "platform": "rest_acme", "stream": stream.name, "event_type": "rest_acme.logs",
            "spec": self.spec, "stream_spec": stream,
        })

        async def _run(session):
            ctx = CollectorContext(
                integration_id=7, organization_id=1, platform="rest_acme",
                headers={"Authorization": "Bearer oauth-tok"}, session=session,
                cursor=json.loads(json.dumps(self.cursor)) if self.cursor else None,
                domain_limiter=_Domain(), rate_limiter=self.rate, redis=MagicMock(),
            )
            ctx.bounded_per_cycle = bounded
            if window:
                ctx.bounded_per_cycle = False
                ctx.cursor = {**(ctx.cursor or {}), "backfill_from_ts": window[0], "backfill_to_ts": window[1]}
            out = [e async for e in cls(ctx).collect()]
            self.cursor = ctx.cursor
            return out

        return asyncio.run(self._serve(_run))


def _items(*pairs) -> web.Response:
    return web.json_response({"items": [{"id": i, "ts": t} for i, t in pairs]})


# ── janela e borda ───────────────────────────────────────────────────────


def test_first_cycle_asks_for_lookback_then_advances_to_newest(monkeypatch):
    h = Harness(lambda r: _items(("b", NOW - 5), ("a", NOW - 50)), _spec(cursor=CURSOR), monkeypatch)
    assert [e["id"] for e in h.cycle()] == ["b", "a"]
    assert abs(int(h.requests[0].query["since"]) - (time.time() - 3900)) < 30  # 60 min + 5 de sobreposição
    # O mais novo veio primeiro: a posição é o maior horário, não o último lido.
    assert h.cursor["since_ms"] == (NOW - 5) * 1000


def test_inclusive_since_does_not_repeat_last_event_nor_lose_its_twin(monkeypatch):
    batches = [
        [("a", NOW - 9), ("b", NOW - 5)],
        [("b", NOW - 5)],
        [("b", NOW - 5), ("c", NOW - 5)],  # chegou depois, no MESMO segundo
        [("b", NOW - 5), ("c", NOW - 5)],
    ]
    h = Harness(lambda r: _items(*batches[len(h.requests) - 1]), _spec(cursor=CURSOR), monkeypatch)
    assert [[e["id"] for e in h.cycle()] for _ in batches] == [["a", "b"], [], ["c"], []]


def test_future_clock_does_not_push_the_window_forward(monkeypatch):
    h = Harness(lambda r: _items(("x", NOW + 86_400)), _spec(cursor=CURSOR), monkeypatch)
    h.cycle()
    assert h.cursor["since_ms"] <= int(time.time() * 1000)


def test_unreadable_time_keeps_the_window_where_it_was(monkeypatch):
    h = Harness(lambda r: _items(("x", "ontem")), _spec(cursor=CURSOR), monkeypatch)
    assert len(h.cycle()) == 1
    assert h.cursor["since_ms"] < (time.time() - 3000) * 1000


# ── paginação ────────────────────────────────────────────────────────────


def _numbered(total: int, size: int):
    def _handler(request: web.Request) -> web.Response:
        start = (int(request.query["page"]) - 1) * size
        return _items(*[(f"e{i}", NOW - 100) for i in range(start, min(total, start + size))])

    return _handler


def test_page_number_reads_until_empty(monkeypatch):
    spec = _spec(pagination={"type": "page", "param": "page", "size_param": "limit", "page_size": 2})
    h = Harness(_numbered(5, 2), spec, monkeypatch)
    assert [e["id"] for e in h.cycle()] == [f"e{i}" for i in range(5)]
    assert h.requests[0].query["limit"] == "2"


def test_offset_advances_by_what_was_returned(monkeypatch):
    def _handler(request):
        start = int(request.query["skip"])
        return _items(*[(f"e{i}", NOW) for i in range(start, min(5, start + 3))])

    spec = _spec(pagination={"type": "offset", "param": "skip"})
    h = Harness(_handler, spec, monkeypatch)
    assert len(h.cycle()) == 5
    assert [r.query["skip"] for r in h.requests] == ["0", "3", "5"]


def test_cap_saves_the_page_and_next_cycle_resumes_without_losing_the_newest(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 2)

    def _handler(request):
        page = int(request.query["page"])
        # Ordem decrescente: o mais novo está na PRIMEIRA página do PRIMEIRO ciclo.
        return _items((f"e{page}", NOW - page * 10)) if page <= 5 else _items()

    spec = _spec(cursor=CURSOR, pagination={"type": "page", "param": "page"})
    h = Harness(_handler, spec, monkeypatch)
    ids, sinces = [], []
    for _ in range(3):
        ids += [e["id"] for e in h.cycle()]
        sinces.append(h.cursor["since_ms"])
    assert ids == ["e1", "e2", "e3", "e4", "e5"]
    assert sinces[0] == sinces[1] < sinces[2] == (NOW - 10) * 1000
    # A janela é a MESMA enquanto se pagina: mudar o filtro deslocaria as páginas.
    assert len({r.query["since"] for r in h.requests}) == 1


def test_backfill_ignores_the_cycle_cap(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 1)
    h = Harness(_numbered(6, 2), _spec(pagination={"type": "page", "param": "page"}), monkeypatch)
    assert len(h.cycle(bounded=False)) == 6


def test_api_that_ignores_the_page_parameter_stops_instead_of_looping(monkeypatch):
    h = Harness(lambda r: _items(("a", NOW)), _spec(pagination={"type": "page", "param": "page"}), monkeypatch)
    assert len(h.cycle()) == 1
    assert len(h.requests) == 2


def test_cursor_token_and_expired_token_heals(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 1)
    expired = {"on": False}

    def _handler(request):
        token = request.query.get("after")
        if token and expired["on"]:
            return web.json_response({"error": "expired"}, status=400)
        return web.json_response({"items": [{"id": token or "first", "ts": NOW}], "next": "tok 1/+" if not token else None})

    spec = _spec(cursor=CURSOR, pagination={"type": "cursor", "param": "after", "next_path": "next"})
    h = Harness(_handler, spec, monkeypatch)
    h.cycle()
    assert h.cursor["page"] == {"value": "tok 1/+"}
    expired["on"] = True
    assert h.cycle() == []
    assert h.requests[-1].query["after"] == "tok 1/+"  # codificado e decodificado sem perda
    assert "page" not in h.cursor and h.cursor["since_ms"]


def test_first_request_4xx_is_a_real_error(monkeypatch):
    h = Harness(lambda r: web.Response(status=400), _spec(), monkeypatch)
    with pytest.raises(aiohttp.ClientResponseError):
        h.cycle()


def test_link_header_and_next_url_follow_same_origin(monkeypatch):
    def _link(request):
        if "p" in request.query:
            return _items(("b", NOW))
        return web.json_response({"items": [{"id": "a"}]}, headers={"Link": f'<{h.base}/v1/logs?p=2>; rel="next"'})

    h = Harness(_link, _spec(pagination={"type": "link_header"}), monkeypatch)
    assert [e["id"] for e in h.cycle()] == ["a", "b"]

    def _body(request):
        if "p" in request.query:
            return _items(("b", NOW))
        return web.json_response({"items": [{"id": "a"}], "next": "/v1/logs?p=2"})  # relativo

    h = Harness(_body, _spec(pagination={"type": "next_url", "next_path": "next"}), monkeypatch)
    assert [e["id"] for e in h.cycle()] == ["a", "b"]


def test_editing_the_stream_drops_the_saved_page_and_keeps_the_time(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 1)
    page = {"type": "page", "param": "page"}
    h = Harness(_numbered(9, 2), _spec(cursor=CURSOR, pagination=page), monkeypatch)
    h.cycle()
    since = h.cursor["since_ms"]
    h.spec = _spec(cursor=CURSOR, pagination=page, query={"kind": "audit"})
    h.cycle()
    assert h.requests[-1].query["page"] == "1"
    assert h.cursor["since_ms"] == since


# ── nada se perde em silêncio ─────────────────────────────────────────────


PAGED = {"type": "page", "param": "page"}
TOKEN = {"type": "cursor", "param": "after", "next_path": "next"}


def _iso(ts: int) -> str:
    # Sem fuso, como ``BackfillJob`` guarda.
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None).isoformat()


def test_late_record_is_collected_and_the_others_are_not_repeated(monkeypatch):
    batches = [[("new", NOW - 5)], [("late", NOW - 120), ("new", NOW - 5)], [("late", NOW - 120), ("new", NOW - 5)]]
    h = Harness(lambda r: _items(*batches[len(h.requests) - 1]), _spec(cursor=CURSOR), monkeypatch)
    assert [[e["id"] for e in h.cycle()] for _ in batches] == [["new"], ["late"], []]
    assert int(h.requests[1].query["since"]) == NOW - 5 - 300


def test_same_id_in_two_streams_is_not_a_duplicate():
    def _id(name):
        cls = type("C", (rest.RestDeclarativeCollector,), {"stream": name, "stream_spec": _spec().streams[0]})
        return cls.__new__(cls).extract_message_id({"id": 1})

    assert _id("alerts") != _id("audit")


def test_backfill_reads_the_requested_window_only(monkeypatch):
    old = NOW - 20 * 86_400
    h = Harness(lambda r: _items(("before", old - 10), ("in", old + 10), ("after", NOW)), _spec(cursor=CURSOR), monkeypatch)
    assert [e["id"] for e in h.cycle(window=(_iso(old), _iso(old + 60)))] == ["in"]
    assert h.requests[0].query["since"] == str(old)


def test_backfill_without_date_cursor_is_refused(monkeypatch):
    h = Harness(lambda r: _items(("a", NOW)), _spec(), monkeypatch)
    with pytest.raises(rest.RestResponseError, match="incremental"):
        h.cycle(window=(_iso(NOW - 60), _iso(NOW)))
    assert h.requests == []


def test_backfill_waits_out_429_and_fails_on_a_dead_token(monkeypatch):
    def _handler(request):
        if len(h.requests) == 2:
            return web.Response(status=429)
        token = request.query.get("after")
        return web.json_response({"items": [{"id": token or "a", "ts": NOW}], "next": None if token else "b"})

    h = Harness(_handler, _spec(cursor=CURSOR, pagination=TOKEN), monkeypatch)
    window = (_iso(NOW - 60), _iso(NOW))
    assert [e["id"] for e in h.cycle(window=window)] == ["a", "b"]

    # Concluir com sucesso aqui esconderia o pedaço que faltou.
    h = Harness(lambda r: web.Response(status=400) if "after" in r.query
                else web.json_response({"items": [{"id": "a", "ts": NOW}], "next": "b"}),
                _spec(cursor=CURSOR, pagination=TOKEN), monkeypatch)
    with pytest.raises(aiohttp.ClientResponseError):
        h.cycle(window=window)


def test_429_mid_window_keeps_the_page_and_the_next_cycle_goes_on(monkeypatch):
    def _handler(request):
        if len(h.requests) == 3:
            return web.Response(status=429)
        page = int(request.query["page"])
        return _items((f"e{page}", NOW - page)) if page <= 4 else _items()

    h = Harness(_handler, _spec(cursor=CURSOR, pagination=PAGED), monkeypatch)
    assert [e["id"] for e in h.cycle()] == ["e1", "e2"]
    assert h.cursor["page"] == {"value": 3}
    assert [e["id"] for e in h.cycle()] == ["e3", "e4"]
    assert h.cursor["since_ms"] == (NOW - 1) * 1000


@pytest.mark.parametrize("status,total,ends", [(404, 4, True), (400, 3, True), (400, 4, False), (403, 3, False)])
def test_4xx_after_the_last_page(monkeypatch, status, total, ends):
    """400 com a última página cheia também pode ser teto de offset: tem de aparecer."""
    def _handler(request):
        rows = [(f"e{i}", NOW - i) for i in range(total)][(int(request.query["page"]) - 1) * 2:][:2]
        return _items(*rows) if rows else web.Response(status=status)

    h = Harness(_handler, _spec(cursor=CURSOR, pagination=PAGED), monkeypatch)
    if ends:
        assert len(h.cycle()) == total
        assert h.cursor["since_ms"] == NOW * 1000
    else:
        with pytest.raises(aiohttp.ClientResponseError):
            h.cycle()


def test_window_stays_put_when_the_end_was_not_proven(monkeypatch):
    # A API ignora o parâmetro de página.
    h = Harness(lambda r: _items(("a", NOW)), _spec(cursor=CURSOR, pagination=PAGED), monkeypatch)
    assert len(h.cycle()) == 1 and h.cursor["since_ms"] < (NOW - 3000) * 1000
    assert h.cycle() == []

    # A API repete a última página quando o número passa do fim: isso é fim.
    h = Harness(lambda r: _items((f"e{min(3, int(r.query['page']))}", NOW)), _spec(cursor=CURSOR, pagination=PAGED), monkeypatch)
    assert len(h.cycle()) == 3 and h.cursor["since_ms"] == NOW * 1000

    # Páginas vazias com token novo: guarda o token e continua no próximo ciclo.
    def _sparse(request):
        n = int(request.query.get("after", 0))
        rows = [{"id": n, "ts": NOW - n}] if n in (0, 8) else []
        return web.json_response({"items": rows, "next": str(n + 1) if n < 8 else None})

    h = Harness(_sparse, _spec(cursor=CURSOR, pagination=TOKEN), monkeypatch)
    assert [e["id"] for e in h.cycle()] == [0]
    assert h.cursor["page"] and h.cursor["since_ms"] < (NOW - 3000) * 1000
    assert [e["id"] for e in h.cycle()] == [8]
    assert h.cursor["since_ms"] == NOW * 1000


@pytest.mark.parametrize("link", [
    '<{b}/v1/logs?fields=a,b&p=2>; rel="next"',
    '<{b}/v1/logs?p=1>; rel="prev", <{b}/v1/logs?p=2>; title="x"; rel=next',
    '<{b}/v1/logs?p=2>; rel="last next"',
])
def test_link_header_shapes(monkeypatch, link):
    h = Harness(lambda r: _items(("b", NOW)) if "p" in r.query else web.json_response(
        {"items": [{"id": "a"}]}, headers={"Link": link.format(b=h.base)}),
        _spec(pagination={"type": "link_header"}), monkeypatch)
    assert [e["id"] for e in h.cycle()] == ["a", "b"]
    assert h.requests[1].query["p"] == "2"


def test_seen_ids_are_bounded(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_SEEN_IDS", 3)
    h = Harness(lambda r: _items(*[(f"e{i}", NOW - i) for i in range(10)]), _spec(cursor=CURSOR), monkeypatch)
    assert len(h.cycle()) == 10
    assert sorted(h.cursor["seen"].values()) == [NOW - 2, NOW - 1, NOW]


def test_sync_makes_other_threads_wait_for_the_first_load(monkeypatch):
    started, release, order = threading.Event(), threading.Event(), []

    def _load():
        rest.sync()  # reentrada na mesma thread não trava nem recarrega
        started.set()
        release.wait(5)
        order.append("loaded")

    monkeypatch.setattr(rest, "_load", _load)
    monkeypatch.setattr(rest, "_state", {"expires": 0.0, "published": {}, "busy": False, "epoch": 0})
    first = threading.Thread(target=rest.sync)
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: (rest.sync(), order.append("second")))
    second.start()
    second.join(0.2)
    assert second.is_alive()
    release.set()
    first.join(5)
    second.join(5)
    assert order == ["loaded", "second"]


# ── credencial ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("link", ["https://evil.example/x", "//evil.example/x", "http://127.0.0.1:1/x"])
def test_next_page_on_another_origin_never_gets_the_credential(monkeypatch, link):
    h = Harness(lambda r: web.json_response({"items": [{"id": "a"}], "next": link}),
                _spec(pagination={"type": "next_url", "next_path": "next"}), monkeypatch)
    with pytest.raises(rest.RestResponseError, match="outro endereço"):
        h.cycle()
    assert len(h.requests) == 1


def test_saved_next_url_is_dropped_when_the_base_url_changes(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 1)
    h = Harness(lambda r: web.json_response({"items": [{"id": "a"}], "next": "/v1/logs?p=2"}),
                _spec(pagination={"type": "next_url", "next_path": "next"}), monkeypatch)
    h.cycle()
    h.cursor["page"] = {"url": "https://old.example/v1/logs?p=2"}
    h.cycle()
    assert h.requests[-1].path_qs == "/v1/logs"


def test_redirect_is_not_followed(monkeypatch):
    h = Harness(lambda r: web.Response(status=302, headers={"Location": "https://evil.example/"}), _spec(), monkeypatch)
    with pytest.raises(rest.RestResponseError, match="redirecionou"):
        h.cycle()


def test_each_auth_type_sends_what_was_declared(monkeypatch):
    cases = [
        ({"type": "bearer"}, "Authorization", "Bearer k3y"),
        ({"type": "header", "name": "Authorization", "prefix": "SSWS "}, "Authorization", "SSWS k3y"),
        ({"type": "header", "name": "X-Api-Key"}, "X-Api-Key", "k3y"),
        ({"type": "basic"}, "Authorization", "Basic YW5hLnNpbHZhOnMzbmhh"),
        ({"type": "oauth2_client_credentials", "token_path": "/t"}, "Authorization", "Bearer oauth-tok"),
    ]
    for auth, header, expected in cases:
        h = Harness(lambda r: _items(), _spec(auth), monkeypatch)
        h.cycle()
        assert h.requests[0].headers[header] == expected


def test_query_key_never_reaches_the_error_text_nor_the_cursor(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_PAGES_PER_CYCLE", 1)
    auth = {"type": "query", "name": "api_key"}
    paged = {"type": "next_url", "next_path": "next"}
    # Há APIs que devolvem a próxima URL já com a chave dentro.
    h = Harness(lambda r: web.json_response({"items": [{"id": "a"}], "next": "/v1/logs?p=2&api_key=k3y"}),
                _spec(auth, pagination=paged), monkeypatch)
    h.cycle()
    assert h.requests[0].query["api_key"] == "k3y"
    assert "k3y" not in json.dumps(h.cursor)
    h.cycle()
    assert h.requests[1].query.getall("api_key") == ["k3y"]

    h = Harness(lambda r: web.Response(status=403), _spec(auth), monkeypatch)
    with pytest.raises(aiohttp.ClientResponseError) as err:
        h.cycle()
    assert "k3y" not in str(err.value) + repr(err.value)


def test_malformed_response_does_not_leak_the_query_key():
    async def _run():
        async def _garbage(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nbad header\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(_garbage, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            async with aiohttp.ClientSession() as session:
                await rest.request_json(session, rest.Connection(base, {}, ("api_key", "k3y")), base + "/x")
        finally:
            server.close()

    with pytest.raises(rest.RestResponseError, match="inválida") as err:
        asyncio.run(_run())
    assert "k3y" not in str(err.value)
    assert err.value.__suppress_context__  # o erro do aiohttp, com a URL, não vai para o log


def test_secret_with_line_break_is_refused(monkeypatch):
    h = Harness(lambda r: _items(), _spec(), monkeypatch)
    h.creds["api_token"] = "a\r\nX-Evil: 1"
    with pytest.raises(rest.RestResponseError, match="caractere inválido"):
        h.cycle()
    assert h.requests == []


def test_429_registers_backoff(monkeypatch):
    h = Harness(lambda r: web.Response(status=429, headers={"Retry-After": "12"}), _spec(), monkeypatch)
    with pytest.raises(rest.RestRateLimitedError):
        h.cycle()
    assert h.rate.backoffs == [12]


def test_oversized_and_non_json_bodies_are_refused(monkeypatch):
    monkeypatch.setattr(rest, "_MAX_BODY_BYTES", 1000)
    h = Harness(lambda r: web.json_response({"items": ["x" * 2000]}), _spec(), monkeypatch)
    with pytest.raises(rest.RestResponseError, match="maior"):
        h.cycle()
    h = Harness(lambda r: web.Response(text="<html>"), _spec(), monkeypatch)
    with pytest.raises(rest.RestResponseError, match="não é JSON"):
        h.cycle()


@pytest.mark.parametrize("url", ["http://169.254.169.254", "http://[fe80::1]", "http://[::ffff:169.254.169.254]"])
def test_cloud_metadata_address_is_refused(url):
    with pytest.raises(rest.RestResponseError, match="não permitido"):
        asyncio.run(rest.refuse_metadata(url))


def test_oauth_token_request(monkeypatch):
    async def _handler(request):
        form = await request.post()
        assert (form["grant_type"], form["client_id"], form["scope"]) == ("client_credentials", "cid", "r")
        return web.json_response({"access_token": "t", "expires_in": "900"})

    auth = {"type": "oauth2_client_credentials", "token_path": "/oauth/token", "scope": "r"}
    h = Harness(_handler, _spec(auth), monkeypatch)
    token = asyncio.run(h._serve(lambda s: rest.fetch_token(s, h.spec, h.base, h.creds)))
    assert token == {"access_token": "t", "expires_in": 900}


# ── prévia ───────────────────────────────────────────────────────────────


def _preview(h: Harness) -> Dict[str, Any]:
    return asyncio.run(h._serve(
        lambda s: rest.preview(h.spec, h.spec.streams[0], {"base_url": h.base, "api_token": "k3y"})
    ))


def test_preview_says_what_the_definition_failed_to_find(monkeypatch):
    ok = _preview(Harness(lambda r: _items(("a", NOW), ("b", NOW)), _spec(cursor=CURSOR), monkeypatch))
    assert ok["record_count"] == 2 and ok["warnings"] == []

    wrong = _preview(Harness(lambda r: _items(("a", NOW)), _spec(records_path="data"), monkeypatch))
    assert wrong["warnings"] == ["records_missing"] and wrong["top_level_keys"] == ["items"]

    bad = _preview(Harness(lambda r: _items(("a", "x")), _spec(id_path="uuid", cursor=CURSOR), monkeypatch))
    assert bad["warnings"] == ["id_missing", "time_unreadable"]

    same = _preview(Harness(lambda r: _items(("a", 1), ("a", 2)), _spec(), monkeypatch))
    assert same["warnings"] == ["id_repeated"]


# ── definição ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("change,message", [
    ({"path": "//evil.example/x"}, "caminho relativo"),
    ({"path": "/a/../b"}, "caminho relativo"),
    ({"path": "https://evil.example"}, "caminho relativo"),
    ({"records_path": "a[["}, "JMESPath"),
    ({"pagination": {"type": "page"}}, "obrigatório"),
    ({"pagination": {"type": "cursor", "param": "c"}}, "next_path"),
    ({"pagination": {"type": "page", "param": "since"}, "cursor": CURSOR}, "mais de um lugar"),
    ({"ocsf_class_uid": 9999}, "classe não suportada"),
    ({"schedule_seconds": 5}, "greater than or equal"),
])
def test_bad_definitions_are_refused(change, message):
    with pytest.raises(ValueError, match=message):
        _spec(**change)


@pytest.mark.parametrize("name", ["Authorization", "X-Api-Key", "Cookie", "Host", "X-Auth-Token"])
def test_fixed_header_cannot_carry_a_credential(name):
    spec = ConnectorSpec.model_validate(
        {"auth": {"type": "none"}, "headers": {name: "x"}, "streams": [{"name": "a", "path": "/a"}]})
    with pytest.raises(ValueError, match="autenticação"):
        check_spec(spec)


@pytest.mark.parametrize("ts,expected", [
    (1_766_500_000, 1_766_500_000_000), ("2025-12-23T14:26:40Z", 1_766_500_000_000)])
def test_skeleton_mapping_emits_valid_ocsf_with_event_time(ts, expected):
    from backend.app.collectors.normalize.ocsf import validator

    stream = _spec(cursor=CURSOR, ocsf_class_uid=6003).streams[0]
    compiled = engine.compile_rules(rest.skeleton_rules("Acme", stream))
    out = engine.apply_compiled(compiled, {"id": "e1", "ts": ts, "message": "ok"}).output["normalized"]
    assert out["time"] == expected
    assert out["metadata"]["uid"] == "e1"
    assert out["metadata"]["product"]["vendor_name"] == "Acme"
    assert validator.validate_normalized(out).valid


def test_record_without_id_is_deduplicated_by_content():
    stream = _spec(id_path=None).streams[0]
    assert rest.record_id(stream, {"a": 1, "b": 2}) == rest.record_id(stream, {"b": 2, "a": 1})
    assert rest.record_id(stream, {"a": 1}) != rest.record_id(stream, {"a": 2})

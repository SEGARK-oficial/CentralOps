"""O teste a seco diz o que CADA regra faria, com a tabela publicada de verdade.

Antes, uma regra sem tabela carregada sumia da resposta, e a tela mostrava só
"+0 bytes" para uma política inteira que não fazia nada.
"""

from __future__ import annotations

import json
from typing import Any

import fakeredis
import pytest

from backend.app.collectors.normalize import sample_reservoir
from backend.app.db import models
from backend.app.services import enrichment_sample
from backend.tests._enrichment_support import enrichment_api, source_rule, table_rule

EVENT = {"normalized": {"actor": {"user": {"name": "Alice"}}, "src_endpoint": {"ip": "192.0.2.10"}}}


@pytest.fixture()
def api(monkeypatch):
    with enrichment_api(monkeypatch) as value:
        yield value


def _run(api: Any, rules: list, *, expect: int = 200, **over: Any) -> dict:
    headers = over.pop("headers", {})
    r = api.post("/dry-run", json={"rules": rules, "sample": EVENT, **over}, headers=headers)
    assert r.status_code == expect, r.text
    return r.json()


def _one(api: Any, rule: dict, **over: Any) -> dict:
    rows = _run(api, [rule], **over)["rules"]
    assert len(rows) == 1
    return rows[0]


def test_usa_a_tabela_publicada_da_organizacao(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org)

    body = _run(api, [table_rule()], policy_id=policy_id)

    row = body["rules"][0]
    assert row["status"] == "hit"
    assert row["key"] == "alice"
    assert row["written"] == [{"target": "_centralops.enrichment.dono", "value": "ti"}]
    assert body["enriched"]["_centralops"]["enrichment"]["dono"] == "ti"
    assert body["hits"] == {"dono": 1}, "os contadores antigos continuam valendo"
    assert body["organization_id"] == org


def test_nada_e_publicado_pelo_teste(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org)
    _run(api, [table_rule()], policy_id=policy_id)
    assert api.get(f"/policies/{policy_id}/versions").json() == []


def test_sem_organizacao_continua_como_antes(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})

    body = _run(api, [table_rule()])
    assert body["rules"][0]["status"] == "not_tested"
    assert body["rules"][0]["reason"] == "no_table_content"
    assert body["skipped"] == {"dono": 1}

    body = _run(api, [table_rule()], tables={"dono": {"alice": {"dono": "manual"}}})
    assert body["rules"][0]["status"] == "hit"


def test_tabela_manual_vence_a_publicada(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    row = _one(
        api, table_rule(), organization_id=org, tables={"dono": {"alice": {"dono": "manual"}}}
    )
    assert row["written"][0]["value"] == "manual"


def test_motivo_de_cada_regra(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.table(org, "outros", {"bruno": {"dono": "rh"}})
    api.table(org, "vazia")
    rules = [
        table_rule("acha"),
        table_rule("nao-acha", table="outros"),
        table_rule("sem-campo", key={"source": "normalized.device.hostname", "kind": "domain"}),
        table_rule("condicao", when={"equals": {"source": "normalized.actor.user.name", "value": "bruno"}}),
        table_rule(
            "maiuscula", key={"source": "normalized.actor.user.name", "kind": "user"}
        ),
        table_rule("sem-tabela", table=None),
        table_rule("tabela-nova", table="vazia"),
        table_rule("tabela-apagada", table="sumiu"),
        source_rule("externa"),
        source_rule(
            "geo",
            source=None,
            enricher="geoip",
            outputs=[{"from": "country_iso", "target": "_centralops.enrichment.pais"}],
        ),
        table_rule(
            "coluna-errada",
            outputs=[{"from": "criticidad", "target": "_centralops.enrichment.crit"}],
        ),
    ]
    rows = {r["rule_id"]: r for r in _run(api, rules, organization_id=org)["rules"]}

    assert {k: (v["status"], v["reason"]) for k, v in rows.items()} == {
        "acha": ("hit", None),
        "nao-acha": ("miss", "no_match"),
        "sem-campo": ("not_applicable", "key_missing"),
        "condicao": ("not_applicable", "condition_false"),
        "maiuscula": ("miss", "case_mismatch"),
        "sem-tabela": ("not_tested", "table_not_chosen"),
        "tabela-nova": ("not_tested", "table_unpublished"),
        "tabela-apagada": ("not_tested", "table_missing"),
        "externa": ("not_tested", "external"),
        "geo": ("not_tested", "source_required"),
        "coluna-errada": ("hit", "field_missing"),
    }
    assert rows["coluna-errada"]["missing_fields"] == ["criticidad"]
    assert [r["rule_index"] for r in rows.values()] == list(range(len(rules)))
    assert all(r["message"] for r in rows.values())


def test_regra_que_depende_da_anterior_ve_o_que_ela_gravou(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    rules = [
        table_rule("primeira"),
        table_rule(
            "segunda",
            when={"equals": {"source": "_centralops.enrichment.dono", "value": "ti"}},
            outputs=[{"from": "dono", "target": "_centralops.enrichment.copia"}],
        ),
    ]
    rows = _run(api, rules, organization_id=org)["rules"]
    assert [r["status"] for r in rows] == ["hit", "hit"]


def test_mensagem_no_idioma_da_requisicao(api) -> None:
    org = api.org("ClienteA")
    texts = {
        loc: _one(api, source_rule(), organization_id=org, headers={"Accept-Language": loc})["message"]
        for loc in ("pt", "en", "es")
    }
    assert len(set(texts.values())) == 3
    assert "external" in texts["en"]


def test_nao_alcanca_tabela_de_outra_organizacao(api) -> None:
    """A checagem de acesso é a mesma dos outros endpoints: id de fora é 404."""
    org_a, org_b = api.org("ClienteA"), api.org("ClienteB")
    api.table(org_a, "ativos", {"alice": {"dono": "segredo-de-a"}})
    policy_a = api.policy(org_a)
    admin_b = api.admin_of(org_b, "admin-b")

    assert admin_b.post(
        "/dry-run", json={"rules": [table_rule()], "sample": EVENT, "policy_id": policy_a}
    ).status_code == 404
    r = admin_b.post(
        "/dry-run", json={"rules": [table_rule()], "sample": EVENT, "organization_id": org_a}
    )
    assert r.status_code in (403, 404)
    r = admin_b.post(
        "/dry-run", json={"rules": [table_rule()], "sample": EVENT, "organization_id": org_b}
    )
    assert r.json()["rules"][0]["reason"] == "table_missing"
    assert "segredo-de-a" not in r.text


# ── evento real ──


@pytest.fixture()
def reservoir(monkeypatch):
    server = fakeredis.FakeServer()

    def client() -> Any:
        return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)

    monkeypatch.setattr(enrichment_sample, "_redis", client)
    return fakeredis.FakeRedis(server=server, decode_responses=True)


def _integration(api: Any, org: int, *, rules: Any = None) -> None:
    with api.Session() as db:
        db.add(
            models.Integration(
                organization_id=org, name="Fonte", platform="exemplo", is_active=True
            )
        )
        definition = models.MappingDefinition(
            vendor="exemplo", event_type="login", ocsf_class_uid=3002
        )
        db.add(definition)
        db.flush()
        if rules is not None:
            version = models.MappingVersion(
                definition_id=definition.id,
                version_number=3,
                rules=json.dumps(rules),
                dsl_version=2,
                commit_message="v3",
            )
            db.add(version)
            db.flush()
            definition.current_version_id = version.id
        db.commit()


_MAPPING = {"rules": [{"source": "user", "target": "actor.user.name"}]}


def _push(server: Any, org: int, raw: dict) -> None:
    server.lpush(sample_reservoir._key(org, "exemplo", "login"), json.dumps(raw))


def _sample(api: Any, org: int) -> dict:
    r = api.get(
        "/sample-event",
        params={"organization_id": org, "vendor": "exemplo", "event_type": "login"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_evento_real_volta_normalizado_pelo_mapeamento_vigente(api, reservoir) -> None:
    org = api.org("ClienteA")
    _integration(api, org, rules=_MAPPING)
    _push(reservoir, org, {"user": "alice"})

    body = _sample(api, org)
    assert body["reason"] is None, body
    assert body["event"]["normalized"]["actor"]["user"]["name"] == "alice"
    assert body["mapping_version_number"] == 3

    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    r = api.post(
        "/dry-run",
        json={"rules": [table_rule()], "sample": body["event"], "organization_id": org},
    )
    assert r.json()["rules"][0]["status"] == "hit", "o evento serve direto no teste"


def test_lista_os_tipos_de_evento_com_contagem(api, reservoir) -> None:
    org = api.org("ClienteA")
    _integration(api, org, rules=_MAPPING)
    _push(reservoir, org, {"user": "alice"})
    _push(reservoir, org, {"user": "bruno"})
    body = api.get("/sample-sources", params={"organization_id": org}).json()
    assert body["available"] is True
    assert body["sources"] == [{"vendor": "exemplo", "event_type": "login", "sample_count": 2}]


def test_sem_amostra_e_sem_mapeamento_dizem_por_que(api, reservoir) -> None:
    org = api.org("ClienteA")
    _integration(api, org)
    assert _sample(api, org)["reason"] == "no_samples"
    _push(reservoir, org, {"user": "alice"})
    body = _sample(api, org)
    assert body["reason"] == "no_mapping"
    assert body["event"] is None
    assert body["message"]


def test_reservatorio_fora_do_ar_nao_vira_sem_amostra(api, monkeypatch) -> None:
    class _Down:
        async def aclose(self) -> None:
            return None

        def __getattr__(self, name: str) -> Any:
            async def _fail(*a: Any, **k: Any) -> Any:
                raise ConnectionError("fora do ar")

            return _fail

    monkeypatch.setattr(enrichment_sample, "_redis", _Down)
    org = api.org("ClienteA")
    _integration(api, org, rules=_MAPPING)
    assert _sample(api, org)["reason"] == "unavailable"
    assert api.get("/sample-sources", params={"organization_id": org}).json()["available"] is False


def test_evento_de_outra_organizacao_nao_aparece(api, reservoir) -> None:
    org_a, org_b = api.org("ClienteA"), api.org("ClienteB")
    _integration(api, org_a, rules=_MAPPING)
    _push(reservoir, org_a, {"user": "pessoa-de-a"})

    body = _sample(api, org_b)
    assert body["event"] is None and body["reason"] == "no_samples"

    admin_b = api.admin_of(org_b, "admin-b")
    r = admin_b.get(
        "/sample-event",
        params={"organization_id": org_a, "vendor": "exemplo", "event_type": "login"},
    )
    assert r.status_code in (403, 404)
    assert "pessoa-de-a" not in r.text


def test_base_presa_nao_prende_a_tela(api, monkeypatch) -> None:
    """A leitura travada está numa thread, que não se cancela: a resposta sai no
    prazo e a thread termina quando puder."""
    import asyncio
    import threading
    import time

    from backend.app.collectors.enrich import registry
    from backend.app.services import enrichment_dry_run as dry_run

    solta = threading.Event()

    async def _presa(self, ctx):
        await asyncio.to_thread(solta.wait, 30)

    monkeypatch.setattr(dry_run, "_LOAD_TIMEOUT_S", 0.2)
    monkeypatch.setattr(type(registry.get("table_exact").factory({})), "load", _presa)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    started = time.monotonic()
    try:
        row = _one(api, table_rule(), organization_id=org)
        took = time.monotonic() - started
    finally:
        solta.set()
    assert (row["status"], row["reason"]) == ("not_tested", "load_failed")
    assert took < 10


def test_carga_leva_o_contexto_da_requisicao(api, monkeypatch) -> None:
    """A carga roda em outra thread: sem levar o contexto, o log dela perde o id
    de correlação e o erro sai no idioma errado."""
    from backend.app.collectors.enrich import registry
    from backend.app.core import request_locale

    visto = []
    cls = type(registry.get("table_exact").factory({}))
    real = cls.load

    async def _load(self, ctx):
        visto.append(request_locale.get_locale())
        return await real(self, ctx)

    monkeypatch.setattr(cls, "load", _load)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    monkeypatch.setattr(request_locale, "parse_accept_language", lambda _header: "es")
    assert _one(api, table_rule(), organization_id=org)["status"] == "hit"
    assert visto == ["es"]

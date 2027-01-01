"""O que a API de enriquecimento recusa, com que código, campo e idioma."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from backend.app.db import models
from backend.app.routers import enrichment as router
from backend.tests._enrichment_support import enrichment_api, source_rule, table_rule


@pytest.fixture()
def api(monkeypatch):
    with enrichment_api(monkeypatch) as value:
        yield value


def _error(response: Any, status: int = 422) -> dict:
    assert response.status_code == status, response.text
    return response.json()["error"]


# ── publicar política ──


def test_regra_de_tabela_sem_tabela_nao_publica(api) -> None:
    org = api.org("ClienteA")
    error = _error(api.publish(api.policy(org), [table_rule(table=None)]))
    assert error["code"] == "enrichment.rule_table_required"
    assert error["details"]["field"] == "table"
    assert error["details"]["rule"] == "dono"
    assert error["details"]["rule_index"] == 0


def test_regra_de_fonte_sem_fonte_nao_publica(api) -> None:
    org = api.org("ClienteA")
    error = _error(api.publish(api.policy(org), [source_rule(source=None)]))
    assert error["code"] == "enrichment.policy_invalid"
    assert error["details"]["field"] == "source"
    assert error["details"]["reason"] == "source_required"


def test_base_local_sem_fonte_nao_publica(api) -> None:
    """Sem credencial o compilador aceita, mas o nome do arquivo mora na fonte:
    a regra publicava com 201 e falhava em todo ciclo."""
    org = api.org("ClienteA")
    rule = {
        **table_rule("pais", table=None),
        "enricher": "geoip",
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "country_iso", "target": "_centralops.enrichment.pais"}],
    }
    error = _error(api.publish(api.policy(org), [rule]))
    assert error["code"] == "enrichment.rule_source_required"
    assert error["details"]["field"] == "source"


def test_regra_com_fonte_de_outro_provedor_nao_publica(api) -> None:
    org = api.org("ClienteA")
    api.source(org, "rep", enricher="abuseipdb")
    error = _error(api.publish(api.policy(org), [source_rule(source="rep")]))
    assert error["code"] == "enrichment.source_wrong_provider"
    assert error["details"]["field"] == "source"


def test_todos_os_problemas_vem_de_uma_vez(api) -> None:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    error = _error(
        api.publish(
            api.policy(org),
            [table_rule("boa"), table_rule("a", table=None), table_rule("b", table="sumiu")],
        )
    )
    problems = error["details"]["problems"]
    assert [(p["rule"], p["rule_index"], p["field"]) for p in problems] == [
        ("a", 1, "table"),
        ("b", 2, "table"),
    ]


def test_recusa_sai_no_idioma_da_requisicao(api) -> None:
    org = api.org("ClienteA")
    policy_id = api.policy(org)
    body = {"rules": [table_rule(table=None)], "commit_message": "x"}
    texts = {
        loc: _error(
            api.post(f"/policies/{policy_id}/versions", json=body, headers={"Accept-Language": loc})
        )["message"]
        for loc in ("pt", "en", "es")
    }
    assert len(set(texts.values())) == 3
    assert "table" in texts["en"]


def test_nome_com_chaves_nao_quebra_a_mensagem(api) -> None:
    org = api.org("ClienteA")
    error = _error(api.publish(api.policy(org), [table_rule("a{b}", table=None)]))
    assert "a{b}" in error["message"]


# ── tabelas ──


def test_tabela_acima_do_limite_da_instalacao_e_recusada_na_publicacao(api, monkeypatch) -> None:
    """O teto é o que o MOTOR lê, que o administrador muda sem reiniciar."""
    org = api.org("ClienteA")
    table = api.table(org, "ativos")
    import dataclasses

    original = router._load_enrich_config
    monkeypatch.setattr(
        router,
        "_load_enrich_config",
        lambda db: dataclasses.replace(original(db), max_table_bytes=2_000),
    )
    rows = {f"host-{i}": {"dono": "ti"} for i in range(200)}
    error = _error(
        api.post(f"/tables/{table['id']}/versions", json={"rows": rows, "commit_message": "x"})
    )
    assert error["code"] == "enrichment.table_too_big"
    assert error["details"]["field"] == "rows"
    assert error["details"]["max_bytes"] == 2_000
    assert api.get("/tables").json()[0]["max_bytes"] == 2_000


def test_medida_da_tabela_e_a_do_motor_quando_existe(api, monkeypatch) -> None:
    seen: list[tuple] = []

    def measure(rows: dict, match_mode: str, key_kind: str) -> int:
        seen.append((len(rows), match_mode, key_kind))
        return 123

    monkeypatch.setattr(router.enrich_runtime, "measure_table_bytes", measure, raising=False)
    org = api.org("ClienteA")
    table = api.table(org, "ativos", {"alice": {"dono": "ti"}})
    assert seen == [(1, "exact", "user")]
    assert table["approx_bytes"] == 123


def test_medida_do_motor_vale_tambem_no_modulo_de_tamanho(api, monkeypatch) -> None:
    """O motor guarda a conta em ``collectors.enrich.sizing``."""
    package = router.enrich_runtime.__package__
    sizing = types.ModuleType(f"{package}.sizing")
    sizing.measure_table_bytes = lambda rows, match_mode, key_kind: 321
    monkeypatch.setitem(sys.modules, f"{package}.sizing", sizing)
    monkeypatch.delattr(router.enrich_runtime, "measure_table_bytes", raising=False)
    table = api.table(api.org("ClienteA"), "ativos", {"alice": {"dono": "ti"}})
    assert table["approx_bytes"] == 321


@pytest.mark.parametrize(
    ("config", "field", "expected"),
    [
        (
            {},
            "url",
            {
                "pt": "Preencha este campo.",
                "en": "Fill in this field.",
                "es": "Completa este campo.",
            },
        ),
        (
            {"url": "https://ti.example.com", "page_size": 0},
            "page_size",
            {
                "pt": "O valor precisa ser no mínimo 1.",
                "en": "The value must be at least 1.",
                "es": "El valor debe ser como mínimo 1.",
            },
        ),
    ],
)
def test_campo_da_fonte_recusado_diz_o_motivo_no_idioma(api, config, field, expected) -> None:
    org = api.org("ClienteA")
    for locale, message in expected.items():
        error = _error(
            api.post(
                "/sources",
                json={
                    "name": "cti",
                    "organization_id": org,
                    "enricher": "opencti",
                    "config": config,
                    "secret": "s",
                },
                headers={"Accept-Language": locale},
            )
        )
        assert error["code"] == "enrichment.invalid_source_config"
        assert error["details"]["field"] == f"config.{field}"
        assert error["details"]["problems"] == [{"field": field, "message": message}]


def test_uso_da_tabela_conta_politica_desligada_e_nao_mistura_organizacoes(api) -> None:
    org_a, org_b = api.org("ClienteA"), api.org("ClienteB")
    for org in (org_a, org_b):
        api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org_a, [table_rule("r1"), table_rule("r2")], enable=False)

    by_org = {t["organization_id"]: t for t in api.get("/tables").json()}
    assert by_org[org_b]["used_by"] == []
    (use,) = by_org[org_a]["used_by"]
    assert use["policy_id"] == policy_id
    assert use["rules"] == ["r1", "r2"]
    assert use["enabled"] is False


def test_campos_reais_da_tabela(api) -> None:
    org_a, org_b = api.org("ClienteA"), api.org("ClienteB")
    table = api.table(org_a, "ativos", {"a": {"dono": "ti"}, "b": {"dono": "rh", "criticidade": 3}})
    body = api.get(f"/tables/{table['id']}/fields").json()
    assert body["fields"] == ["dono", "criticidade"]
    assert body["entry_count"] == 2
    assert api.admin_of(org_b, "admin-b").get(f"/tables/{table['id']}/fields").status_code == 404


def test_versao_traz_autor_e_data_com_fuso(api) -> None:
    org = api.org("ClienteA")
    table = api.table(org, "ativos", {"alice": {"dono": "ti"}})
    (version,) = api.get(f"/tables/{table['id']}/versions").json()
    assert version["author"] == "admin"
    assert version["created_at"].endswith("Z")


# ── teste da fonte ──


def test_resultado_do_teste_acompanha_o_idioma_de_quem_le(api) -> None:
    source = api.source(api.org("ClienteA"), "vt")
    with api.Session() as db:
        row = db.get(models.EnrichmentSource, source["id"])
        row.last_test_ok, row.last_test_message = False, "Credencial recusada: HTTP 401"
        db.commit()
    (row,) = api.get("/sources", headers={"Accept-Language": "en"}).json()
    assert row["last_test_message"] == "Credential rejected by the provider. HTTP 401"
    assert row["last_test_code"] == "rejected"

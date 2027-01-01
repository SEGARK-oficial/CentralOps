"""A visão geral do enriquecimento só fica verde quando há prova de que funciona.

O defeito que estes testes impedem: credencial revogada passava em todos os
passos de configuração e a tela dizia "Tudo pronto" enquanto 100% das consultas
falhavam; e Redis fora do ar virava "nenhuma falha".
"""

from __future__ import annotations

from typing import Any

import pytest

from backend.app.collectors import observability_store as obs
from backend.app.collectors.enrich import activity
from backend.app.db import models

from backend.tests._enrichment_support import (
    enrichment_api,
    signals,
    signals_down,
    source_rule,
    table_rule,
)


@pytest.fixture()
def api(monkeypatch):
    with enrichment_api(monkeypatch) as value:
        yield value


def _readiness(api: Any, org: int, **headers: str) -> dict:
    r = api.get("/readiness", params={"organization_id": org}, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    return {**body, "by": {s["key"]: s for s in body["steps"]}}


def _count(org: int, rule: str, outcome: str, value: float) -> None:
    assert obs.record_counter("enrich", f"{org}:{rule}", outcome, value)


def _tested_source(api: Any, org: int, *, ok: bool = True, message: str = "test:accepted|") -> str:
    source_id = api.source(org, "vt")["id"]
    with api.Session() as db:
        row = db.get(models.EnrichmentSource, source_id)
        row.last_test_ok = ok
        row.last_test_message = message
        db.commit()
    return source_id


def _cache_l2(api: Any) -> None:
    """O passo do cache compartilhado não é o assunto: fica satisfeito."""
    r = api.client.put(
        "/api/collectors/enrichment/config", json={"redis_host": "cache.example.com", "redis_port": 6379}
    )
    assert r.status_code == 200, r.text


# ── consultas ──


def test_regra_respondendo_fica_pronta(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    _count(org, "dono", "hit", 7)
    _count(org, "dono", "miss", 3)

    body = _readiness(api, org)

    assert body["state"] == "ready"
    assert body["by"]["lookups"]["status"] == "ok"
    assert "10" in body["by"]["lookups"]["detail"]


def test_sem_consulta_ainda_nao_e_verde(api, monkeypatch) -> None:
    """Configurado e calado é "não sei ainda", não "funcionando"."""
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])

    body = _readiness(api, org)

    assert body["ready"] is True, "compatível: nada bloqueia"
    assert body["state"] == "attention"
    assert body["by"]["lookups"]["status"] == "no_data"


def test_base_que_carrega_mas_ninguem_consultou_continua_sem_dado(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    activity.record(org, "table_load", ok=True, rule_id="dono", entries=1)

    assert _readiness(api, org)["by"]["lookups"]["status"] == "no_data"


def test_fonte_falhando_em_tudo_e_atencao_com_o_motivo(api, monkeypatch) -> None:
    signals(monkeypatch)
    _cache_l2(api)
    org = api.org("ClienteA")
    _tested_source(api, org)
    api.policy(org, [source_rule()])
    for _ in range(3):
        activity.record(
            org, "remote_batch", ok=False, rule_id="rep", source="vt",
            reason="http_401", detail="HTTP 401: invalid api key",
        )

    body = _readiness(api, org)

    assert body["ready"] is True
    assert body["state"] == "attention"
    step = body["by"]["lookups"]
    assert step["status"] == "warning"
    assert "vt" in step["detail"] and "invalid api key" in step["detail"]


def test_consulta_respondida_dispensa_o_teste_manual(api, monkeypatch) -> None:
    signals(monkeypatch)
    _cache_l2(api)
    org = api.org("ClienteA")
    api.source(org, "vt")
    api.policy(org, [source_rule()])
    assert _readiness(api, org)["by"]["sources"]["status"] == "warning"

    activity.record(org, "remote_batch", ok=True, rule_id="rep", source="vt", keys=2)
    assert _readiness(api, org)["state"] == "ready"


def test_uma_consulta_que_passou_apaga_o_alarme(api, monkeypatch) -> None:
    signals(monkeypatch)
    _cache_l2(api)
    org = api.org("ClienteA")
    _tested_source(api, org)
    api.policy(org, [source_rule()])
    activity.record(org, "remote_batch", ok=False, rule_id="rep", source="vt", reason="timeout")
    activity.record(org, "remote_batch", ok=True, rule_id="rep", source="vt", keys=2)

    assert _readiness(api, org)["state"] == "ready"


def test_teste_aprovado_depois_da_falha_encerra_o_alarme_antigo(api, monkeypatch) -> None:
    """Sem isto, quem troca a credencial e testa continua vendo o erro velho."""
    from datetime import datetime, timedelta

    signals(monkeypatch)
    _cache_l2(api)
    org = api.org("ClienteA")
    source_id = _tested_source(api, org)
    api.policy(org, [source_rule()])
    activity.record(org, "remote_batch", ok=False, rule_id="rep", source="vt", reason="http_401")
    _count(org, "rep", "degraded", 4)
    assert _readiness(api, org)["by"]["lookups"]["status"] == "warning"

    with api.Session() as db:
        db.get(models.EnrichmentSource, source_id).last_test_at = datetime.utcnow() + timedelta(
            seconds=5
        )
        db.commit()

    assert _readiness(api, org)["by"]["lookups"]["status"] == "no_data"


def test_regra_que_so_pula_e_atencao_mesmo_sem_tentativa_registrada(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    _count(org, "dono", "degraded", 12)

    step = _readiness(api, org)["by"]["lookups"]
    assert step["status"] == "warning"
    assert "dono" in step["detail"]


def test_chave_que_nao_se_aplica_a_fonte_nao_e_falha(api, monkeypatch) -> None:
    """IP interno numa lista pública não é consultado, e isso é o certo."""
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    _count(org, "dono", "skipped", 12)

    assert _readiness(api, org)["by"]["lookups"]["status"] == "no_data"
    row = _rule_metrics(api, org)["dono"]
    assert row["state"] == "not_applicable"
    assert (row["skipped"], row["degraded"]) == (12, 0)


def test_sem_resposta_e_contada_separada_de_nao_achou_e_de_erro(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    _count(org, "dono", "degraded", 5)

    row = _rule_metrics(api, org)["dono"]
    assert row["state"] == "no_answer"
    assert (row["miss"], row["degraded"], row["error"]) == (0, 5, 0)


def test_tabela_ainda_carregando_nao_e_falha(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])
    activity.record(org, "table_load", ok=False, rule_id="dono", reason="loading")

    assert _readiness(api, org)["by"]["lookups"]["status"] == "no_data"


_REASONS = (
    "busy", "timeout", "deadline", "budget_exhausted", "breaker_open", "no_l2_cache",
    "loading", "table_too_big", "config", "auth", "rate_limit", "http", "parse",
)


@pytest.mark.parametrize("locale", ["pt", "en", "es"])
def test_cada_motivo_tem_texto_proprio_no_idioma_do_pedido(api, monkeypatch, locale) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    for reason in (*_REASONS, "motivo_de_uma_versao_futura", None):
        activity.record(
            org, "remote_batch", ok=False, rule_id="rep", reason=reason, detail="HTTP 503"
        )
    activity.record(org, "remote_batch", ok=True, rule_id="rep")

    entries = api.get(
        "/activity", params={"organization_id": org}, headers={"Accept-Language": locale}
    ).json()["entries"]
    texts = {e["reason"]: e["message"] for e in entries if not e["ok"]}
    assert all(texts.values())
    assert all(e["detail"] == "HTTP 503" for e in entries if not e["ok"])
    assert texts.pop("motivo_de_uma_versao_futura") == texts[None], "desconhecido cai no genérico"
    assert len(set(texts.values())) == len(_REASONS) + 1
    assert all("_" not in text for text in texts.values()), "código interno não vai para a tela"
    assert [e["message"] for e in entries if e["ok"]] == [None]


def test_sinal_ilegivel_nao_vira_zero(api, monkeypatch) -> None:
    signals_down(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])

    body = _readiness(api, org)
    assert body["state"] == "attention"
    assert body["by"]["lookups"]["status"] == "unknown"

    metrics = api.get("/metrics", params={"organization_id": org}).json()
    assert metrics["available"] is False
    assert [r["rule_id"] for r in metrics["rules"]] == ["dono"], "a regra continua listada"
    assert api.get("/activity", params={"organization_id": org}).json()["available"] is False


def test_zero_de_verdade_continua_sendo_zero(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    api.policy(org, [table_rule()])

    assert api.get("/metrics", params={"organization_id": org}).json()["available"] is True
    assert api.get("/activity", params={"organization_id": org}).json()["available"] is True


# ── configuração que não serve ──


def _publish_raw(api: Any, org: int, rules: list) -> None:
    """Versão gravada antes de a publicação recusar este tipo de regra."""
    import json

    policy_id = api.policy(org)
    with api.Session() as db:
        version = models.EnrichmentPolicyVersion(
            policy_id=policy_id, version_number=1, rules=json.dumps(rules), commit_message="antiga"
        )
        db.add(version)
        db.flush()
        row = db.get(models.EnrichmentPolicy, policy_id)
        row.current_version_id = version.id
        row.enabled = True
        db.commit()


def test_regra_de_tabela_sem_tabela_ja_publicada_bloqueia(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    _publish_raw(api, org, [table_rule(table=None)])

    body = _readiness(api, org)
    assert body["state"] == "blocked"
    assert body["ready"] is False
    assert body["by"]["tables"]["status"] == "blocked"
    assert "dono" in body["by"]["tables"]["detail"]


def test_regra_sem_a_fonte_de_que_depende_ja_publicada_bloqueia(api, monkeypatch) -> None:
    """A base local não pede credencial, e por isso não contava como "fonte"."""
    signals(monkeypatch)
    org = api.org("ClienteA")
    regra = source_rule("geo", source=None, enricher="geoip")
    regra["outputs"] = [{"from": "country_iso", "target": "_centralops.enrichment.pais"}]
    _publish_raw(api, org, [regra])

    body = _readiness(api, org)
    assert body["state"] == "blocked"
    assert body["by"]["sources"]["status"] == "blocked"
    assert "geo" in body["by"]["sources"]["detail"]
    assert body["by"]["sources"]["action"]["route"].startswith("/enrichment/policies/")


def test_fonte_com_ultimo_teste_falho_e_atencao(api, monkeypatch) -> None:
    signals(monkeypatch)
    _cache_l2(api)
    org = api.org("ClienteA")
    _tested_source(api, org, ok=False, message="test:rejected|HTTP 401: invalid api key")
    api.policy(org, [source_rule()])
    activity.record(org, "remote_batch", ok=True, rule_id="rep", source="vt", keys=2)

    body = _readiness(api, org, **{"Accept-Language": "en"})
    assert body["state"] == "attention"
    detail = body["by"]["sources"]["detail"]
    assert "Credential rejected" in detail and "invalid api key" in detail


def test_fonte_herdada_da_matriz_nao_aparece_como_inexistente(api, monkeypatch) -> None:
    from backend.app.core import edition

    signals(monkeypatch)
    _cache_l2(api)
    monkeypatch.setattr(edition, "feature_enabled", lambda name: True)
    parent = api.org("Matriz")
    child = api.org("Filial", parent=parent)
    api.source(parent, "vt", shared_organization_ids=[child])
    api.policy(child, [source_rule()])

    step = _readiness(api, child)["by"]["sources"]
    assert step["status"] != "blocked", step["detail"]


def test_atalho_do_passo_abre_a_politica_em_vigor(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org, [table_rule()])

    body = _readiness(api, org)
    assert body["active_policy_id"] == policy_id
    assert body["by"]["policy"]["action"] is None or policy_id in body["by"]["policy"]["action"]["route"]


# ── métricas por regra ──


def _rule_metrics(api: Any, org: int, **headers: str) -> dict:
    body = api.get("/metrics", params={"organization_id": org}, headers=headers).json()
    return {r["rule_id"]: r for r in body["rules"]} | {"_policy": body["policy_id"]}


def test_metricas_dizem_qual_politica_abrir(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org, [table_rule()])

    rows = _rule_metrics(api, org)
    assert rows["_policy"] == policy_id
    assert rows["dono"]["table"] == "ativos"
    assert rows["dono"]["state"] == "idle"


@pytest.mark.parametrize(
    ("table", "rule", "code"),
    [
        ({"match_mode": "cidr", "key_kind": "ip"}, {}, "match_mode_mismatch"),
        ({"key_kind": "domain"}, {}, "key_kind_mismatch"),
        ({}, {"normalize": ["upper"]}, "upper_normalizer"),
        ({}, {"normalize": []}, "case_sensitive"),
        ({}, {}, None),
    ],
)
def test_zero_acerto_ganha_causa_so_quando_ha_prova(api, monkeypatch, table, rule, code) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    rows = {"10.0.0.0/24": {"dono": "ti"}} if table.get("match_mode") == "cidr" else {"alice": {"dono": "ti"}}
    api.table(org, "ativos", rows, **table)
    key = {
        "source": "normalized.actor.user.name", "kind": "user", "normalize": ["lower"], **rule,
    }
    api.policy(org, [table_rule(key=key)])
    _count(org, "dono", "miss", 20)

    row = _rule_metrics(api, org)["dono"]
    assert row["state"] == "no_hit"
    assert row["diagnosis_code"] == code
    assert bool(row["diagnosis"]) is bool(code)


def test_regra_com_acerto_nao_ganha_diagnostico(api, monkeypatch) -> None:
    signals(monkeypatch)
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}}, key_kind="domain")
    api.policy(org, [table_rule()])
    _count(org, "dono", "miss", 20)
    _count(org, "dono", "hit", 1)

    row = _rule_metrics(api, org)["dono"]
    assert row["state"] == "hit"
    assert row["diagnosis"] is None

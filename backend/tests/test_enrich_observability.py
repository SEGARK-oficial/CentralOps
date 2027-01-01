"""Métricas, alertas e painéis do enriquecimento: o que o operador vê quando falha."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.collectors import metrics, otel_metrics
from backend.app.collectors import observability_store as obs
from backend.app.collectors.enrich import enrichers  # noqa: F401
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich.applier import ApplyStats
from backend.app.collectors.enrich.dsl import compile_policy

OBSERVABILIDADE = Path(__file__).resolve().parents[2] / "compose" / "observability"


def test_desfecho_e_rotulado_pelo_enricher_e_nao_pela_regra(monkeypatch):
    """O id da regra é texto livre de cada organização: como rótulo, não soma entre elas
    e cresce sem limite."""
    vistos = []

    class _Serie:
        def labels(self, **rotulos):
            return SimpleNamespace(inc=lambda n=1: vistos.append((rotulos, n)))

    monkeypatch.setattr(metrics, "ENRICH_LOOKUPS", _Serie())
    monkeypatch.setattr(obs, "record_counter", lambda *a: None)
    politica = compile_policy([{
        "id": "minha-regra", "enricher": "table_exact", "table": "t",
        "key": {"source": "normalized.user.name", "kind": "user"},
        "outputs": [{"from": "v", "target": "_centralops.enrichment.r.v"}],
    }])
    rt_mod.emit_apply_stats(ApplyStats(degraded={"minha-regra": 3}), 7, policy=politica)
    assert vistos == [({"enricher": "table_exact", "outcome": "degraded"}, 3)]


def _expressoes(no):
    if isinstance(no, dict):
        for chave, valor in no.items():
            if chave == "expr" and isinstance(valor, str):
                yield valor
            else:
                yield from _expressoes(valor)
    elif isinstance(no, list):
        for item in no:
            yield from _expressoes(item)


@pytest.mark.source_only  # lê compose/observability
def test_paineis_sao_json_valido_e_citam_metricas_que_existem():
    """O Grafana ignora em silêncio o arquivo que não abre, e o painel some."""
    arquivos = sorted((OBSERVABILIDADE / "grafana" / "dashboards").glob("*.json"))
    assert len(arquivos) >= 4
    citadas = set()
    for arquivo in arquivos:
        painel = json.loads(arquivo.read_text(encoding="utf-8"))
        ids = [p["id"] for p in painel["panels"]]
        assert len(ids) == len(set(ids)), arquivo.name
        for expr in _expressoes(painel):
            nomes = {
                re.sub(r"_(bucket|sum|count)$", "", n)
                for n in re.findall(r"\bcollector_[a-z0-9_]+", expr)
            }
            assert nomes <= set(otel_metrics._SPEC), f"{arquivo.name}: {nomes}"
            citadas |= nomes
    assert {"collector_enrich_lookups_total", "collector_enrich_table_age_seconds"} <= citadas


@pytest.mark.source_only  # lê compose/observability
def test_alertas_do_enriquecimento_tem_caso_de_teste_e_texto_igual():
    """O promtool avalia as expressões; aqui se garante que nenhum alerta fica sem caso e
    que o texto esperado é o da regra."""
    yaml = pytest.importorskip("yaml")

    def _le(caminho):
        return yaml.safe_load((OBSERVABILIDADE / caminho).read_text(encoding="utf-8"))

    grupos = _le("alerts/centralops-dataplane.rules.yml")["groups"]
    regras = {
        r["alert"]: r for g in grupos if g["name"] == "centralops-enrichment" for r in g["rules"]
    }
    assert len(regras) == 5
    disparam = set()
    for caso in _le("tests/centralops-dataplane.test.yml")["tests"]:
        for teste in caso["alert_rule_test"]:
            regra = regras.get(teste["alertname"])
            for esperado in teste["exp_alerts"] if regra else ():
                disparam.add(teste["alertname"])
                rotulos = esperado["exp_labels"]
                texto = {
                    k: re.sub(r"{{ \$labels\.(\w+) }}", lambda m: rotulos[m.group(1)], v)
                    for k, v in regra["annotations"].items()
                }
                assert esperado["exp_annotations"] == texto, teste["alertname"]
    assert disparam == set(regras)

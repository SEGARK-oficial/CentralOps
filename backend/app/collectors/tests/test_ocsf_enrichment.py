"""O contexto do enriquecimento chega a quem recebe só o evento OCSF.

O enriquecimento mora em ``_centralops`` e o destino OCSF recebe ``normalized``:
sem a projeção em ``enrichments[]``, nada do que a política descobriu sai do
CentralOps por esses destinos, e ninguém é avisado.
"""

from __future__ import annotations

import base64
import copy
import json
import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import pytest

from backend.app.collectors.enrich import enrichers  # noqa: F401 — registro
from backend.app.collectors.enrich.applier import ApplyStats, apply
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.collectors.enrich.runtime import BulkResolution
from backend.app.collectors.output.ocsf_enrichment import UNAVAILABLE, ocsf_event
from backend.app.collectors.output.payload_shape import render_payload, render_row
from backend.app.collectors.routing import apply_pii_redaction, compile_pii_redaction

IP = "198.51.100.7"


def _envelope() -> dict:
    return {
        "normalized": {
            "class_uid": 4001,
            "metadata": {"version": "1.8.0"},
            "src_endpoint": {"ip": IP, "port": 443},
        },
        "raw": {"origem": {"host": "srv-01"}},
        "_centralops": {"event_id": "evt-1", "organization_id": 7},
    }


def _rule(rule_id: str, enricher: str, outputs: dict, **extra) -> dict:
    return {
        "id": rule_id,
        "enricher": enricher,
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [
            {"from": campo, "target": f"_centralops.enrichment.{alvo}"}
            for campo, alvo in outputs.items()
        ],
        **extra,
    }


def _enrich(envelope: dict, *pairs) -> dict:
    """Aplica de verdade: ``pairs`` = (regra, linha devolvida pelo enricher)."""
    policy = compile_policy([rule for rule, _ in pairs])
    rows = {}
    for compiled, (_, row) in zip(policy.rules, pairs):
        rows[(compiled.rule_id, str(compiled.key_source.search(envelope)))] = row
    apply(envelope, policy.rules, BulkResolution(rows), ApplyStats())
    return envelope


REDE = (
    _rule("ativo", "table_cidr", {"site": "src.site", "criticidade": "src.criticidade"},
          table="redes", tags=["ativo_conhecido"]),
    {"site": "matriz", "criticidade": "alta"},
)


def test_evento_enriquecido_leva_enrichments():
    evento = ocsf_event(_enrich(_envelope(), REDE))
    assert evento["enrichments"] == [{
        "name": "src_endpoint.ip",
        "value": IP,
        "type": "asset_context",
        "provider": "table_cidr",
        "short_desc": "redes",
        "data": {"src": {"site": "matriz", "criticidade": "alta"}},
    }]
    assert evento["metadata"] == {"version": "1.8.0", "labels": ["ativo_conhecido"]}
    assert evento["class_uid"] == 4001


def test_campos_obrigatorios_do_ocsf_sempre_presentes():
    """OCSF 1.8: ``name``, ``value`` e ``data`` são required; os dois primeiros, string."""
    env = _envelope()
    regra = _rule("porta", "table_exact", {"servico": "src.servico"}, table="portas")
    regra["key"] = {"source": "normalized.src_endpoint.port", "kind": "user"}
    for item in ocsf_event(_enrich(env, (regra, {"servico": "https"})))["enrichments"]:
        assert isinstance(item["name"], str) and isinstance(item["value"], str)
        assert item["value"] == "443" and item["data"]


def test_sem_enriquecimento_devolve_o_mesmo_objeto():
    env = _envelope()
    assert ocsf_event(env) is env["normalized"]
    assert render_payload(env, "ocsf") is env["normalized"]


def test_nao_altera_o_envelope_compartilhado():
    """O mesmo envelope é entregue a vários destinos do evento."""
    env = _enrich(_envelope(), REDE)
    antes = copy.deepcopy(env)
    ocsf_event(env)
    ocsf_event(env)
    assert env == antes


def test_modo_envelope_continua_igual():
    env = _enrich(_envelope(), REDE)
    assert render_payload(env, "envelope") is env


def test_preserva_enrichments_e_labels_do_fornecedor():
    env = _envelope()
    do_fornecedor = {"name": "x", "value": "y", "data": {"z": 1}}
    env["normalized"]["enrichments"] = [do_fornecedor]
    env["normalized"]["metadata"]["labels"] = ["do-fornecedor", "ativo_conhecido"]
    evento = ocsf_event(_enrich(env, REDE))
    assert evento["enrichments"][0] is do_fornecedor and len(evento["enrichments"]) == 2
    assert evento["metadata"]["labels"] == ["do-fornecedor", "ativo_conhecido"]


def test_cada_regra_vira_uma_entrada_na_ordem_da_politica():
    geo = (_rule("geo", "geoip", {"country_iso": "src.pais"}, source="city"), {"country_iso": "BR"})
    evento = ocsf_event(_enrich(_envelope(), REDE, geo))
    assert [(e["provider"], e["type"]) for e in evento["enrichments"]] == [
        ("table_cidr", "asset_context"), ("geoip", "location"),
    ]
    assert evento["enrichments"][1]["short_desc"] == "geo"


def test_valor_sobrescrito_e_creditado_a_quem_escreveu_por_ultimo():
    primeira = (_rule("a", "table_cidr", {"site": "src.site"}, table="antiga"), {"site": "velho"})
    segunda = (_rule("b", "table_cidr", {"site": "src.site"}, table="nova", overwrite=True),
               {"site": "novo"})
    entradas = ocsf_event(_enrich(_envelope(), primeira, segunda))["enrichments"]
    assert [(e["short_desc"], e["data"]) for e in entradas] == [("nova", {"src": {"site": "novo"}})]


# ── redação da rota ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("regra, esperado", [
    ({"path": "normalized.src_endpoint.ip", "action": "mask"}, "[REDACTED]"),
    ({"path": "normalized.src_endpoint.ip", "action": "partial", "octets": 2}, "198.51.*.*"),
    ({"path": "normalized.src_endpoint.ip", "action": "drop_field"}, UNAVAILABLE),
    ({"path": "normalized.src_endpoint", "action": "drop_field"}, UNAVAILABLE),
])
def test_valor_redigido_na_rota_nao_reaparece(regra, esperado):
    redigido = apply_pii_redaction(_enrich(_envelope(), REDE), compile_pii_redaction([regra]))
    assert IP not in json.dumps(redigido)
    evento = ocsf_event(redigido)
    assert IP not in json.dumps(evento)
    assert evento["enrichments"][0]["value"] == esperado
    assert evento["enrichments"][0]["data"] == {"src": {"site": "matriz", "criticidade": "alta"}}


def test_campo_enriquecido_redigido_sai_redigido():
    redigido = apply_pii_redaction(
        _enrich(_envelope(), REDE),
        compile_pii_redaction([{"path": "_centralops.enrichment.src.site", "action": "mask"}]),
    )
    assert "matriz" not in json.dumps(ocsf_event(redigido))


@pytest.mark.parametrize("origem", [
    "raw.conta.email",
    "raw.conta.email || normalized.actor.user.email_addr",
    "[raw.conta.email, normalized.actor.user.name][0]",
    "join('', [raw.conta.email])",
])
def test_valor_que_so_existe_no_raw_nao_sai_para_destino_ocsf(origem):
    """O destino OCSF nunca recebeu ``raw``: quem mascarou o e-mail no evento não tinha
    por que mascarar também ali."""
    email = "maria@example.com"
    env = _envelope()
    env["raw"]["conta"] = {"email": email}
    env["normalized"]["actor"] = {"user": {"name": "maria", "email_addr": email}}
    regra = _rule("pessoa", "table_exact", {"area": "pessoa.area"}, table="pessoas")
    regra["key"] = {"source": origem, "kind": "user"}
    redigido = apply_pii_redaction(
        _enrich(env, (regra, {"area": "financeiro"})),
        compile_pii_redaction([
            {"path": "normalized.actor.user.email_addr", "action": "mask"},
        ]),
    )
    evento = ocsf_event(redigido)
    assert email not in json.dumps(evento)
    assert evento["enrichments"][0]["data"] == {"pessoa": {"area": "financeiro"}}


def test_chave_do_raw_mantem_o_contexto():
    regra = _rule("host", "table_exact", {"dono": "host.dono"}, table="servidores")
    regra["key"] = {"source": "raw.origem.host", "kind": "user"}
    item = ocsf_event(_enrich(_envelope(), (regra, {"dono": "infra"})))["enrichments"][0]
    assert (item["name"], item["value"]) == ("raw.origem.host", UNAVAILABLE)
    assert item["data"] == {"host": {"dono": "infra"}}


# ── evento torto não derruba a entrega ──────────────────────────────────────

@pytest.mark.parametrize("enrichment", [
    "[REDACTED]", [], {"src": {"site": "x"}}, {"_sources": "x"},
    {"_sources": [None, 3, {}, {"rule": "r"}, {"key": 1, "fields": []}]},
    {"_sources": [{"rule": "r", "key": "normalized.a", "fields": ["nao.existe", None]}]},
    # Gravado na fila pela versão anterior, sem ``key``/``fields``.
    {"src": {"site": "x"}, "_sources": [{"rule": "r", "enricher": "geoip"}]},
])
def test_proveniencia_inesperada_sai_sem_enrichments(enrichment):
    env = _envelope()
    env["_centralops"]["enrichment"] = enrichment
    assert ocsf_event(env) == env["normalized"]


def test_expressao_de_chave_invalida_nao_derruba():
    env = _envelope()
    env["_centralops"]["enrichment"] = {
        "a": 1, "_sources": [{"rule": "r", "enricher": "novo", "key": "][", "fields": ["a"]}],
    }
    assert ocsf_event(env)["enrichments"] == [{
        "name": "][", "value": UNAVAILABLE, "type": "novo", "provider": "novo",
        "data": {"a": 1}, "short_desc": "r",
    }]


# ── cada destino que manda só o OCSF ────────────────────────────────────────

def test_destinos_ocsf_recebem_o_contexto():
    from backend.app.collectors.output.destinations.chronicle import ChronicleClient
    from backend.app.collectors.output.destinations.datadog import DatadogClient

    env = _enrich(_envelope(), REDE)
    esperado = ocsf_event(env)["enrichments"]

    nano = render_row(env, payload="ocsf", row_shape="wrapped", event_key="event")
    assert nano["event"]["enrichments"] == esperado

    chronicle = ChronicleClient.format(object.__new__(ChronicleClient), env)
    assert json.loads(base64.b64decode(chronicle["data"]))["enrichments"] == esperado

    datadog = object.__new__(DatadogClient)
    datadog._service, datadog._ddsource, datadog._tags = "s", "d", None
    assert datadog.format(env)["ocsf"]["enrichments"] == esperado


@pytest.mark.asyncio
async def test_security_lake_grava_a_coluna_mesmo_sem_contexto_na_primeira_linha():
    """O Parquet tira as colunas da primeira linha e exige um tipo por coluna."""
    from backend.app.collectors.output.destinations.security_lake import SecurityLakeClient

    linhas: list = []

    class _S3:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def put_object(self, **kwargs):
            return {}

    client = SecurityLakeClient(
        bucket="b", account_id="123456789012", region="us-east-1", source="centralops",
        use_iam_role=True,
    )
    client._client = lambda: _S3()
    client._to_parquet = lambda rows: linhas.extend(rows) or b"PAR1"

    geo = (_rule("geo", "geoip", {"country_iso": "src.pais"}, source="city"), {"country_iso": "BR"})
    lote = [_envelope(), _enrich(_envelope(), REDE), _enrich(_envelope(), geo)]
    resultado = await client.send_batch(lote)

    assert resultado.accepted == 3
    assert linhas[0]["enrichments"] is None
    assert json.loads(linhas[1]["enrichments"][0]["data"]) == {
        "src": {"site": "matriz", "criticidade": "alta"}
    }
    assert json.loads(linhas[2]["enrichments"][0]["data"]) == {"src": {"pais": "BR"}}

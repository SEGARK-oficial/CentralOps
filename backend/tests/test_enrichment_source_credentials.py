"""A credencial de uma fonte só vai para o endereço com que foi cadastrada.

E a fonte compartilhada não some debaixo de quem ainda a usa.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from backend.app.core import edition
from backend.app.db import models
from backend.app.routers import enrichment as router
from backend.tests._enrichment_support import enrichment_api, source_rule


@pytest.fixture()
def api(monkeypatch):
    with enrichment_api(monkeypatch) as value:
        yield value


def _error(response: Any, status: int = 422) -> dict:
    assert response.status_code == status, response.text
    return response.json()["error"]


# ── credencial da fonte ──


_ENDPOINT = {"url": "https://ti.example.com"}


def _opencti(api: Any, org: int) -> dict:
    return api.source(org, "cti", enricher="opencti", config=_ENDPOINT)


def _secret(api: Any, source_id: str) -> Any:
    with api.Session() as db:
        return db.get(models.EnrichmentSource, source_id).secret_ref


@pytest.mark.parametrize(
    "url", ["https://outro.example.com", "http://ti.example.com", "https://ti.example.com:8443"]
)
def test_endereco_novo_exige_a_credencial_de_novo(api, url) -> None:
    source = _opencti(api, api.org("ClienteA"))
    before = _secret(api, source["id"])

    error = _error(api.patch(f"/sources/{source['id']}", json={"config": {"url": url}}))
    assert error["code"] == "enrichment.secret_required_for_new_address"
    assert error["details"]["field"] == "secret"
    assert _secret(api, source["id"]) == before

    r = api.patch(f"/sources/{source['id']}", json={"config": {"url": url}, "secret": "nova"})
    assert r.status_code == 200, r.text


def test_mudar_outro_campo_no_mesmo_endereco_mantem_a_credencial(api) -> None:
    source = _opencti(api, api.org("ClienteA"))
    r = api.patch(
        f"/sources/{source['id']}",
        json={"config": {"url": "https://TI.example.com:443", "page_size": 50}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["secret_configured"] is True


def test_rascunho_nao_manda_a_credencial_gravada_para_outro_endereco(api, monkeypatch) -> None:
    org = api.org("ClienteA")
    source = _opencti(api, org)
    probed: list = []

    def probe(**kwargs: Any) -> Any:
        probed.append(kwargs)
        return router._test_result("accepted", ok=True)

    monkeypatch.setattr(router, "_probe", probe)
    common = {"source_id": source["id"], "organization_id": org}
    body = {**common, "enricher": "opencti", "config": {"url": "https://x.example.net"}}
    assert _error(api.post("/sources/test-draft", json=body))["code"] == (
        "enrichment.secret_required_for_new_address"
    )
    other_provider = {**common, "enricher": "virustotal", "config": {}}
    _error(api.post("/sources/test-draft", json=other_provider))
    assert probed == []

    r = api.post("/sources/test-draft", json={**body, "config": _ENDPOINT})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert len(probed) == 1


def test_trocar_a_credencial_descarta_o_resultado_do_teste_antigo(api) -> None:
    source = _opencti(api, api.org("ClienteA"))
    with api.Session() as db:
        row = db.get(models.EnrichmentSource, source["id"])
        row.last_test_ok, row.last_test_message = False, "test:rejected|HTTP 401"
        db.commit()
    body = api.patch(f"/sources/{source['id']}", json={"secret": "nova"}).json()
    assert body["last_test_ok"] is None


def test_senha_do_redis_dedicado_nao_acompanha_host_novo(api) -> None:
    url = "/api/collectors/enrichment/config"
    first = {"redis_host": "cache.example.com", "redis_password": "senha-de-teste"}
    assert api.client.put(url, json=first).status_code == 200

    error = _error(api.client.put(url, json={"redis_host": "outro.example.com"}))
    assert error["code"] == "enrichment.secret_required_for_new_address"
    assert error["details"]["field"] == "redis_password"
    assert api.client.get(url).json()["redis_host"] == "cache.example.com"
    error = _error(api.client.post(f"{url}/test-redis", json={"redis_host": "outro.example.com"}))
    assert error["details"]["field"] == "redis_password"

    both = {"redis_host": "outro.example.com", "redis_password": "outra"}
    assert api.client.put(url, json=both).status_code == 200


def test_senha_do_redis_dedicado_nao_passa_a_trafegar_sem_tls(api) -> None:
    url = "/api/collectors/enrichment/config"
    first = {
        "redis_host": "cache.example.com", "redis_use_tls": True, "redis_password": "senha-de-teste"
    }
    assert api.client.put(url, json=first).status_code == 200

    for r in (
        api.client.put(url, json={"redis_use_tls": False}),
        api.client.post(
            f"{url}/test-redis", json={"redis_host": "cache.example.com", "redis_use_tls": False}
        ),
    ):
        error = _error(r)
        assert error["code"] == "enrichment.secret_required_without_tls"
        assert error["details"]["field"] == "redis_password"
    assert api.client.get(url).json()["redis_use_tls"] is True
    assert api.client.put(url, json={"redis_port": 6380}).status_code == 200
    both = {"redis_use_tls": False, "redis_password": "senha-de-teste"}
    assert api.client.put(url, json=both).status_code == 200


# ── fonte compartilhada ──


@pytest.fixture()
def family(api, monkeypatch):
    monkeypatch.setattr(edition, "feature_enabled", lambda name: True)
    parent = api.org("Matriz")
    child = api.org("Filial", parent=parent)
    outside = api.org("Parceira")
    return parent, child, outside


def test_apagar_fonte_usada_pela_filha_diz_quem_usa(api, family) -> None:
    parent, child, _ = family
    source = api.source(parent, "vt", shared_organization_ids=[child])
    api.policy(child, [source_rule()], name="Reputação")

    error = _error(api.delete(f"/sources/{source['id']}"), 409)
    assert error["code"] == "enrichment.source_in_use_by_children"
    assert "Filial" in error["message"] and "Reputação" in error["message"]
    assert error["details"]["used_elsewhere"] is False
    assert len(api.get("/sources").json()) == 1


def test_uso_fora_do_alcance_nao_revela_a_organizacao(api, family) -> None:
    parent, _, outside = family
    source = api.source(parent, "vt", shared_organization_ids=[outside])
    api.policy(outside, [source_rule()], name="Política da parceira")
    admin = api.admin_of(parent, "admin-matriz")

    r = admin.delete(f"/sources/{source['id']}")
    error = _error(r, 409)
    assert error["details"]["used_elsewhere"] is True
    assert error["details"]["used_by"] == []
    assert "Parceira" not in r.text and "parceira" not in r.text

    (row,) = admin.get("/sources").json()
    assert row["used_by"] == [] and row["used_elsewhere"] is True


def test_filha_com_fonte_propria_nao_segura_a_da_matriz(api, family) -> None:
    """Homônima própria vence a herdada, igual ao motor: a da matriz está livre."""
    parent, child, _ = family
    shared = api.source(parent, "vt", shared_organization_ids=[child])
    with api.Session() as db:
        db.add(
            models.EnrichmentSource(
                organization_id=child, name="vt", enricher="abuseipdb", config="{}", enabled=True
            )
        )
        db.commit()

    error = _error(api.publish(api.policy(child), [source_rule()]))
    assert error["code"] == "enrichment.source_wrong_provider", "validou contra a da matriz"

    options = api.get("/source-options", params={"organization_id": child}).json()
    assert [(o["name"], o["enricher"], o["inherited"]) for o in options] == [
        ("vt", "abuseipdb", False)
    ]
    assert api.delete(f"/sources/{shared['id']}").status_code in (200, 204)


def test_opcoes_de_fonte_mostram_a_herdada_sem_a_configuracao(api, family) -> None:
    parent, child, _ = family
    api.source(
        parent, "cti", enricher="opencti", config=_ENDPOINT, shared_organization_ids=[child]
    )
    r = api.admin_of(child, "admin-filial").get("/source-options")
    assert r.status_code == 200, r.text
    (option,) = r.json()
    assert option["name"] == "cti" and option["inherited"] is True
    assert "ti.example.com" not in json.dumps(option)

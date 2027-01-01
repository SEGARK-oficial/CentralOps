"""Duas pessoas editando a mesma coisa: a segunda fica sabendo, e não apaga.

A base é opcional na API. Quem publica sem ela continua como antes.
"""

from __future__ import annotations

from typing import Any

import pytest

from backend.app.db import models
from backend.tests._enrichment_support import enrichment_api, table_rule

CONFIG = "/api/collectors/enrichment/config"


@pytest.fixture()
def api(monkeypatch):
    with enrichment_api(monkeypatch) as value:
        yield value


def _conflict(response: Any) -> dict:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "enrichment.stale_base"
    return error["details"]


def _policy(api: Any) -> tuple[str, str]:
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org)
    first = api.publish(policy_id, [table_rule("v1")], base_version_id=None)
    assert first.status_code in (200, 201), first.text
    return policy_id, first.json()["id"]


def test_politica_recusa_base_antiga_e_diz_o_que_esta_em_vigor(api) -> None:
    policy_id, v1 = _policy(api)
    v2 = api.publish(policy_id, [table_rule("v2")], base_version_id=v1, commit_message="da outra aba")
    assert v2.status_code in (200, 201), v2.text

    details = _conflict(api.publish(policy_id, [table_rule("minha")], base_version_id=v1))

    assert details["current_version_id"] == v2.json()["id"]
    assert details["current_version_number"] == 2
    assert details["author"] == "admin"
    assert details["commit_message"] == "da outra aba"
    assert details["created_at"].endswith("Z")
    versions = api.get(f"/policies/{policy_id}/versions").json()
    assert [v["version_number"] for v in versions] == [2, 1], "a recusa não grava nada"


def test_publicar_por_cima_usa_a_versao_devolvida_no_conflito(api) -> None:
    policy_id, v1 = _policy(api)
    api.publish(policy_id, [table_rule("v2")], base_version_id=v1)
    current = _conflict(api.publish(policy_id, [table_rule("minha")], base_version_id=v1))
    r = api.publish(
        policy_id, [table_rule("minha")], base_version_id=current["current_version_id"]
    )
    assert r.status_code in (200, 201), r.text
    assert r.json()["version_number"] == 3


def test_sem_base_publica_como_sempre(api) -> None:
    policy_id, _ = _policy(api)
    assert api.publish(policy_id, [table_rule("v2")]).status_code in (200, 201)
    assert api.publish(policy_id, [table_rule("v3")]).status_code in (200, 201)


def test_base_nula_quer_dizer_que_nao_havia_versao(api) -> None:
    policy_id, _ = _policy(api)
    _conflict(api.publish(policy_id, [table_rule("outra")], base_version_id=None))


def test_reverter_tambem_confere_a_base(api) -> None:
    policy_id, v1 = _policy(api)
    v2 = api.publish(policy_id, [table_rule("v2")], base_version_id=v1).json()["id"]
    v3 = api.publish(policy_id, [table_rule("v3")], base_version_id=v2).json()["id"]

    _conflict(
        api.post(
            f"/policies/{policy_id}/rollback", json={"version_id": v1, "base_version_id": v2}
        )
    )
    r = api.post(
        f"/policies/{policy_id}/rollback", json={"version_id": v1, "base_version_id": v3}
    )
    assert r.status_code == 200, r.text
    assert r.json()["current_version_id"] == v1


def test_tabela_recusa_base_antiga(api) -> None:
    org = api.org("ClienteA")
    table = api.table(org, "ativos", {"alice": {"dono": "ti"}})
    url = f"/tables/{table['id']}/versions"
    base = table["current_version_id"]
    body = {"rows": {"bruno": {"dono": "rh"}}, "commit_message": "x", "base_version_id": base}
    assert api.post(url, json=body).status_code in (200, 201)

    details = _conflict(api.post(url, json=body))
    assert details["current_version_number"] == 2
    _conflict(
        api.post(
            f"/tables/{table['id']}/rollback",
            json={"version_id": base, "base_version_id": base},
        )
    )


def test_duas_publicacoes_no_mesmo_instante_nao_viram_erro_500(api, monkeypatch) -> None:
    """A outra publicação entra entre a leitura do número e a gravação.

    O índice único recusa a segunda; a resposta precisa ser o conflito, com a
    versão que ficou.
    """
    from backend.app.routers import enrichment as router

    policy_id, _ = _policy(api)
    original = router.app_auth.persistable_user_id
    raced = []

    def other_tab_first(user: Any) -> Any:
        if not raced:
            raced.append(True)
            with api.Session() as db:
                other = models.EnrichmentPolicyVersion(
                    policy_id=policy_id, version_number=2, rules="[]", commit_message="outra"
                )
                db.add(other)
                db.flush()
                db.get(models.EnrichmentPolicy, policy_id).current_version_id = other.id
                db.commit()
        return original(user)

    monkeypatch.setattr(router.app_auth, "persistable_user_id", other_tab_first)
    details = _conflict(api.publish(policy_id, [table_rule("minha")]))
    assert details["current_version_number"] == 2
    assert details["commit_message"] == "outra"


def test_configuracao_recusa_versao_antiga(api) -> None:
    base = api.client.get(CONFIG).json()["config_version"]
    first = api.client.put(CONFIG, json={"l1_max_entries": 30000, "base_config_version": base})
    assert first.status_code == 200, first.text

    details = _conflict(
        api.client.put(CONFIG, json={"l1_max_entries": 40000, "base_config_version": base})
    )
    assert details["current_config_version"] == first.json()["config_version"]
    assert details["author"] == "admin"
    assert api.client.get(CONFIG).json()["l1_max_entries"] == 30000
    assert api.client.put(CONFIG, json={"l1_max_entries": 40000}).status_code == 200


def test_versao_da_configuracao_nao_muda_sozinha(api, monkeypatch) -> None:
    """Sem linha no banco, cada processo cifra a senha do ambiente de um jeito. Com a
    cifra na conta, o primeiro "Salvar" acusava uma alteração que ninguém fez."""
    from backend.app.collectors.enrich import config_loader
    from backend.app.core.config import settings

    monkeypatch.setattr(
        settings, "ENRICH_REDIS_URL", "redis://:senha-de-teste@cache.example.com:6379/0", raising=False
    )
    lidas = set()
    for _ in range(3):
        config_loader.reset_process_memo()
        config_loader._env_secret_memo.clear()  # outro processo cifra de novo
        lidas.add(api.client.get(CONFIG).json()["config_version"])
    assert len(lidas) == 1

    config_loader.reset_process_memo()
    config_loader._env_secret_memo.clear()
    r = api.client.put(CONFIG, json={"l1_max_entries": 30000, "base_config_version": lidas.pop()})
    assert r.status_code == 200, r.text


def test_configuracao_criada_por_outro_processo_vira_conflito(api, monkeypatch) -> None:
    """As duas telas abriram antes de existir a linha. A segunda não pode dar 500."""
    from sqlalchemy.exc import IntegrityError

    from backend.app.routers import enrichment_config as router

    base = api.client.get(CONFIG).json()["config_version"]
    original, chamadas = router._get_or_create_row, []

    def _perde_a_corrida(db: Any) -> Any:
        chamadas.append(1)
        if len(chamadas) > 1:
            return original(db)
        with api.Session() as other:
            original(other).l1_max_entries = 30000
            other.commit()
        raise IntegrityError("insert", {}, Exception("unique"))

    monkeypatch.setattr(router, "_get_or_create_row", _perde_a_corrida)
    _conflict(api.client.put(CONFIG, json={"l1_max_entries": 40000, "base_config_version": base}))
    assert api.client.get(CONFIG).json()["l1_max_entries"] == 30000


def test_filha_nao_le_o_nome_de_quem_publicou_pela_plataforma(api) -> None:
    """O nome de usuário costuma ser um e-mail."""
    org = api.org("ClienteA")
    api.table(org, "ativos", {"alice": {"dono": "ti"}})
    policy_id = api.policy(org, [table_rule("v1")])
    admin = api.admin_of(org, "ana")
    assert admin.publish(policy_id, [table_rule("v2")]).status_code in (200, 201)

    def _autores(quem: Any) -> list:
        rows = quem.get(f"/policies/{policy_id}/versions").json()
        rows = rows if isinstance(rows, list) else rows["versions"]
        return [r["author"] for r in sorted(rows, key=lambda r: r["version_number"])]

    assert _autores(api) == ["admin", "ana"]
    fora, propria = _autores(admin)
    assert propria == "ana"
    assert fora and "administrador" in fora and fora != "admin"


def test_mcp_repassa_a_base_so_quando_informada() -> None:
    import asyncio

    from backend.app.mcp.ack_cache import AckCache
    from backend.app.mcp.tools import enrichment as tools

    sent: list[dict] = []

    class _Client:
        async def post(self, path: str, json: Any = None, **kw: Any) -> Any:
            sent.append(json)
            return {"id": "v2"}

    class _Ack:
        async def consume(self, *args: Any) -> None:
            return None

    assert AckCache  # o contrato usado pela ferramenta é só ``consume``
    commit = tools._make_commit(_Ack())  # type: ignore[arg-type]
    common = {"policy_id": "p", "rules": [], "commit_message": "m", "ack_token": "t"}
    asyncio.run(commit(_Client(), **common))  # type: ignore[arg-type]
    asyncio.run(commit(_Client(), **common, base_version_id="v1"))  # type: ignore[arg-type]
    assert "base_version_id" not in sent[0]
    assert sent[1]["base_version_id"] == "v1"

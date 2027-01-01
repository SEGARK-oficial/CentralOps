"""Dado certo na resposta remota: de que fonte veio e até quando vale.

A chave do cache levava só org, enricher e a versão do FORMATO da política (sempre
1). Duas fontes do mesmo enricher liam o resultado uma da outra, e editar a fonte
ou publicar a política não invalidava nada até o TTL vencer. E a fonte era achada
só pelo nome: homônima herdada vencia ou perdia conforme a ordem do banco, e uma
fonte de outro enricher emprestava a credencial dela para o provedor errado.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.collectors.enrich import registry as registry_mod
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich.contract import (
    EnricherCapabilities,
    EnricherRegistration,
    EnrichContext,
)
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.core.config import settings

CHAMADAS: List[Dict[str, Any]] = []


class _Provedor:
    caps = EnricherCapabilities(
        key_kinds=frozenset({"ip"}), mode="remote", suggested_ttl_s=600, suggested_negative_ttl_s=60
    )

    def __init__(self, cfg):
        self._cfg = dict(cfg)

    async def resolve(self, keys, ctx):
        CHAMADAS.append({"cfg": self._cfg, "ref": ctx.secret_ref, "keys": list(keys)})
        return {k: {"veredito": self._cfg.get("conta", "?")} for k in keys}


NOME = "provedor_de_teste_fonte"
if NOME not in registry_mod.registered_names():
    registry_mod.register(
        EnricherRegistration(
            name=NOME, factory=_Provedor, caps=_Provedor.caps, output_fields={"veredito": "x"}
        )
    )


class _Redis:
    """L2 compartilhado entre "workers" (runtimes) do teste."""

    def __init__(self):
        self.data: Dict[str, Any] = {}

    async def mget(self, keys):
        return [self.data.get(k) for k in keys]

    async def get(self, key):
        return self.data.get(key)

    async def exists(self, key):
        return int(key in self.data)

    async def ttl(self, key):
        return -2

    async def set(self, key, value, ex=None, nx=False, px=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    async def eval(self, script, numkeys, *args):
        keys, argv = args[:numkeys], args[numkeys:]
        return sum(1 for k in keys if self.data.get(k) == argv[0] and self.data.pop(k))

    def pipeline(self, transaction=True):
        outer = self

        class _P:
            ops: list = []

            def set(self, key, value, **kw):
                outer.data[key] = value
                return self

            async def execute(self):
                return []

        return _P()


@pytest.fixture()
def banco(tmp_path, monkeypatch):
    import backend.app.db.database as db_module
    from backend.app.db import models as m

    engine = create_engine(f"sqlite:///{tmp_path / 'e.db'}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db_module.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(db_module, "SessionLocal", Session)
    redis = _Redis()
    monkeypatch.setattr(settings, "ENRICH_REDIS_URL", "redis://fake", raising=False)
    monkeypatch.setattr(rt_mod, "build_redis_client", lambda url: redis)
    CHAMADAS.clear()
    with Session() as db:
        for oid in (1, 2):
            db.add(m.Organization(id=oid, name=f"org-{oid}", slug=f"org-{oid}"))
        db.commit()
    yield Session, m
    engine.dispose()


def _fonte(banco, oid, nome, *, conta="a", enricher=NOME, orgs=None, ref="cifra", sid=None):
    Session, m = banco
    with Session() as db:
        row = m.EnrichmentSource(
            organization_id=oid, name=nome, enricher=enricher,
            config=json.dumps({"conta": conta}), secret_ref=ref, enabled=True,
            **({"id": sid} if sid else {}),
        )
        db.add(row)
        db.flush()
        for o in orgs or [oid]:
            db.add(m.EnrichmentSourceOrg(source_id=row.id, organization_id=o))
        db.commit()
        return row.id


def _politica(banco, *fontes, org=1, numero=1):
    """Publica uma política com uma regra por fonte e devolve a compilada pelo loader real."""
    Session, m = banco
    regras = [
        {
            "id": f"r{i}", "enricher": NOME, "source": f,
            "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
            "outputs": [{"from": "veredito", "target": f"_centralops.enrichment.f{i}.v"}],
        }
        for i, f in enumerate(fontes)
    ]
    with Session() as db:
        p = db.query(m.EnrichmentPolicy).filter_by(organization_id=org).first()
        if p is None:
            p = m.EnrichmentPolicy(organization_id=org, name="p", enabled=True)
            db.add(p)
            db.flush()
        v = m.EnrichmentPolicyVersion(
            policy_id=p.id, version_number=numero, commit_message="x",
            rules=json.dumps({"version": 1, "enrichment": regras}),
        )
        db.add(v)
        db.flush()
        p.current_version_id = v.id
        db.commit()
    return rt_mod.load_policy_for_org(org, enabled=True)


def _resolve(politica, org=1, ip="203.0.113.9"):
    rt = rt_mod.EnrichRuntime(max_table_bytes=1 << 20, lru_bytes=1 << 20)
    rt.begin_cycle(org)
    lote = [{"_centralops": {}, "normalized": {"src_endpoint": {"ip": ip}}}]
    res = asyncio.run(
        rt.resolve_remote(politica, lote, EnrichContext(organization_id=org), budget_s=5.0)
    )
    return {r.rule_id: res.get(r.rule_id, ip) for r in politica.rules}


def test_duas_fontes_do_mesmo_enricher_nao_dividem_resposta(banco):
    _fonte(banco, 1, "conta-a", conta="a")
    _fonte(banco, 1, "conta-b", conta="b")
    politica = _politica(banco, "conta-a", "conta-b")
    assert _resolve(politica) == {
        "r0": (True, {"veredito": "a"}), "r1": (True, {"veredito": "b"}),
    }
    # E no segundo lote, já tudo do cache, continua cada uma com a sua.
    n = len(CHAMADAS)
    assert _resolve(politica)["r1"] == (True, {"veredito": "b"})
    assert len(CHAMADAS) == n


def test_editar_a_config_da_fonte_invalida_a_resposta(banco):
    Session, m = banco
    sid = _fonte(banco, 1, "f", conta="antes")
    politica = _politica(banco, "f")
    _resolve(politica)
    with Session() as db:
        db.get(m.EnrichmentSource, sid).config = json.dumps({"conta": "depois"})
        db.commit()
    assert _resolve(politica)["r0"] == (True, {"veredito": "depois"})


def test_regravar_so_a_credencial_nao_joga_o_cache_fora(banco):
    """O ciphertext muda a cada gravação mesmo com a mesma chave; se entrasse na
    chave do cache, salvar a tela sem mudar nada repagaria a cota inteira."""
    Session, m = banco
    sid = _fonte(banco, 1, "f", ref="cifra-1")
    politica = _politica(banco, "f")
    _resolve(politica)
    with Session() as db:
        db.get(m.EnrichmentSource, sid).secret_ref = "cifra-2"
        db.commit()
    _resolve(politica)
    assert len(CHAMADAS) == 1


def test_publicar_a_politica_invalida_a_resposta(banco):
    _fonte(banco, 1, "f")
    _resolve(_politica(banco, "f"))
    _resolve(_politica(banco, "f", numero=2))
    assert len(CHAMADAS) == 2


@pytest.mark.parametrize("propria,herdada", [("aaa", "zzz"), ("zzz", "aaa")])
def test_fonte_propria_vence_a_homonima_herdada(banco, propria, herdada):
    """Nas duas ordens de id: o desempate não pode depender do banco."""
    _fonte(banco, 2, "vt", conta="da-matriz", orgs=[1, 2], sid=herdada)
    _fonte(banco, 1, "vt", conta="propria", sid=propria)
    assert _resolve(_politica(banco, "vt"))["r0"] == (True, {"veredito": "propria"})


def test_fonte_de_outro_enricher_e_erro_de_configuracao(banco, monkeypatch):
    """Sem conferir, a credencial do OpenCTI iria no header do outro provedor."""
    _fonte(banco, 1, "f", enricher="opencti")
    atividade: List[dict] = []

    async def _grava(org, kind, **kw):
        atividade.append(kw)

    monkeypatch.setattr(rt_mod, "_activity", _grava)
    assert _resolve(_politica(banco, "f"))["r0"] == (False, None)
    assert CHAMADAS == []
    assert atividade[0]["reason"] == "config" and "'opencti'" in atividade[0]["detail"]


def test_dry_run_sem_publicacao_ainda_tem_versao_de_cache():
    politica = compile_policy([])
    assert politica.version_id is None and politica.version == 1

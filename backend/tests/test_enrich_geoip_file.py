"""A base GeoIP no disco: trocar com ela em uso, perceber a troca, base corrompida.

Com um ``.mmdb`` mínimo de verdade, montado aqui: o que se protege (mapeamento em
memória, troca do arquivo) não existe num leitor de mentira.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import textwrap
from typing import Any, Dict, List

import pytest

from backend.app.collectors.enrich import enrichers  # noqa: F401
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich import shared as shared_mod
from backend.app.collectors.enrich.contract import EnrichContext
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.collectors.enrich.enrichers import geoip
from backend.app.core.config import settings

pytest.importorskip("maxminddb")

IP = "10.1.1.1"


# ── um .mmdb de verdade ──────────────────────────────────────────────────────


def _ctrl(tipo: int, tamanho: int) -> bytes:
    base, ext = (tipo << 5, b"") if tipo <= 7 else (0, bytes([tipo - 7]))
    if tamanho < 29:
        return bytes([base | tamanho]) + ext
    return bytes([base | 29]) + ext + bytes([tamanho - 29])


def _texto(s: str) -> bytes:
    return _ctrl(2, len(s)) + s.encode()


def _num(v: int, tipo: int = 6) -> bytes:
    b = v.to_bytes(8, "big").lstrip(b"\0")
    return _ctrl(tipo, len(b)) + b


def _mapa(d: Dict[str, bytes]) -> bytes:
    return _ctrl(7, len(d)) + b"".join(_texto(k) + v for k, v in d.items())


def _base(pais: str, *, corrompida: bool = False) -> bytes:
    """10.0.0.0/8 → ``pais``. Os 400 KB de enchimento passam de uma página."""
    nos, bits = 8, [0, 0, 0, 0, 1, 0, 1, 0]
    registro = _mapa({"country": _mapa({"iso_code": _texto(pais)})})
    if corrompida:
        registro = b"\xff" * len(registro)
    arvore = b""
    for i, bit in enumerate(bits):
        par = [nos, nos]
        par[bit] = i + 1 if i < nos - 1 else nos + 16
        arvore += b"".join(struct.pack(">I", v)[1:] for v in par)
    meta = _mapa({
        "node_count": _num(nos), "record_size": _num(24, 5), "ip_version": _num(4, 5),
        "database_type": _texto("GeoLite2-Country"),
        "languages": _ctrl(11, 1) + _texto("en"),
        "binary_format_major_version": _num(2, 5),
        "binary_format_minor_version": _num(0, 5),
        "build_epoch": _num(1_700_000_000, 9), "description": _mapa({"en": _texto("t")}),
    })
    return arvore + b"\0" * 16 + registro + b"\0" * 400_000 + b"\xab\xcd\xefMaxMind.com" + meta


@pytest.fixture()
def pasta(tmp_path, monkeypatch):
    bases, copias = tmp_path / "bases", tmp_path / "tmp"
    bases.mkdir()
    copias.mkdir()
    monkeypatch.setattr(settings, "ENRICH_GEOIP_DIR", str(bases), raising=False)
    monkeypatch.setattr(geoip.tempfile, "tempdir", str(copias))
    return bases


def _copias() -> List[str]:
    return sorted(f for f in os.listdir(geoip._copies_dir()) if f.endswith(".mmdb"))


def _pais(tabela: Any) -> Any:
    return (tabela.lookup(IP) or {}).get("country_iso")


async def _carrega(arquivo: str = "b.mmdb") -> Any:
    enricher = geoip.GeoIPEnricher({"file": arquivo, "kind": "country"})
    return await enricher.load(EnrichContext(organization_id=1))


# ── troca com a base em uso ──────────────────────────────────────────────────


def test_encurtar_a_base_em_uso_nao_mata_o_processo(pasta, tmp_path):
    """Num processo à parte: sem a cópia, o sinal é SIGBUS e não há o que capturar."""
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    programa = textwrap.dedent(
        """
        import asyncio, os, sys, tempfile
        tempfile.tempdir = sys.argv[2]
        from backend.app.core.config import settings
        settings.ENRICH_GEOIP_DIR = sys.argv[1]
        from backend.app.collectors.enrich.contract import EnrichContext
        from backend.app.collectors.enrich.enrichers.geoip import GeoIPEnricher
        t = asyncio.run(
            GeoIPEnricher({"file": "b.mmdb", "kind": "country"}).load(EnrichContext(organization_id=1))
        )
        os.truncate(os.path.join(sys.argv[1], "b.mmdb"), 0)
        print("depois:", t.lookup("10.1.1.1")["country_iso"])
        """
    )
    saida = subprocess.run(
        [sys.executable, "-c", programa, str(pasta), str(tmp_path / "tmp")],
        capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert saida.returncode == 0, saida.stderr[-500:]
    assert "depois: BR" in saida.stdout


async def test_copia_e_uma_so_e_a_antiga_e_removida(pasta):
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    antiga = await _carrega()
    assert _pais(await _carrega()) == "BR"
    assert len(_copias()) == 1, "os processos da máquina usam a mesma cópia"
    (pasta / "b.mmdb").write_bytes(_base("AR"))
    os.utime(pasta / "b.mmdb", ns=(1, 1))
    assert _pais(await _carrega()) == "AR"
    assert len(_copias()) == 1
    assert _pais(antiga) == "BR", "quem ainda usa a anterior não a perde"


async def test_uma_base_nao_apaga_a_copia_da_outra(pasta):
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    (pasta / "c.mmdb").write_bytes(_base("AR"))
    assert [_pais(await _carrega(f)) for f in ("b.mmdb", "c.mmdb", "b.mmdb")] == ["BR", "AR", "BR"]
    assert len(_copias()) == 2


async def test_base_gravada_durante_a_copia_nao_e_usada(pasta, monkeypatch):
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    original = geoip.shutil.copyfile

    def _copia_enquanto_gravam(src, dst):
        original(src, dst)
        os.utime(src, ns=(5, 5))

    monkeypatch.setattr(geoip.shutil, "copyfile", _copia_enquanto_gravam)
    with pytest.raises(OSError, match="sendo gravada"):
        await _carrega()
    assert _copias() == [] and not [f for f in os.listdir(geoip._copies_dir()) if f.endswith(".part")]
    monkeypatch.setattr(geoip.shutil, "copyfile", original)
    assert _pais(await _carrega()) == "BR"


async def test_sem_espaco_para_a_copia_usa_a_memoria(pasta, monkeypatch, caplog):
    (pasta / "b.mmdb").write_bytes(_base("BR"))

    def _cheio(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(geoip.shutil, "copyfile", _cheio)
    tabela = await _carrega()
    os.truncate(pasta / "b.mmdb", 0)
    assert _pais(tabela) == "BR"
    assert tabela.approx_bytes > 400_000, "em memória, o tamanho da base conta no teto"
    assert any(getattr(r, "event", "") == "enrich.geoip.in_memory" for r in caplog.records)


async def test_diretorio_de_copias_de_outro_dono_e_recusado(pasta, monkeypatch):
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    os.chmod(geoip._copies_dir(), 0o777)
    with pytest.raises(PermissionError):
        geoip._copies_dir()


# ── no motor ─────────────────────────────────────────────────────────────────

POLITICA = compile_policy([{
    "id": "g", "enricher": "geoip", "source": "geo", "on_miss": "tag", "on_error": "tag",
    "tags": ["sem-pais"],
    "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
    "outputs": [{"from": "country_iso", "target": "_centralops.enrichment.g.pais"}],
}])


@pytest.fixture()
def motor(pasta, monkeypatch):
    atividade: List[dict] = []

    async def _grava(org, kind, **kw):
        atividade.append(kw)

    monkeypatch.setattr(rt_mod, "_activity", _grava)
    monkeypatch.setattr(rt_mod, "_LOCAL_RETRY_S", 0.0)
    shared = shared_mod.SharedState()

    async def _ciclo():
        rt = rt_mod.EnrichRuntime(max_table_bytes=1 << 20, lru_bytes=1 << 22, shared=shared)
        monkeypatch.setattr(
            rt, "_resolve_source", lambda org, nome: ({"file": "b.mmdb", "kind": "country"}, None)
        )
        rt.begin_cycle(1)
        tabelas = await rt.load_tables(POLITICA, EnrichContext(organization_id=1))
        falhas = [r.rule_id for r in POLITICA.local_rules() if r.rule_id not in tabelas]
        envelope = {"normalized": {"src_endpoint": {"ip": IP}}, "_centralops": {}}
        stats = rt_mod.ApplyStats()
        rt_mod.apply(
            envelope, POLITICA.local_rules(),
            rt_mod.TableResolution(tabelas, failed_rules=falhas), stats,
        )
        return envelope["_centralops"], stats

    _ciclo.atividade = atividade  # type: ignore[attr-defined]
    return _ciclo


async def test_base_nova_vale_sem_reiniciar(pasta, motor):
    (pasta / "b.mmdb").write_bytes(_base("BR"))
    assert (await motor())[0]["enrichment"]["g"]["pais"] == "BR"
    assert (await motor())[0]["enrichment"]["g"]["pais"] == "BR"
    assert len(motor.atividade) == 1
    nova = pasta / "nova"
    nova.write_bytes(_base("AR"))
    os.replace(nova, pasta / "b.mmdb")
    assert (await motor())[0]["enrichment"]["g"]["pais"] == "AR"
    assert len(motor.atividade) == 2


async def test_base_que_some_ou_chega_pela_metade_nao_derruba_a_que_esta_em_uso(pasta, motor):
    inteira = _base("BR")
    (pasta / "b.mmdb").write_bytes(inteira)
    await motor()
    (pasta / "b.mmdb").write_bytes(inteira[: len(inteira) // 2])
    assert (await motor())[0]["enrichment"]["g"]["pais"] == "BR"
    os.remove(pasta / "b.mmdb")
    assert (await motor())[0]["enrichment"]["g"]["pais"] == "BR"
    assert [a["ok"] for a in motor.atividade][0] is True and motor.atividade[-1]["ok"] is False


async def test_base_corrompida_conta_erro_e_nao_miss(pasta, motor):
    """Como miss, pareceria que nenhum IP do mundo tem país."""
    (pasta / "b.mmdb").write_bytes(_base("BR", corrompida=True))
    evento, stats = await motor()
    assert sum(stats.errors.values()) == 1 and sum(stats.misses.values()) == 0
    assert evento["enrichment_tags"] == ["enrich_degraded"]

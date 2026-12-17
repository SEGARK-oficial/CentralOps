"""Dimensionamento do compose: a conta de memória precisa fechar — e ser conferida.

Numa instalação de produção (dez/2026) um host travou por exaustão de memória
com todos os containers "dentro do limite". Três propriedades do compose
permitiam isso, e cada teste abaixo trava o conserto de uma:

* a soma dos limites passava da RAM do host e nada conferia;
* cada container podia usar o DOBRO do limite somando swap (default do Docker),
  o que troca um kill localizado por horas de swap num disco lento;
* concorrência e limites eram literais no arquivo — "dimensionar" era editar o
  compose (e a overlay EE repetia os mesmos literais).

São testes de árvore de fonte (leem ``compose/`` e ``scripts/``).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Dict, List

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.source_only

_REPO = Path(__file__).resolve().parents[2]
_COMPOSE_DIR = _REPO / "compose"
_BASE = _COMPOSE_DIR / "docker-compose.yml"
_EE = _COMPOSE_DIR / "docker-compose.ee.yml"
_SIZING_DIR = _COMPOSE_DIR / "sizing"
_CHECK = _COMPOSE_DIR / "sizing-check.sh"
_START_COLLECTOR = _REPO / "scripts" / "start-collector.sh"
_START_API = _REPO / "scripts" / "start-api.sh"

_CELERY_WORKERS = (
    "collector-worker-priority",
    "collector-worker-bulk",
    "collector-worker-maintenance",
    "collector-worker-query",
    "collector-dispatcher",
)


class _Loader(yaml.SafeLoader):
    """SafeLoader que aceita o ``!reset`` do compose (usado na overlay EE)."""


_Loader.add_constructor("!reset", lambda loader, node: None)


def _services(path: Path) -> Dict[str, dict]:
    if not path.is_file():
        pytest.skip(f"compose não encontrado em {path} (rodando fora do repo)")
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    return {n: s for n, s in (data.get("services") or {}).items() if isinstance(s, dict)}


def _mem_limit(svc: dict) -> str | None:
    limit = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
    value = limit.get("memory")
    return None if value is None else str(value)


def _env(svc: dict) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in svc.get("environment") or []:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out


def _concurrency_arg(svc: dict) -> str | None:
    for arg in svc.get("command") or []:
        if str(arg).startswith("--concurrency="):
            return str(arg)
    return None


# ── compose: swap, log e variáveis ───────────────────────────────────────────


def test_todo_limite_de_memoria_vem_sem_swap() -> None:
    """``memswap_limit`` igual ao limite ⇒ o container não usa swap."""
    services = _services(_BASE)
    com_limite = {n: _mem_limit(s) for n, s in services.items() if _mem_limit(s)}
    assert len(com_limite) >= 15, "parser não achou os limites (controle positivo)"
    errados = [
        f"{name}: memory={limit!r} memswap_limit={services[name].get('memswap_limit')!r}"
        for name, limit in com_limite.items()
        if str(services[name].get("memswap_limit")) != limit
    ]
    assert not errados, (
        "limite de memória sem `memswap_limit` idêntico (o Docker libera o dobro "
        "em swap): " + "; ".join(errados)
    )


def test_todo_servico_tem_rotacao_de_log() -> None:
    sem = sorted(
        name
        for name, svc in _services(_BASE).items()
        if not ((svc.get("logging") or {}).get("options") or {}).get("max-size")
    )
    assert not sem, f"serviço(s) sem rotação de log (json-file cresce até encher o disco): {sem}"


def test_concorrencia_dos_workers_e_variavel_na_base_e_na_overlay_ee() -> None:
    """A overlay EE substitui o ``command`` inteiro: se ela voltar ao literal,
    a variável passa a valer só na edição community — em silêncio."""
    base, overlay = _services(_BASE), _services(_EE)
    for name in _CELERY_WORKERS:
        arg_base = _concurrency_arg(base[name])
        arg_ee = _concurrency_arg(overlay[name])
        assert arg_base and re.fullmatch(r"--concurrency=\$\{[A-Z_]+:-\d+\}", arg_base), (
            f"{name}: concorrência literal na base: {arg_base!r}"
        )
        assert arg_ee == arg_base, (
            f"{name}: base e overlay EE divergem ({arg_base!r} x {arg_ee!r})"
        )
        for flag in ("--without-gossip", "--without-mingle"):
            assert flag in (overlay[name].get("command") or []), (
                f"{name}: overlay EE sem {flag}"
            )
        assert "--without-heartbeat" not in (overlay[name].get("command") or [])


def test_sizing_check_soma_todo_servico_que_sempre_sobe() -> None:
    """Serviço novo com limite e fora do ``SIZING_LIMITS`` deixa a soma menor
    que a real — a checagem aprova uma conta que não fecha."""
    services = _services(_BASE)
    raw = _env(services["sizing-check"])["SIZING_LIMITS"]
    declarados = {}
    for line in raw.splitlines():
        line = line.strip()
        if line:
            name, _, spec = line.partition("=")
            declarados[name] = spec
    esperados = {
        name: _mem_limit(svc)
        for name, svc in services.items()
        if _mem_limit(svc) and not svc.get("profiles")
    }
    faltando = sorted(set(esperados) - set(declarados))
    assert not faltando, f"fora do SIZING_LIMITS: {faltando}"
    for name, limit in esperados.items():
        spec = declarados[name]
        assert spec.startswith(f"{limit}x"), (
            f"{name}: SIZING_LIMITS usa {spec!r}, o serviço usa {limit!r}"
        )
        replicas = (services[name].get("deploy") or {}).get("replicas")
        if replicas is not None:
            assert spec == f"{limit}x{replicas}", (
                f"{name}: réplicas divergem ({spec!r} x {replicas!r})"
            )


def test_api_so_sobe_depois_da_checagem() -> None:
    deps = _services(_BASE)["centralops"].get("depends_on") or {}
    assert (deps.get("sizing-check") or {}).get("condition") == "service_completed_successfully"


def test_perfis_so_definem_variaveis_que_o_compose_le() -> None:
    """Variável com nome errado num perfil é no-op mudo: o operador acha que
    dimensionou e a stack sobe com o default."""
    texto = _BASE.read_text(encoding="utf-8")
    perfis = sorted(_SIZING_DIR.glob("*.env"))
    assert {p.name for p in perfis} >= {"pequeno.env", "medio.env", "grande.env"}
    for perfil in perfis:
        for line in perfil.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key = line.split("=", 1)[0]
            assert f"${{{key}:-" in texto, f"{perfil.name}: {key} não é lida pelo compose"


def test_perfil_pequeno_e_o_default_do_compose() -> None:
    texto = _BASE.read_text(encoding="utf-8")
    for line in (_SIZING_DIR / "pequeno.env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        defaults = set(re.findall(r"\$\{" + re.escape(key) + r":-([^}]*)\}", texto))
        assert defaults == {value}, (
            f"pequeno.env diz {key}={value}, o compose tem default(s) {sorted(defaults)}"
        )


# ── sizing-check.sh ──────────────────────────────────────────────────────────


def _meminfo(tmp_path: Path, *, total_mib: int, avail_mib: int, swap_mib: int = 0, swap_free_mib: int = 0) -> Path:
    path = tmp_path / "meminfo"
    path.write_text(
        f"MemTotal:       {total_mib * 1024} kB\n"
        f"MemAvailable:   {avail_mib * 1024} kB\n"
        f"SwapTotal:      {swap_mib * 1024} kB\n"
        f"SwapFree:       {swap_free_mib * 1024} kB\n",
        encoding="utf-8",
    )
    return path


def _run_check(tmp_path: Path, limits: List[str], **env: str) -> subprocess.CompletedProcess:
    full_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "SIZING_LIMITS": "\n".join(limits),
        **env,
    }
    return subprocess.run(
        ["sh", str(_CHECK)], env=full_env, capture_output=True, text=True, timeout=30
    )


def test_check_aprova_quando_a_conta_fecha(tmp_path) -> None:
    info = _meminfo(tmp_path, total_mib=8192, avail_mib=6000)
    res = _run_check(
        tmp_path, ["api=1gx1", "bulk=1536mx1", "prio=1gx2"],
        MEMINFO_PATH=str(info), SIZING_CHECK_MODE="enforce",
        REDIS_MAXMEMORY="512mb", REDIS_MEMORY_LIMIT="768m",
    )
    assert res.returncode == 0, res.stderr
    assert "soma dos limites = 4608 MiB" in res.stdout
    assert "sizing-check: ok." in res.stdout


def test_check_avisa_mas_sobe_em_warn(tmp_path) -> None:
    info = _meminfo(tmp_path, total_mib=4096, avail_mib=3500)
    res = _run_check(tmp_path, ["a=4gx1", "b=4gx1"], MEMINFO_PATH=str(info))
    assert res.returncode == 0
    assert "AVISO" in res.stderr and "soma dos limites" in res.stderr


def test_check_recusa_em_enforce_quando_a_soma_nao_cabe(tmp_path) -> None:
    info = _meminfo(tmp_path, total_mib=4096, avail_mib=3500)
    res = _run_check(
        tmp_path, ["a=4gx1", "b=4gx1"], MEMINFO_PATH=str(info), SIZING_CHECK_MODE="enforce"
    )
    assert res.returncode == 1
    assert "NÃO vai subir" in res.stderr


def test_check_respeita_o_fator_de_overcommit(tmp_path) -> None:
    """6 GiB de limites em 4 GiB = 1,5x: passa em 1.5 (default), reprova em 1.0."""
    info = _meminfo(tmp_path, total_mib=4096, avail_mib=3500)
    ok = _run_check(tmp_path, ["a=3gx2"], MEMINFO_PATH=str(info), SIZING_CHECK_MODE="enforce")
    assert ok.returncode == 0, ok.stderr
    forte = _run_check(
        tmp_path, ["a=3gx2"], MEMINFO_PATH=str(info),
        SIZING_CHECK_MODE="enforce", SIZING_MAX_OVERCOMMIT="1.0",
    )
    assert forte.returncode == 1


def test_check_pega_maxmemory_do_redis_acima_do_limite_do_container(tmp_path) -> None:
    """O par medido em produção: maxmemory 1024mb num container de 768m. O Redis
    é morto pelo limite antes de expirar uma chave sequer."""
    info = _meminfo(tmp_path, total_mib=16384, avail_mib=12000)
    res = _run_check(
        tmp_path, ["redis=768mx1"], MEMINFO_PATH=str(info), SIZING_CHECK_MODE="enforce",
        REDIS_MAXMEMORY="1024mb", REDIS_MEMORY_LIMIT="768m",
    )
    assert res.returncode == 1
    assert "REDIS_MAXMEMORY" in res.stderr


def test_check_avisa_host_ja_sem_folga(tmp_path) -> None:
    """Limites que cabem não ajudam se outra carga já ocupa a máquina: é o caso
    de host compartilhado e de memória retomada pelo hipervisor."""
    info = _meminfo(tmp_path, total_mib=16384, avail_mib=1500, swap_mib=4096, swap_free_mib=100)
    res = _run_check(tmp_path, ["a=1gx1"], MEMINFO_PATH=str(info), SIZING_CHECK_MODE="enforce")
    assert res.returncode == 1
    assert "disponíveis AGORA" in res.stderr
    assert "swap em uso" in res.stderr


def test_check_desligado_nao_bloqueia(tmp_path) -> None:
    res = _run_check(tmp_path, ["a=999gx1"], MEMINFO_PATH="/nao/existe", SIZING_CHECK_MODE="off")
    assert res.returncode == 0


def test_check_sem_meminfo_nao_bloqueia(tmp_path) -> None:
    """Falha ABERTA: sem como medir, a checagem não pode impedir o boot."""
    res = _run_check(
        tmp_path, ["a=999gx1"], MEMINFO_PATH=str(tmp_path / "ausente"), SIZING_CHECK_MODE="enforce"
    )
    assert res.returncode == 0


# ── entrypoints ──────────────────────────────────────────────────────────────


def _fake_bin(tmp_path: Path, *, curl_ok: bool) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    scripts = {
        "python": f'#!/bin/sh\necho "python $*" >> "{log}"\nexit 0\n',
        "curl": f'#!/bin/sh\necho "curl" >> "{log}"\nexit {0 if curl_ok else 22}\n',
        "sleep": "#!/bin/sh\nexit 0\n",
    }
    for name, body in scripts.items():
        target = bindir / name
        target.write_text(body, encoding="utf-8")
        target.chmod(0o755)
    return bindir


def _run_collector(tmp_path: Path, *, curl_ok: bool, **env: str) -> tuple[subprocess.CompletedProcess, str]:
    bindir = _fake_bin(tmp_path, curl_ok=curl_ok)
    full_env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "APP_MASTER_KEY": "k" * 40,
        **env,
    }
    res = subprocess.run(
        ["sh", str(_START_COLLECTOR), "echo", "worker-subiu"],
        env=full_env, capture_output=True, text=True, timeout=60,
    )
    log = tmp_path / "calls.log"
    return res, (log.read_text(encoding="utf-8") if log.exists() else "")


def test_worker_migra_sozinho_quando_nao_ha_espera(tmp_path) -> None:
    """Sem WAIT_FOR_API_SECONDS (k8s, e todo deploy anterior) nada muda."""
    res, calls = _run_collector(tmp_path, curl_ok=True)
    assert res.returncode == 0, res.stderr
    assert "python -m app.db.migrate" in calls
    assert "curl" not in calls
    assert "worker-subiu" in res.stdout


def test_worker_pula_a_migracao_quando_a_api_esta_pronta(tmp_path) -> None:
    res, calls = _run_collector(tmp_path, curl_ok=True, WAIT_FOR_API_SECONDS="30")
    assert res.returncode == 0, res.stderr
    assert "app.db.migrate" not in calls, "migrou mesmo com a API pronta"
    assert "worker-subiu" in res.stdout


def test_worker_nao_fica_refem_da_api(tmp_path) -> None:
    """API fora do ar ⇒ passado o prazo o worker migra e sobe assim mesmo."""
    res, calls = _run_collector(tmp_path, curl_ok=False, WAIT_FOR_API_SECONDS="6")
    assert res.returncode == 0, res.stderr
    assert "python -m app.db.migrate" in calls
    assert "worker-subiu" in res.stdout


def test_espera_invalida_cai_no_comportamento_antigo(tmp_path) -> None:
    res, calls = _run_collector(tmp_path, curl_ok=True, WAIT_FOR_API_SECONDS="abc")
    assert res.returncode == 0, res.stderr
    assert "python -m app.db.migrate" in calls


def test_entrypoints_limitam_as_arenas_do_malloc() -> None:
    for script in (_START_API, _START_COLLECTOR):
        assert 'export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"' in script.read_text(encoding="utf-8"), (
            f"{script.name}: sem teto de arenas do glibc"
        )

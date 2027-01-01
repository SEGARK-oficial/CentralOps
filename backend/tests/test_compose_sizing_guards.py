"""Recursos do compose: a conta de memória dos valores padrão precisa fechar.

Numa instalação de produção (dez/2026) um host travou por exaustão de memória
com todos os containers "dentro do limite". Três propriedades do compose
permitiam isso, e cada teste abaixo trava o conserto de uma:

* a soma dos limites padrão passava da RAM do host recomendado;
* cada container podia usar o DOBRO do limite somando swap (default do Docker),
  o que troca um kill localizado por horas de swap num disco lento;
* concorrência e limites eram literais no arquivo — ajustar ao host era editar
  o compose (e a overlay EE repetia os mesmos literais).

São testes de árvore de fonte (leem ``compose/`` e ``scripts/``).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Dict

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.source_only

_REPO = Path(__file__).resolve().parents[2]
_COMPOSE_DIR = _REPO / "compose"
_BASE = _COMPOSE_DIR / "docker-compose.yml"
_EE = _COMPOSE_DIR / "docker-compose.ee.yml"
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


_DEFAULT = re.compile(r"^\$\{[A-Z0-9_]+:-([^}]+)\}$")
_UNITS = {"k": 1 / 1024, "m": 1, "g": 1024}

#: Host para o qual os valores padrão do compose são recomendados (a doc
#: "Dimensionamento e pré-requisitos" repete este número).
_HOST_PADRAO_MIB = 8 * 1024
#: Limite é teto de anomalia, não reserva: até 1,5x a RAM é aceitável.
_OVERCOMMIT_MAX = 1.5


def _resolve(value: object) -> str:
    """``${VAR:-padrão}`` → ``padrão``; literal fica como está."""
    text = str(value).strip()
    match = _DEFAULT.match(text)
    return match.group(1) if match else text


def _mib(value: object) -> float:
    text = _resolve(value).lower().rstrip("b")
    unit = text[-1]
    assert unit in _UNITS, f"unidade de memória inesperada: {value!r}"
    return float(text[:-1]) * _UNITS[unit]


def test_ajustes_do_enriquecimento_chegam_ao_processador() -> None:
    """O que não está na lista do serviço não chega ao processo, e o padrão escrito
    aqui não pode divergir do padrão do código."""
    from backend.app.core.config import Settings

    env = _env(_services(_BASE)["collector-raw-processor"])
    for name in (
        "ENRICH_REMOTE_LATE_TIMEOUT_S", "ENRICH_REMOTE_LATE_MAX_TASKS",
        "ENRICH_REDIS_TIMEOUT_S", "ENRICH_TABLE_MAX_STALE_S",
        "ENRICH_TABLE_LOAD_TIMEOUT_S", "ENRICH_HTTP_MAX_BYTES",
    ):
        m = re.fullmatch(r"\$\{" + name + r":-([\d.]+)\}", env.get(name, ""))
        assert m, f"{name} não chega ao processador"
        assert float(m.group(1)) == float(Settings.model_fields[name].default), name


def test_bases_geoip_montadas_onde_o_codigo_procura() -> None:
    from backend.app.core.config import Settings

    alvo = Settings.model_fields["ENRICH_GEOIP_DIR"].default
    services = _services(_BASE)
    for name in ("collector-raw-processor", "centralops"):
        assert any(str(v).endswith(f":{alvo}:ro") for v in services[name]["volumes"]), name


def test_limites_padrao_cabem_no_host_recomendado() -> None:
    """Soma dos limites padrão (x réplicas padrão) dos serviços que sempre
    sobem. Serviço novo com limite generoso reprova aqui, não no cliente."""
    total = 0.0
    contados = []
    for name, svc in _services(_BASE).items():
        if svc.get("profiles") or _mem_limit(svc) is None:
            continue
        replicas = int(_resolve((svc.get("deploy") or {}).get("replicas", 1)))
        total += _mib(_mem_limit(svc)) * replicas
        contados.append(name)
    assert len(contados) >= 10, f"serviços com limite: {contados}"
    assert total <= _HOST_PADRAO_MIB * _OVERCOMMIT_MAX, (
        f"limites padrão somam {total:.0f} MiB, acima de {_OVERCOMMIT_MAX}x "
        f"{_HOST_PADRAO_MIB} MiB (host recomendado para os valores padrão)"
    )


def test_receptor_syslog_sobe_por_padrao_e_da_para_desligar() -> None:
    svc = _services(_BASE)["syslog-receiver"]
    assert not svc.get("profiles")
    assert svc["deploy"]["replicas"] == "${SYSLOG_RECEIVER_REPLICAS:-1}"
    # Porta 0 no .env tem de chegar ao processo: a do container é fixa.
    env = _env(svc)
    for kind, port in (("UDP", 514), ("TCP", 514), ("TLS", 6514)):
        assert env[f"SYSLOG_{kind}_PORT"] == str(port)
        assert env[f"SYSLOG_{kind}_HOST_PORT"] == f"${{SYSLOG_{kind}_PORT:-{port}}}"
    # Sem APP_MASTER_KEY no .env (dev) a chave vem do volume da API.
    assert "app-data:/app/data:ro" in svc["volumes"]


def test_limite_do_redis_acompanha_o_maxmemory() -> None:
    """O Redis usa memória além do ``maxmemory`` (buffers, cópia do rewrite do
    AOF). Limite do container abaixo de ~1,5x o ``maxmemory`` mata o Redis antes
    de ele começar a expirar chaves."""
    redis = _services(_BASE)["redis"]
    command = [str(a) for a in redis.get("command") or []]
    maxmemory = _mib(command[command.index("--maxmemory") + 1])
    limite = _mib(_mem_limit(redis))
    assert limite >= 1.5 * maxmemory, (
        f"redis: limite {limite:.0f} MiB < 1,5x maxmemory {maxmemory:.0f} MiB"
    )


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

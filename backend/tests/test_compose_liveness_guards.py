"""Container ``Up`` não é worker consumindo, e ``PING`` não é Redis gravando.

Duas cegueiras que, juntas, transformaram ~15 min de disco cheio em ~6h de coleta
parada (ago/2026):

1. Os serviços ``collector-*`` não tinham healthcheck. O consumer Celery morreu
   com ``Unrecoverable error`` ao não conseguir gravar o ACK, o processo ficou de
   pé, e ``docker compose ps`` mostrou ``Up`` o tempo todo. O ``restart:
   unless-stopped`` só age se o processo SAIR — e ele não saiu.
2. O healthcheck dos dois Redis era ``redis-cli ping``. ``PING`` é comando de
   LEITURA e responde ``PONG`` normalmente sob MISCONF, o estado em que o Redis
   recusa toda ESCRITA por não conseguir persistir. As duas instâncias ficaram
   ``(healthy)`` por horas recusando 100% das escritas.

E uma terceira, que o conserto da primeira criou (dez/2026): o healthcheck dos
workers passou a ser ``celery inspect ping``, que sobe um Python e importa a
aplicação inteira a cada sondagem. Num host sem folga de memória a sondagem
passava do prazo, o Docker matava só o ``sh -c`` e o ``celery inspect`` ficava
órfão — o sinal de saúde alimentando a doença. A prova de consumer vivo agora é
um heartbeat em arquivo gravado pelo próprio laço do consumer
(``app/collectors/worker_liveness.py``), e o healthcheck é um ``stat``.

Guarda estrutural: lê o compose como texto (sem dependência de YAML, igual a
``test_compose_celery_queues_consumed``).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = REPO_ROOT / "compose" / "docker-compose.yml"

_SERVICE_RE = re.compile(r"^  ([a-z0-9][a-z0-9._-]*):\s*$")

#: Serviços que rodam ``celery worker``. Todos gravam o MESMO arquivo de
#: heartbeat, cada um no próprio container.
_CELERY_WORKERS = (
    "collector-worker-priority",
    "collector-worker-bulk",
    "collector-worker-maintenance",
    "collector-worker-query",
    "collector-dispatcher",
)

#: Serviços da app fora do Celery (asyncio, sem Celery) → arquivo de heartbeat de cada um.
_DATAPLANE_HEARTBEATS = {
    "collector-raw-processor": "/tmp/processor-heartbeat",
    "collector-kafka-dispatcher": "/tmp/dispatcher-heartbeat",
    "syslog-receiver": "/tmp/syslog-heartbeat",
}

_WORKER_HEARTBEAT = "/tmp/worker-heartbeat"

_REDIS_SERVICES = ("redis", "redis-control")


def _service_blocks() -> dict[str, list[str]]:
    """``{nome_do_serviço: [linhas do bloco]}``."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in COMPOSE_PATH.read_text(encoding="utf-8").splitlines():
        m = _SERVICE_RE.match(line)
        if m:
            current = m.group(1)
            blocks[current] = []
            continue
        if current is not None:
            blocks[current].append(line)
    return blocks


def _healthcheck_test(block: list[str]) -> str | None:
    for line in block:
        stripped = line.strip()
        if stripped.startswith("test:"):
            return stripped
    return None


def test_parser_enxerga_os_servicos_esperados() -> None:
    """Controle POSITIVO — sem ele os testes abaixo passam por vacuidade.

    Um regex quebrado devolveria zero blocos e todo ``for`` viraria no-op.
    """
    blocks = _service_blocks()
    esperados = (
        set(_CELERY_WORKERS)
        | set(_DATAPLANE_HEARTBEATS)
        | set(_REDIS_SERVICES)
        | {"collector-beat", "centralops", "syslog-receiver"}
    )
    faltando = esperados - set(blocks)
    assert not faltando, f"parser não achou os serviços: {sorted(faltando)}"


def test_todo_worker_celery_tem_healthcheck_de_consumer() -> None:
    for service in _CELERY_WORKERS:
        block = _service_blocks()[service]
        test = _healthcheck_test(block)
        assert test is not None, (
            f"{service} está sem healthcheck. Sem ele, um consumer morto dentro "
            f"de um processo vivo aparece como 'Up' e a fila para em silêncio."
        )
        assert _WORKER_HEARTBEAT in test and "stat -c %Y" in test, (
            f"{service}: o healthcheck tem de provar o CONSUMER pela idade do "
            f"heartbeat ({_WORKER_HEARTBEAT}), não só a existência do processo. "
            f"Achei: {test}"
        )
        assert f"test -f {_WORKER_HEARTBEAT}" in test, (
            f"{service}: sem o `test -f`, um arquivo ausente faz o `stat` falhar "
            f"dentro da aritmética do shell e o resultado depende do shell. "
            f"Achei: {test}"
        )


def test_nenhum_healthcheck_sobe_o_cli_do_celery() -> None:
    """Sondar saúde não pode custar um interpretador Python por sondagem.

    ``celery inspect``/``celery status`` importam a aplicação inteira: segundos
    de CPU e ~100 MB por execução, por container, por minuto. Sob pressão de
    memória a sondagem estoura o prazo e deixa processo órfão. Vale para
    qualquer serviço, não só os workers.
    """
    culpados = []
    for service, block in _service_blocks().items():
        test = _healthcheck_test(block)
        if test and re.search(r"\bcelery\b|\bpython3?\b", test):
            culpados.append(f"{service}: {test}")
    assert not culpados, (
        "healthcheck subindo Python/Celery a cada sondagem: " + "; ".join(culpados)
    )


def test_worker_nao_desliga_o_heartbeat_que_o_healthcheck_le() -> None:
    """``--without-heartbeat`` mataria a prova de vida em silêncio.

    O arquivo é gravado pelo passo ``Heart`` do consumer; sem ele o worker
    ficaria ``unhealthy`` para sempre (ou, pior, alguém "consertaria" removendo
    o healthcheck). gossip e mingle podem — e devem — ficar desligados.
    """
    for service in _CELERY_WORKERS:
        text = "\n".join(_service_blocks()[service])
        assert "--without-heartbeat" not in text, (
            f"{service}: --without-heartbeat desliga o heartbeat de liveness"
        )
        assert "--without-gossip" in text and "--without-mingle" in text, (
            f"{service}: gossip/mingle voltaram a ficar ligados"
        )


def test_data_plane_tem_healthcheck_de_heartbeat() -> None:
    """Processor e dispatcher Kafka também provam vida pelo próprio laço.

    O dispatcher Kafka — a ÚNICA via de entrega — não tinha healthcheck nenhum.
    """
    for service, path in _DATAPLANE_HEARTBEATS.items():
        test = _healthcheck_test(_service_blocks()[service])
        assert test is not None, f"{service} está sem healthcheck"
        assert path in test and "stat -c %Y" in test, (
            f"{service}: o healthcheck tem de ler a idade de {path}. Achei: {test}"
        )


def test_servicos_da_app_tem_init_como_pid_1() -> None:
    """Sem init, órfão não é recolhido e sinal não é repassado direito.

    ``init: true`` põe o tini do Docker como PID 1: ele recolhe qualquer
    processo órfão (um ``exec`` de healthcheck que passou do prazo, um filho que
    perdeu o pai) em vez de deixá-lo acumular até o desligamento do host.
    """
    app = set(_CELERY_WORKERS) | set(_DATAPLANE_HEARTBEATS) | {
        "centralops",
        "collector-beat",
        "syslog-receiver",
    }
    sem_init = sorted(
        service
        for service in app
        if "    init: true" not in _service_blocks()[service]
    )
    assert not sem_init, f"serviço(s) da app sem `init: true`: {sem_init}"


def test_healthcheck_do_redis_prova_escrita_e_nao_so_leitura() -> None:
    for service in _REDIS_SERVICES:
        test = _healthcheck_test(_service_blocks()[service])
        assert test is not None, f"{service} está sem healthcheck"
        assert " SET " in test, (
            f"{service}: o healthcheck precisa PROVAR ESCRITA. PING responde PONG "
            f"com o Redis em MISCONF recusando todo write. Achei: {test}"
        )
        assert not re.search(r'"ping"|\bping\b\s*\]', test), (
            f"{service}: voltou a usar PING como prova de saúde. Achei: {test}"
        )
        assert "REDIS_PASSWORD" not in test and " -a " not in test, (
            f"{service}: a senha voltou para a linha de comando do healthcheck — "
            f"ela aparece em todo `ps` do host a cada sondagem. Use REDISCLI_AUTH "
            f"no `environment` do serviço. Achei: {test}"
        )
        assert any(
            line.strip().startswith("- REDISCLI_AUTH=")
            for line in _service_blocks()[service]
        ), f"{service}: sem REDISCLI_AUTH o healthcheck não autentica"


def test_beat_mantem_o_healthcheck_de_heartbeat() -> None:
    """O beat não é worker: a prova dele é o heartbeat do SCHEDULER.

    Guarda contra alguém "uniformizar" os healthchecks e apontar o beat para o
    arquivo dos workers — que o beat nunca grava, deixando-o sempre unhealthy.
    """
    test = _healthcheck_test(_service_blocks()["collector-beat"])
    assert test is not None and "beat-heartbeat" in test, (
        f"o beat perdeu o healthcheck de heartbeat. Achei: {test}"
    )

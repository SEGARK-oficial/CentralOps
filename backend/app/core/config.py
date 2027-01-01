"""Centralised application settings loaded from environment / .env file."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Union

# Importação local apenas no validator para evitar custo de import no módulo global
# (ipaddress é stdlib, mas o import é feito inline para sinalizar intenção).

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_INSECURE_MASTER_KEYS = {
    "change-me-in-production-use-a-32-char-random-key",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── Security ──────────────────────────────────────────────────────
    APP_MASTER_KEY: str
    APP_ENV: str = "production"
    # Versão do app — exportada como ``service.version`` no Resource OTel
    # (correlação/deploy markers no backend de ops). Setar via env no build/CI.
    APP_VERSION: str = "unknown"
    ENABLE_API_DOCS: Optional[bool] = None
    # O default é o nome do PRODUTO, não um placeholder. "Sua Empresa" era texto de
    # rascunho embarcado como padrão: toda instalação que não configurasse a marca
    # exibia literalmente "Sua Empresa" no topo do console e na tela de login. O campo
    # continua existindo para white-label — quem personaliza sobrescreve.
    APP_COMPANY_NAME: str = "CentralOps"
    APP_COMPANY_PORTAL_NAME: str = "Portal de Login"

    # ── Database ──────────────────────────────────────────────────────
    DATABASE_URL: str = "sqlite:///./data/sophos.db"

    @field_validator("DATABASE_URL")
    @classmethod
    def forbid_sqlite_in_production(cls, value: str, info) -> str:
        """Postgres obrigatório em produção (fail-fast no boot).

        SQLite é o default histórico, apropriado só para dev/test. Em produção é
        um anti-pattern: arquivo único, sem concorrência real de escrita
        (``SQLITE_BUSY`` sob workers Celery), e sem o caminho de HA/réplica que
        produção exige (RDS multi-AZ + PgBouncer + réplica). Subir com
        ``APP_ENV=production`` + ``DATABASE_URL`` SQLite é um erro de configuração:
        falhamos aqui, alto e claro, em vez de degradar silenciosamente em runtime.

        ``APP_ENV`` já chega normalizado (lowercase) em ``info.data`` porque
        ``normalize_app_env`` roda antes — o campo ``APP_ENV`` (linha 29) é
        declarado ANTES de ``DATABASE_URL`` e validators Pydantic v2 rodam na
        ordem de declaração dos CAMPOS. Mesmo invariante de
        ``enforce_secure_cookie_in_production``.
        """
        app_env = info.data.get("APP_ENV", "production")
        if app_env == "production" and value.strip().lower().startswith("sqlite"):
            raise ValueError(
                "DATABASE_URL não pode usar SQLite em produção. Configure um "
                "Postgres (ex.: postgresql+psycopg://user:pass@host:5432/centralops) "
                "ou use APP_ENV != production para dev/test."
            )
        return value

    # ── Redis ─────────────────────────────────────────────────────────
    REDIS_URL: Optional[str] = None  # ex: redis://redis:6379/0; vazio = fallback in-memory

    # ── CORS ──────────────────────────────────────────────────────────
    CORS_ORIGINS: Union[List[str], str] = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173"

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: Union[str, List[str]]) -> List[str]:
        if isinstance(value, str):
            return [o.strip() for o in value.split(",") if o.strip()]
        return value

    # ── App session / authentication ─────────────────────────────────
    SESSION_COOKIE_NAME: str = "sophos_session"
    SESSION_TTL_HOURS: int = 12
    SESSION_SECURE_COOKIE: bool = False
    SESSION_SAMESITE: str = "lax"
    AUTH_FAILURE_LIMIT: int = 5
    AUTH_FAILURE_WINDOW_SECONDS: int = 300
    AUTH_LOCKOUT_SECONDS: int = 300
    # ── Verificação de PAT (Argon2id) ──
    # Cada ``argon2.verify`` aloca 64 MiB enquanto dura, e roda em toda request
    # autenticada por PAT (REST e borda do MCP). Sem contenção, N requests
    # simultâneas empilham N × 64 MiB — foi o que matou a API por OOM num
    # container de 1 GiB. Dois freios, ambos POR PROCESSO da API:
    #
    # Quantas operações Argon2 coexistem. Teto de memória ≈ valor × 64 MiB por
    # processo; as demais requests esperam a vez (na thread delas, nunca no
    # event loop). Lido no boot; menor que 1 vira 1.
    PAT_VERIFY_MAX_CONCURRENCY: int = 2
    # Por quanto tempo (s) uma verificação POSITIVA vale em memória, para a
    # request repetida não pagar o Argon2 de novo. O cache NÃO decide validade:
    # a linha do token é relida e revogação/expiração/dono ativo são conferidos
    # a cada request, e o acerto só vale contra o mesmo ``token_hash``. Falha
    # nunca é guardada. 0 desliga o cache (todo request paga o Argon2, ainda sob
    # o limite de concorrência acima).
    PAT_VERIFY_CACHE_TTL_SECONDS: int = 60
    AUDIT_LOG_RETENTION_DAYS: int = 90
    # Dias de contagem diária por integração (``integration_daily_counts``) que o
    # ``prune_all`` mantém. Menor que 90 vira 90.
    INTEGRATION_DAILY_COUNTS_RETENTION_DAYS: int = 120
    OUTBOUND_URL_ALLOWED_HOSTS: str = ""
    OUTBOUND_URL_ALLOWED_CIDRS: str = ""

    # CIDR allowlist de proxies confiáveis para X-Forwarded-For.
    # Em prod com ALB privado: ["10.0.0.0/8"]. Em dev/local: vazio (ignora XFF).
    # JSON-encoded via env var: '["10.0.0.0/8"]' ou string CSV "10.0.0.0/8,172.16.0.0/12".
    TRUSTED_PROXIES_CIDRS: List[str] = []

    @field_validator("TRUSTED_PROXIES_CIDRS", mode="before")
    @classmethod
    def parse_trusted_proxies(cls, value: Any) -> Any:
        """Aceita JSON array ou string CSV de CIDRs."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            # Tenta JSON primeiro
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                pass
            # Fallback: CSV
            return [c.strip() for c in stripped.split(",") if c.strip()]
        return value

    # ── Integration creation limits ──────────────────────────────────
    # Limite máximo de integrações ativas por organização.
    # POST /integrations retorna 400 se org já atingiu este limite.
    MAX_INTEGRATIONS_PER_ORG: int = 100

    # ── Sophos global rate-limits (per tenant) ────────────────────────
    RATE_LIMIT_PER_SECOND: int = 10
    RATE_LIMIT_PER_MINUTE: int = 100
    RATE_LIMIT_PER_HOUR: int = 1000
    RATE_LIMIT_PER_DAY: int = 50000

    # ── XDR Query specific limits ─────────────────────────────────────
    XDR_QUERY_MAX_RUNS_PER_MINUTE: int = 10
    XDR_QUERY_MAX_RUNS_PER_DAY: int = 500

    # ── Concurrency / polling ─────────────────────────────────────────
    MAX_CONCURRENT_CLIENTS: int = 5
    QUERY_POLL_INTERVAL: int = 3  # seconds between status polls
    QUERY_POLL_TIMEOUT: int = 120  # total seconds before timeout
    SEARCH_HISTORY_CSV_RETENTION_DAYS: int = 7

    # ── QueryService federada ─────────────────────────────────────────
    # Teto de fontes por job (sanity do fan-out; um job não vira DoS de worker).
    QUERY_MAX_INTEGRATIONS_PER_JOB: int = 25
    # Cap de bytes do result_json POR fonte.
    # Resultado acima disto é truncado com flag partial — evita inflar o DB.
    QUERY_MAX_RESULT_BYTES: int = 5_000_000
    # Limite default de linhas por fonte quando o dialeto não traz um (passthrough).
    QUERY_DEFAULT_ROW_LIMIT: int = 1000
    # Teto DURO de linhas por query ao lake — anti-OOM: leitura
    # incremental para de ler ao atingir; nunca carrega o parquet/bucket inteiro.
    QUERY_LAKE_MAX_ROWS: int = 10000
    # Teto de bytes POR objeto S3 (anti-OOM): objeto maior é PULADO (logado), e o
    # gzip é descomprimido com este limite (anti gzip-bomb). Um lote de sink é pequeno;
    # 64 MiB é folgado — objeto acima disso é suspeito.
    QUERY_LAKE_MAX_OBJECT_BYTES: int = 64 * 1024 * 1024
    # Teto de objetos listados por partição de data (anti-OOM do plano de METADADOS):
    # a listagem é stream (gerador) e para neste teto — uma partição patológica
    # (sink em runaway) não materializa milhões de keys na memória.
    QUERY_LAKE_MAX_KEYS_PER_PREFIX: int = 100_000
    # ── Quota / detecção ──────────────────────────────────────────────
    # Submissões de query ao vivo por org por minuto (token-bucket Redis; 0 = sem
    # limite). Um tenant noisy não monopoliza os workers de query.
    QUERY_RATE_LIMIT_PER_MIN: int = 60
    # Severidade OCSF default da Detection de scheduled query — NÃO mais fixa em
    # Critical(5); high(4) por default (configurável). 0..6/99 (ver SEVERITY_ID).
    QUERY_DETECTION_DEFAULT_SEVERITY_ID: int = 4
    # Janela de supressão (s): match repetido do mesmo schedule dentro dela só
    # BUMPA count em vez de criar novo alerta (anti-spam).
    QUERY_DETECTION_SUPPRESSION_SECONDS: int = 3600
    # Teto de LINHAS por execução que viram Detection própria + evento 2004
    # próprio quando a query pede ``finding_shape`` per_row/both. Acima disto o
    # excedente é DECLARADO (``rows_over_cap``) no evento-resumo e nos eventos
    # por linha, nunca descartado em silêncio. 200 porque uma hunt que devolve
    # mais do que isso deixou de ser um achado e virou um relatório — e 200
    # Detections por run é o que um analista ainda consegue triar.
    QUERY_FINDING_MAX_ROWS_PER_RUN: int = 200
    # O statement SQL inteiro no ``unmapped`` do evento 1006 (uma hunt real passa
    # de 4 KiB e carrega a lista de IOCs). OFF: o destino recebe ``query_id`` e
    # ``search_result_id`` e chega ao SQL por eles. Ligar é decisão de quem quer
    # o texto no SIEM, e paga o volume.
    QUERY_EVENT_INCLUDE_STATEMENT: bool = False
    # Orçamento em BYTES do ``raw.items`` do evento 1006. Era um corte por
    # contagem (50 linhas), que não protege nada: 50 linhas com cmdline longa
    # passam de OS_MAXSTR e o Wazuh trunca o JSON no meio, em silêncio.
    QUERY_RAW_ITEMS_MAX_BYTES: int = 48 * 1024
    # Teto de regras de correlação por org — toda finalização de job avalia TODAS
    # as regras habilitadas da org (O(regras×eventos)); o cap evita fan-out ilimitado
    # no worker (rejeita criação acima disto + limita a avaliação).
    CORRELATION_MAX_RULES_PER_ORG: int = 200
    # ── Async worker-releasing ────────────────────────────────────────
    # Atraso (s) antes do 1º poll após submeter um run async (vendor leva tempo).
    QUERY_POLL_INITIAL_DELAY: int = 5
    # Atraso (s) entre polls subsequentes (o poll-task re-enfileira com countdown).
    QUERY_POLL_REENQUEUE_DELAY: int = 10
    # Cap de ciclos de poll por job — evita poll infinito se o vendor nunca
    # finaliza. ~180×10s = 30min (cobre a janela do Data Lake). Estourou ⇒ failed.
    QUERY_POLL_MAX_CYCLES: int = 180

    # ── Collector subsystem (Celery + Redis + Wazuh target) ──────────
    # Broker/backend usam DBs separados do cache geral (REDIS_URL = db 0).
    CELERY_BROKER_URL: Optional[str] = None
    CELERY_RESULT_BACKEND: Optional[str] = None
    # Teto de memória por processo-filho do pool prefork, em KiB (pico de RSS).
    # Passou do teto → o filho termina a task em voo e é substituído. O RSS de
    # um filho INCLUI as páginas que ele ainda compartilha com o pai, então a
    # régua não é a memória anônima do filho (~100 MiB medidos) e sim o RSS
    # (150 a 200 MiB num filho saudável). 384 MiB é ~2x isso: folga para uma
    # coleta grande, sem deixar um filho inchado viver por mais 500 tasks.
    # 0 desliga (volta a reciclar só por contagem, worker_max_tasks_per_child).
    CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB: int = 393216
    # RedBeat usa o mesmo Redis do broker por padrão (CELERY_BROKER_URL).
    # Sobrescreva com REDBEAT_REDIS_URL para isolar namespace em Redis separado.
    REDBEAT_REDIS_URL: Optional[str] = None
    # HA do scheduler. Com 2+ réplicas de beat (hot-standby), só
    # o detentor do lock distribuído dispara; os demais assumem em segundos no
    # failover. Timeout do lock: refrescado a cada beat_sync_every (5s), então
    # 60s dá margem confortável sem permitir disparo duplo por slow-GC.
    # INVARIANTE RedBeat: o lock TEM de sobreviver ao maior sleep do Beat
    # (beat_max_loop_interval, fixado em 30s no celery_app) — a lib recomenda
    # lock_timeout = 5 × max_loop_interval. Com 60s de lock e 300s de sleep
    # (default antigo), o próprio lock expirava no meio do sleep: os beats
    # entravam em LockNotOwnedError/crash-loop a cada ~90s e entries de
    # intervalo maior (sophos cases/detections) NUNCA disparavam (jul/2026).
    REDBEAT_LOCK_TIMEOUT: int = 150

    # ── data-plane (ADR-0018) ──
    # O evento viaja SÓ pelo Kafka/Redpanda: coleta e ingestão gravam no tópico
    # raw, o papel ``processor`` transforma e grava no ``deliver``, e o papel
    # ``dispatcher`` entrega ou estaciona. Celery+Redis ficam no control-plane
    # (agenda, OAuth, breaker, rate-limit, observabilidade) e nunca carregam
    # lote de evento (a lane Celery de entrega saiu na Onda 5).
    # Bootstrap do broker (Redpanda self-host, MSK, Redpanda Cloud, Confluent…).
    KAFKA_BOOTSTRAP_SERVERS: str = "localhost:9092"
    # Prefixo de tópico — isola ambientes que compartilham um cluster.
    KAFKA_TOPIC_PREFIX: str = "centralops"
    # Tópico de entrega (sufixado ao prefixo): 1 tópico, N partições, key=dest_id
    # → mesma destinação sempre na mesma partição (ordem + HoL-blocking limitado,
    # sub-shards por destino, ver KAFKA_DELIVER_SHARDS_PER_DEST). Evita o anti-pattern de
    # "1 tópico por destino" (cardinalidade explode com N tenants × M destinos).
    KAFKA_DELIVER_TOPIC: str = "deliver"
    KAFKA_DELIVER_PARTITIONS: int = 8
    KAFKA_DELIVER_REPLICATION: int = 1  # 1 p/ self-host single-node; 3 em prod HA
    # Consumer group do role dispatcher (KEDA escala por lag deste group).
    KAFKA_CONSUMER_GROUP: str = "centralops-dispatcher"
    # Teto de bytes de UM registro produzido. DEVE ser == ao limite do broker
    # (`max.message.bytes` no Kafka / `kafka_batch_max_bytes` no Redpanda) — é a
    # ÚNICA fonte de verdade do tamanho. Se o cliente achar que pode mandar mais que
    # o broker aceita, ele não barra local e o broker rejeita com
    # MessageSizeTooLargeError (era o bug: cliente 8MiB vs broker 1MiB). Default 1MiB
    # = o default do broker (Kafka/Redpanda). O produtor faz split por tamanho p/
    # nunca emitir um registro com 2+ eventos acima disto. Um ÚNICO evento maior que
    # o teto vai p/ a DLQ do destino (error_kind=size) e o ciclo de coleta segue —
    # ver kafka_transport._divert_oversized_to_dlq. A compressão do PRODUTOR não o
    # salva: o aiokafka mede o tamanho ANTES de comprimir. Na coleta (tópico raw) o
    # evento grande vai comprimido dentro do registro, e só o que nem assim couber
    # cai na DLQ (dataplane/raw.py). Para eventos maiores, suba ESTE valor E o
    # limite do broker JUNTOS.
    KAFKA_MAX_REQUEST_BYTES: int = 1024 * 1024  # 1 MiB (== broker max.message.bytes)
    # Compressão do produtor — encolhe o tamanho no fio (evento JSON comprime ~5-10×),
    # a maior alavanca contra MessageSizeTooLarge. "gzip" é zero-dependência (zlib da
    # stdlib); "lz4"/"snappy"/"zstd" são mais rápidos SE a lib estiver instalada;
    # "none" desliga. Aplicado ao data-plane E aos destinos Kafka.
    KAFKA_COMPRESSION_TYPE: str = "gzip"
    # Segurança (managed brokers). Vazio/PLAINTEXT = self-host sem auth.
    KAFKA_SECURITY_PROTOCOL: str = "PLAINTEXT"  # PLAINTEXT|SASL_PLAINTEXT|SASL_SSL
    KAFKA_SASL_MECHANISM: Optional[str] = None  # PLAIN|SCRAM-SHA-256|SCRAM-SHA-512
    KAFKA_SASL_USERNAME: Optional[str] = None
    KAFKA_SASL_PASSWORD: Optional[str] = None
    # TLS do data-plane (SSL / SASL_SSL). O aiokafka RECUSA esses protocolos sem um
    # ``ssl_context``; antes o data-plane não montava nenhum e o caminho de broker
    # gerenciado (MSK, Confluent, Redpanda Cloud) falhava no boot (ADR-0018 Onda 1).
    # ``KAFKA_SSL_CAFILE`` = bundle da CA privada do broker (vazio = CAs do sistema).
    # ``KAFKA_SSL_VERIFY=false`` só para laboratório com certificado self-signed.
    KAFKA_SSL_CAFILE: Optional[str] = None
    KAFKA_SSL_VERIFY: bool = True
    # ``min.insync.replicas`` do tópico de entrega, aplicado na CRIAÇÃO. Vazio =
    # derivado do RF (RF ≥ 3 → 2; RF 2 → 1; RF 1 → não define). Com RF=3 e
    # min.insync=2, um broker pode cair sem parar o ``acks=all`` do produtor.
    KAFKA_DELIVER_MIN_INSYNC_REPLICAS: Optional[int] = None
    # ── Tópico raw (ADR-0018 Onda 2) ──
    # Eventos PUSH (HTTP /api/ingest, syslog) são gravados aqui ANTES do 200: o
    # Kafka é o buffer durável, não mais uma lista Redis. O papel ``processor``
    # consome e roda o pipeline. Retenção = quanto tempo o processamento pode ficar
    # parado sem perder push (24 h por padrão; disco ≈ eps × bytes × retenção ÷
    # compressão). Shards por stream espalham UM stream grande por partições.
    KAFKA_RAW_TOPIC: str = "raw"
    KAFKA_RAW_PARTITIONS: int = 16
    KAFKA_RAW_RETENTION_MS: int = 24 * 3600 * 1000
    # = partições do raw: um stream grande (firewall a 10k eps) ocupa o tópico
    # inteiro, e cada shard vai a uma partição DISTINTA (ADR-0018 Onda 3f). Com 4
    # o stream não passava de 4 processors (e, pelo hash, de ~2).
    KAFKA_RAW_SHARDS_PER_STREAM: int = 16
    KAFKA_PROCESSOR_GROUP: str = "centralops-processor"
    # Registros do raw buscados por vez pelo processor (cada um é um lote de eventos).
    RAW_PROCESSOR_MAX_RECORDS: int = 50
    # Snapshot de configuração do processor (ADR-0018 Onda 3b). Rotas, mapping,
    # regras em voo, política de enriquecimento e mapas de destino ficam em
    # memória por TTL (s) — o Postgres sai do caminho de cada lote. Com o banco
    # fora, a última versão boa vale por até MAX_STALE (s); depois disso o lote
    # espera no Kafka em vez de seguir com configuração velha demais.
    CONFIG_SNAPSHOT_TTL_SECONDS: float = 30.0
    CONFIG_SNAPSHOT_MAX_STALE_SECONDS: float = 900.0
    # Dedupe do processor em memória, por partição do raw (ADR-0018 Onda 3c):
    # substitui a chave Redis por evento. Janela por tempo (s) e por quantidade
    # de ids (~100 B cada). Cobre a borda do cursor re-buscada e a reentrega do
    # Kafka; reiniciar o processor esvazia a janela (at-least-once).
    RAW_DEDUPE_WINDOW_SECONDS: float = 3600.0
    RAW_DEDUPE_WINDOW_MAX_IDS: int = 200_000
    # ── Resiliência do data-plane (hardening pós-review) ──────
    # Consume side: nº máx. de retentativas TRANSITÓRIAS por registro antes de
    # mandar o lote à DLQ e commitar (espelha o max_retries=10 da lane Celery).
    # Sem isto, um destino com falha transitória permanente prende a partição
    # (head-of-line blocking) em loop infinito de seek.
    KAFKA_MAX_DELIVERY_ATTEMPTS: int = 10
    # Producer: timeouts EXPLÍCITOS p/ falhar rápido quando o broker está
    # down/lento (senão aiokafka usa ~40s default e o produce bloqueia o
    # hot-path de coleta por sub-lote). KAFKA_PRODUCE_WAIT_S deve ser > o
    # request_timeout p/ o wait_for interno disparar primeiro.
    KAFKA_REQUEST_TIMEOUT_MS: int = 10000
    KAFKA_METADATA_MAX_AGE_MS: int = 30000
    KAFKA_PRODUCE_WAIT_S: float = 12.0
    # Consumer: folga de max_poll_interval acima do pior caso de dispatch (1 msg
    # = 1 sub-lote, multi-chunk). Evita rebalance espúrio por "consumer morto"
    # durante um dispatch lento. Default 15min cobre max_elapsed_ms × chunks.
    KAFKA_MAX_POLL_INTERVAL_MS: int = 900000
    # Watchdog de laço travado do processor e do dispatcher: se o laço de eventos
    # não girar por este prazo, o processo grava o stack de todas as threads no
    # stderr e sai (o orquestrador religa). No compose, "unhealthy" sozinho não
    # reinicia nada. Só conta laço PARADO; trabalho lento que cede o laço não
    # dispara. Mínimo efetivo: 4× KAFKA_LAG_REFRESH_SECONDS. 0 desliga.
    DATAPLANE_STALL_WATCHDOG_SECONDS: int = 300
    # Grupo de consumo (processor e dispatcher). Medido no gate de carga (ADR-0018
    # Onda 3f): com o default do aiokafka (sessão de 10 s, rebalance = sessão), um
    # soluço do broker sob CPU disputada expulsava os membros do grupo; o commit
    # do lote em voo falhava e outro processo o reprocessava (duplicata de um
    # registro inteiro). 45 s é o default do próprio Kafka desde a 3.0. O
    # rebalance precisa ser MAIOR que a espera pelo lote em voo na revogação
    # (metade dele), senão o membro que drena com correção é quem é expulso.
    # Store-and-forward por destino (ADR-0018 Onda 4a): lote de destino com o
    # disjuntor aberto (ou com transitório esgotado) ESTACIONA neste tópico, em
    # vez de virar linha na DLQ do Postgres, e o drenador o entrega quando o
    # destino volta. Retenção = quanto tempo um destino pode ficar fora sem perda
    # (disco ≈ eps do destino × bytes × retenção ÷ compressão). Cada destino cai
    # sempre na mesma partição; HOLD = quanto uma partição fica pausada antes de
    # tentar de novo (≈ cooldown do disjuntor, que deixa passar uma sonda).
    # Entrega concorrente (ADR-0018 Onda 4b): registros em voo no dispatcher e
    # lotes de UM destino em voo ao mesmo tempo. Lote que espera mais que
    # SLOW_PARK s pela vez no seu destino vai ao estacionamento: é o que limita
    # a quanto um destino lento atrasa os outros (meta do ADR: 5 s). Por TEMPO, e
    # não por tamanho de fila, para que rajada de destino saudável não estacione.
    # Partições do tópico de entrega por destino (Onda 4c): réplicas do
    # dispatcher dividem um destino grande. 1 = uma partição por destino.
    KAFKA_DELIVER_SHARDS_PER_DEST: int = 4
    KAFKA_DISPATCH_MAX_INFLIGHT: int = 32
    KAFKA_DISPATCH_INFLIGHT_PER_DEST: int = 4
    KAFKA_DISPATCH_SLOW_PARK_SECONDS: float = 5.0
    # Destino marcado lento: só estaciona na busca o lote que EXCEDE a
    # concorrência do próprio destino (``KAFKA_DISPATCH_INFLIGHT_PER_DEST``).
    # Antes, a marca mandava TODO lote do destino ao estacionamento pelo HOLD
    # inteiro, e o drenador entrega um lote por partição de cada vez: numa
    # instalação de produção, uma travada local de segundos marcava um destino
    # saudável e desviava o tráfego dele de um caminho de 4 em paralelo para um
    # de 1 — o estacionado crescia sem o destino ter problema nenhum. Com vaga
    # livre no destino o lote segue direto; sem vaga, estaciona na busca como
    # antes (não ocupa vaga do teto global esperando). Destino marcado só usa o
    # caminho direto enquanto sobra metade de ``KAFKA_DISPATCH_MAX_INFLIGHT``.
    # False = tudo estaciona enquanto durar a marca (comportamento anterior).
    KAFKA_DISPATCH_SLOW_PARK_ONLY_EXCESS: bool = True
    KAFKA_PARKED_TOPIC: str = "deliver.parked"
    KAFKA_PARKED_PARTITIONS: int = 32
    KAFKA_PARKED_RETENTION_MS: int = 7 * 24 * 3600 * 1000
    KAFKA_PARKED_GROUP: str = "centralops-parked"
    KAFKA_PARKED_HOLD_SECONDS: float = 30.0
    # Partições do estacionamento drenadas ao mesmo tempo. Um destino lento ou
    # com muito atraso não segura a volta dos outros enquanto houver vaga.
    KAFKA_PARKED_MAX_INFLIGHT: int = 8
    # Dreno de destino que cobra por REQUISIÇÃO: registros do mesmo destino e
    # org saem juntos (até MAX_EVENTS/MAX_BYTES) e até
    # INFLIGHT_PER_PARTITION entregas ficam em voo por partição — ou seja, por
    # destino. Antes, um registro em voo por destino: a 1,6 s por requisição o
    # dreno não passava de ~54 mil registros/dia. Os padrões dos tetos são os do
    # ``delivery.batch`` do destino (500 eventos, 1 MiB). MAX_EVENTS=1 e
    # INFLIGHT_PER_PARTITION=1 voltam ao comportamento anterior. Destino com
    # entrega em ordem ignora os três.
    KAFKA_PARKED_INFLIGHT_PER_PARTITION: int = 4
    KAFKA_PARKED_COALESCE_MAX_EVENTS: int = 500
    KAFKA_PARKED_COALESCE_MAX_BYTES: int = 1024 * 1024
    # Teto de tentativas do DRENADOR para um lote estacionado cuja entrega
    # LEVANTA (desfecho ``retry``). Sem teto, um lote que sempre levanta era
    # re-tentado para sempre e prendia a partição dele — e todo destino que
    # divide essa partição — até a retenção do tópico o apagar em silêncio.
    # Esgotado, o lote vai à DLQ do destino (``error_kind=parked_exhausted``) e o
    # offset avança. Conta só exceção de entrega CONSECUTIVA: destino fora
    # (disjuntor aberto, desfecho ``held``) não conta e ZERA a contagem — esse
    # lote segue esperando no Kafka, nunca vai à DLQ por este teto. Com o HOLD
    # de 30 s, 60 tentativas ≈ 28 min de falha contínua com o disjuntor fechado.
    # 0 = sem teto (comportamento anterior).
    KAFKA_PARKED_MAX_ATTEMPTS: int = 60
    # ── Tamanho dos tópicos do data-plane ──
    # ``segment.bytes``: a retenção só apaga segmento FECHADO. Com o default do
    # broker (128 MiB) e pouco volume, o segmento ativo levava dias para fechar
    # e o tópico guardava muito além da retenção por tempo configurada. 32 MiB
    # faz a retenção valer de perto; nunca sai menor que
    # ``KAFKA_MAX_REQUEST_BYTES``. 0 = não define (default do broker).
    # ``retention.ms`` do tópico de entrega: antes herdava o default do broker
    # (7 d). 48 h é o dobro do que o raw guarda (24 h) — com o dispatcher parado
    # além disso a janela do raw já passou. 0 = não define.
    # ``retention.bytes`` (POR PARTIÇÃO): 0 = não define, vale só o tempo. Fica
    # desligado por padrão de propósito: as janelas prometidas acima (24 h no
    # raw, 7 d no estacionamento) são por TEMPO, e um teto por tamanho apaga
    # registro ainda não consumido quando o volume passa dele, sem sinal nenhum
    # (o consumer volta ao offset mais antigo). Um destino ocupa UMA partição do
    # estacionamento: 128 MiB cobrem 7 d de queda só até ~220 B/s comprimidos.
    # Para instalação pequena de um broker, onde o disco pesa mais que a janela:
    # raw 268435456, deliver 268435456, parked 134217728 — sabendo que a janela
    # passa a ser a menor entre tempo e tamanho.
    KAFKA_RAW_RETENTION_BYTES: int = 0
    KAFKA_RAW_SEGMENT_BYTES: int = 32 * 1024 * 1024
    KAFKA_DELIVER_RETENTION_MS: int = 48 * 3600 * 1000
    KAFKA_DELIVER_RETENTION_BYTES: int = 0
    KAFKA_DELIVER_SEGMENT_BYTES: int = 32 * 1024 * 1024
    KAFKA_PARKED_RETENTION_BYTES: int = 0
    KAFKA_PARKED_SEGMENT_BYTES: int = 32 * 1024 * 1024
    # Tópico que JÁ existe: o ensure-topic aplica ``retention.ms``,
    # ``retention.bytes`` e ``segment.bytes`` acima com IncrementalAlterConfigs
    # (só essas chaves; nunca partições, réplicas ou ``min.insync.replicas``).
    # Antes essas configs só valiam na criação, e mudar a retenção no ambiente
    # não mudava nada num tópico existente. Best-effort: falha vai ao log e não
    # segura o boot. Voltar um valor a 0 NÃO remove o que já foi aplicado
    # (remova no broker). False = o tópico existente fica como está no broker
    # (use quando a retenção é gerida fora, p.ex. por IaC do broker gerenciado).
    KAFKA_TOPIC_CONFIG_RECONCILE: bool = True
    KAFKA_SESSION_TIMEOUT_MS: int = 45000
    KAFKA_HEARTBEAT_INTERVAL_MS: int = 3000
    KAFKA_REBALANCE_TIMEOUT_MS: int = 60000
    # Intervalo do emissor de lag em BACKGROUND (independe de chegada de msg —
    # senão o gauge congela quando a partição zera, o pior momento p/ o SRE).
    KAFKA_LAG_REFRESH_SECONDS: int = 15

    @model_validator(mode="after")
    def _validate_inflight_budget(self) -> "Settings":
        """O TRABALHO MÁXIMO POR EVENTO da classificação em voo é limitado.

        ADR-0015 R1/R8. Os dois tetos isolados não protegem nada: 200 regras de 2
        cláusulas e 4 regras de 100 cláusulas custam o mesmo por evento, e é o
        PRODUTO que entra no laço do hot path — onde ``await claim`` já é o
        gargalo dominante do pipeline (~2-4k EPS por task).

        Reprovar o BOOT, e não logar um aviso, é deliberado: um operador que
        eleva os tetos num ``.env`` degradaria a INGESTÃO de todos os tenants
        daquele worker, e a degradação apareceria como lentidão difusa de
        coleta — sintoma que ninguém liga a uma regra de detecção. Falhar cedo e
        alto é a única forma de esse erro ser barato.
        """
        budget = int(self.INFLIGHT_MAX_RULES_PER_CYCLE) * int(
            self.INFLIGHT_MAX_WHERE_CLAUSES
        )
        if budget > 500:
            raise ValueError(
                "INFLIGHT_MAX_RULES_PER_CYCLE * INFLIGHT_MAX_WHERE_CLAUSES = "
                f"{budget} excede o orçamento de 500 comparações por evento. "
                "Este produto é o trabalho do matcher no hot path; acima disso a "
                "classificação em voo passa a competir com a ingestão. Reduza um "
                "dos dois."
            )
        return self

    @model_validator(mode="after")
    def _validate_kafka_sasl(self) -> "Settings":
        """SASL_* exige um mecanismo SASL — senão o aiokafka tenta conectar sem
        mecanismo e o ``.start()`` do producer/consumer falha no broker gerenciado.
        Falha-rápido no boot em vez de só estourar no connect."""
        proto = (self.KAFKA_SECURITY_PROTOCOL or "").upper()
        if proto.startswith("SASL_") and not (self.KAFKA_SASL_MECHANISM or "").strip():
            raise ValueError(
                "KAFKA_SECURITY_PROTOCOL=%s exige KAFKA_SASL_MECHANISM "
                "(PLAIN|SCRAM-SHA-256|SCRAM-SHA-512)" % self.KAFKA_SECURITY_PROTOCOL
            )
        return self

    # Wazuh destino — via Syslog TCP/TLS (RFC 5424/6587) ou JSONL fallback
    WAZUH_SYSLOG_HOST: Optional[str] = None
    WAZUH_SYSLOG_PORT: int = 6514
    WAZUH_CA_BUNDLE: Optional[str] = None
    WAZUH_DISPATCH_MODE: str = "syslog"  # "syslog" | "jsonl" | "both"
    COLLECTOR_JSONL_DIR: str = "/var/log/centralops/collectors"

    # ── Multi-destino — GA, sempre ativo ──────────────────────────────
    # A saída desacoplada (destinos + fan-out) é o comportamento PADRÃO e
    # incondicional. A lane dedicada do Wazuh foi removida: ``wazuh-default`` é
    # um destino como qualquer outro e
    # entrega pelo data-plane Kafka como os demais. O catch-all é
    # vendor-neutro (``Destination.is_default``); sem fallback, lotes sem rota
    # vão para a DLQ como ``unrouted``. NÃO há mais flag de dormência:
    # ``MULTI_DESTINATION_ENABLED`` foi removida (app pré-lançamento, sem
    # necessidade de back-compat). O roteamento por regra é o modelo ÚNICO
    # sempre-ativo (``ROUTING_ENABLED`` também removida).

    # ── motor de roteamento (GA, sempre ativo) ────────────────────────
    # O roteamento por regra (tabela ``routes``) é o ÚNICO modelo de despacho —
    # sem flag de liga/desliga (app pré-lançamento, sem back-compat; padrão
    # Cribl/Vector: roteamento É o pipeline). Cada evento é avaliado contra as
    # rotas (first-match, ``is_final`` stop vs clone+continue fan-out, ``drop``),
    # com um catch-all garantindo ZERO perda silenciosa: evento sem match →
    # ``wazuh-default`` (byte-idêntico ao histórico). Sem rotas extras → tudo cai
    # no catch-all (comportamento idêntico ao legado). Criar um destino gera
    # automaticamente uma rota ``{} → [destino]`` editável (broadcast por default,
    # visível na UI). NÃO há mais ``ROUTING_ENABLED``.

    # ── lineage por evento (event→destination) ────────────────────────
    # OFF (default): nenhum registro positivo de entrega por (evento, destino).
    # ON: ao despachar com sucesso para um destino (fan-out ou routing),
    # grava em Redis com TTL configurável (lineage RECENTE, NÃO arquivo de
    # compliance permanente — TTL default 7 dias). Gated apenas em
    # LINEAGE_ENABLED (multi-destino é sempre ativo agora). Fail-open: Redis
    # down não derruba entrega.
    LINEAGE_ENABLED: bool = False
    # TTL em segundos das entradas de lineage no Redis (default 7 dias).
    # Aumentar aumenta retenção mas consome mais memória Redis.
    LINEAGE_TTL_S: int = 7 * 24 * 3600  # 7 dias

    # ── redação de PII por rota (governança LGPD) ──
    # Kill-switch global da feature. ON → rotas com pii_redaction mascaram/
    # pseudonimizam/removem campos antes do destino daquela rota (mesma origem
    # íntegra no lago, mascarada no SIEM). FAIL-CLOSED: se uma rota TEM spec e a
    # flag está OFF, _compile_route_row levanta → _load_routes_for_org retém o
    # lote (o ciclo falha e re-tenta), NUNCA entrega cleartext ao destino externo
    # (a flag nunca vira um caminho de vazamento). FAIL-CLOSED também na escrita:
    # spec ruim → 422 no CRUD.
    #
    # DEFAULT INVERTIDO PARA ON (era OFF), mesma razão da ADR-0015 para as flags
    # REDUCTION_*: o portão que importa é o POR-ROTA, não o global. Sem nenhuma
    # rota com spec, ligar isto não muda UM BYTE — ``_compile_route_row`` só
    # entra na lógica quando ``row.pii_redaction`` é truthy. A spec na rota já É
    # o sinal de habilitação; exigir uma segunda flag global criava a mesma
    # classe de falha silenciosa que a ADR-0015 fechou: o operador configurava
    # redação na UI e, em vez de redigir, o tráfego INTEIRO daquela rota era
    # desviado para o default interno, sem nada na tela explicando por quê.
    #
    # Governança de PII é feature CORE de uma plataforma que trata dado de
    # segurança — não um opt-in de ambiente.
    #
    # ATENÇÃO na atualização: instalações que JÁ tenham rota com
    # ``pii_redaction`` != NULL mudam de comportamento — essas rotas param de
    # cair no wazuh-default e passam a ENTREGAR ao destino real, agora redigidas.
    # É o comportamento pretendido, mas audite ``SELECT id, name FROM routes
    # WHERE pii_redaction IS NOT NULL`` antes de subir. A DIREÇÃO fail-closed
    # permanece: só o default mudou, nunca a lógica.
    PII_REDACTION_ENABLED: bool = True

    # ── metering de custo/volume (medição, sem alavanca) ──
    # ON (default): metering é feature CORE — o card de volume/bytes-evitados/%
    # em /flow (Community) e TODAS as alavancas REDUCTION_* dependem dele ("não
    # se reduz sem medir"); default off deixava a redução dormente em toda
    # instalação nova. O custo de hot path que justificava o off foi resolvido
    # por BATCHING (metering.InVolumeAccumulator: 1 flush Redis por ~500
    # eventos/15s em vez de 4 pipelines síncronos POR EVENTO); é fail-open
    # (Redis/OTel indisponível nunca afeta coleta/entrega) e de cardinalidade
    # bounded (buckets por minuto + TTL no observability_store; labels OTel
    # mínimas org+integration). Mede eventos/bytes (lógicos, pré-compressão) que
    # ENTRAM (por source/org) vs SAEM (por destino/org) e expõe em GET
    # /collectors/cost-summary + no catálogo OTel. NENHUMA alavanca de redução
    # (drop/sample/trim) é ativada aqui — só medição; logo nenhum evento é
    # descartado e a pré-condição Route.protect_detection (que gateia o
    # sampling) não se aplica. Custo em US$ é EE (seam ee_hooks.cost_pricer); o
    # core Community expõe só volume + razão adimensional. Opt-out documentado:
    # COST_METERING_ENABLED=false (toda flag REDUCTION_* vira no-op junto).
    COST_METERING_ENABLED: bool = True
    # Sampling estatístico de redução (consistent-hash por event_id). Só reduz se
    # COST_METERING_ENABLED também estiver on (não se reduz sem medir).
    #
    # ADR-0015: default invertido para ON (era OFF). A segurança REAL é o default
    # por-rota — ``Route.sample_percent`` nasce 100 (mantém tudo), então ligar esta
    # flag não descarta um único evento até que alguém configure uma rota
    # explicitamente. Mantê-la OFF criava um SEGUNDO portão cujo efeito prático era
    # confundir: o operador configurava ``sample_percent`` na UI e nada acontecia,
    # sem nenhum sinal do porquê — a mesma classe de falha silenciosa que esta ADR
    # fecha no resto do produto. O fail-safe que importa continua sendo
    # ``REDUCTION_SAMPLE_PROTECT_DETECTION`` + ``Route.protect_detection``.
    REDUCTION_SAMPLE_ENABLED: bool = True
    # Kill-switch GLOBAL do fail-safe de detecção. True
    # (default) = rotas com Route.protect_detection=True NUNCA são amostradas/
    # agregadas, mesmo com sampling/aggregate on. False desliga a proteção
    # globalmente (perigoso; use só com replay de detecção validado). A proteção
    # real é por-rota (a coluna); esta flag é o override de emergência.
    REDUCTION_SAMPLE_PROTECT_DETECTION: bool = True
    # Trimming lossless: quando o raw_reduction (limites de tamanho por-campo)
    # dispara, mede os bytes evitados como bytes_saved{reason=trim}.
    #
    # ADR-0015: default invertido para ON (era OFF), e este é o caso mais claro
    # dos quatro. Esta flag NÃO liga o corte — o trimming por max_bytes/max_items
    # JÁ acontece hoje (back-compat) e continua acontecendo com ela desligada.
    # Ela liga apenas a CONTABILIZAÇÃO. Com OFF, o produto cortava bytes e se
    # recusava a contá-los, deixando os cards Evitado/Redução em zero enquanto a
    # economia era real. Custo do ON: 2 dumps JSON por evento efetivamente
    # trimado (nada nos demais). Não muda um byte do que é entregue.
    REDUCTION_TRIM_ENABLED: bool = True
    # Suppression durável por assinatura (rate-limit Number-to-Allow via Redis
    # INCR+EXPIRE). Só reduz se COST_METERING_ENABLED também estiver on.
    # Fail-OPEN: erro de Redis entrega o evento (supressão é otimização, não
    # correção).
    #
    # ADR-0015: default invertido para ON (era OFF), mesma razão do sampling — o
    # default por-rota já é o no-op (``Route.suppress_allow`` nasce 0 = desligado),
    # então ligar aqui não suprime nada até uma rota ser configurada. E a
    # supressão preserva a 1ª ocorrência por design (pipeline.py), o que a torna
    # segura para detecção single-event.
    REDUCTION_SUPPRESS_ENABLED: bool = True
    # Agregação/rollup log→métrica por destino (a mais coarse; opt-in
    # por-destino via delivery.aggregate.group_by). Default OFF: flush_ms/aggregate são
    # no-op. Só reduz se COST_METERING_ENABLED on. FAIL-OPEN anti-OOM: cardinalidade de
    # grupos acima do teto passa o lote intacto. Nunca agrega
    # detecção (é opt-in por-destino — quem alimenta detecção não recebe aggregate).
    #
    # ADR-0015: PERMANECE OFF, deliberadamente, enquanto sample/suppress/trim foram
    # ligadas. É a única das quatro que destrói FIDELIDADE DE EVENTO: colapsa
    # log→métrica, e o evento individual deixa de existir. Sampling descarta uma
    # fração mas preserva a forma do que sobra; agregação não preserva evento
    # nenhum. Numa plataforma de segurança isso merece continuar sendo uma decisão
    # consciente por ambiente, não um default.
    REDUCTION_AGGREGATE_ENABLED: bool = False

    # ── OTel tracing distribuído (export vendor-neutro) ──
    # OFF (default) + byte-idêntico. ON: instrumenta collect→normalize→dispatch→
    # por-destino com OTel, propagando ``traceparent`` pelo boundary Celery, e
    # exporta via OTLP — o time interno conecta QUALQUER backend (Tempo/Datadog/
    # Jaeger/...). Requer os pacotes opentelemetry-* instalados; se ausentes, o
    # código degrada para no-op (sem tracing, sem quebrar nada).
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "centralops-collector"
    # Endpoint OTLP (ex.: http://otel-collector:4318/v1/traces). Vazio = usa os
    # envs padrão do SDK (OTEL_EXPORTER_OTLP_ENDPOINT).
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    # Superfície B (ops): MÉTRICAS via OTLP-PUSH. Cada filho
    # prefork EMPURRA suas séries de entrega a cada intervalo (default 60s). Isso
    # evita a complexidade do PROMETHEUS_MULTIPROC_DIR e atravessa NAT/egress-only
    # (híbrido SaaS/self-hosted). Vendor-neutro: o mesmo endpoint OTLP do tracing.
    OTEL_METRIC_EXPORT_INTERVAL_MS: int = 60000
    # Janela (minutos) da média móvel de taxa exibida na UI (EPS de fontes/destinos
    # e *_per_min de rotas em /flow e /destinations — Superfície A, store Redis
    # nativo). 5 min = mais "tempo real" (reage rápido a bursts/silêncio) ao custo
    # de mais ruído em volume baixo; 60 min = mais suave porém laggy. Os buckets são
    # por-minuto (TTL 3h), então a janela só muda a LEITURA, não o armazenamento.
    # NÃO afeta o endpoint de saúde de rota (matched_1h, fixo em 1h por contrato).
    OBS_RATE_WINDOW_MINUTES: int = 5
    # Teto de concorrência dos fan-outs por-nó das telas de topologia (/flow,
    # /topology). O trabalho por nó é O(n_integrações)/O(n_rotas), então SEM teto
    # o pico de conexões e de threads escala com o tamanho do deployment: um
    # ambiente com 26 integrações pedia ~52 conexões de um pool de 40 e derrubava
    # a API inteira (o pool é do processo, não do endpoint). Manter bem ABAIXO de
    # pool_size + max_overflow — o custo é latência da tela, não correção.
    FLOW_FANOUT_CONCURRENCY: int = 8
    # Pool do SQLAlchemy. Exposto por env para o operador acompanhar o
    # dimensionamento do Postgres (max_connections) sem rebuild da imagem.
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    # Head-sampling de TRACES (0..1). Default 1.0 (mantém tudo) deixando o
    # tail-sampling no Collector decidir (reter 100% de erro/DLQ, amostrar
    # sucesso). Baixe (ex.: 0.1) para reduzir egress na origem. ParentBased ⇒
    # decisão consistente ao longo do trace inteiro (boundary Celery).
    OTEL_TRACES_SAMPLER_RATIO: float = 1.0
    # Sinal de LOGS OTel (toggle SEPARADO de OTEL_ENABLED — volume alto). ON ⇒
    # faz a ponte do logging Python p/ LogRecord OTel correlacionado por
    # trace_id e exporta via OTLP. Requer OTEL_ENABLED=true também.
    OTEL_LOGS_ENABLED: bool = False
    # Protocolo OTLP: ``http/protobuf`` (vazio = default, porta 4318) ou ``grpc``
    # (porta 4317). Alguns recebedores só falam gRPC — p.ex. o APM collector do
    # proxy Zabbix 8. Os específicos por sinal vencem o global (spec OTLP).
    OTEL_EXPORTER_OTLP_PROTOCOL: str = ""
    OTEL_EXPORTER_OTLP_TRACES_PROTOCOL: str = ""
    OTEL_EXPORTER_OTLP_METRICS_PROTOCOL: str = ""
    OTEL_EXPORTER_OTLP_LOGS_PROTOCOL: str = ""
    # Endpoint POR SINAL — vence o OTEL_EXPORTER_OTLP_ENDPOINT e é usado como veio
    # (URL completa em HTTP, ex.: http://tempo:4318/v1/traces). Permite mandar
    # cada sinal a um backend diferente sem Collector. Vazio = usa o base.
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: str = ""
    OTEL_EXPORTER_OTLP_METRICS_ENDPOINT: str = ""
    OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: str = ""
    # Traces da API HTTP (FastAPI): ingestão push, MCP e console. OFF por default
    # e independente dos workers — volume proporcional ao tráfego da API. Requer
    # OTEL_ENABLED=true e o pacote opentelemetry-instrumentation-fastapi.
    OTEL_API_TRACING_ENABLED: bool = False
    # A API exporta como serviço PRÓPRIO, separado dos workers no mapa de serviços.
    OTEL_API_SERVICE_NAME: str = "centralops-api"
    # Regex (separadas por vírgula) de URLs que NÃO geram trace: probes e assets.
    OTEL_API_EXCLUDED_URLS: str = r"/livez$,/readyz$,/assets/"

    # ── Quarentena — teto do raw_payload ARMAZENADO ───────────────────
    # Limite de bytes do raw_payload gravado em quarantine_events. NÃO é o
    # caminho de saída ao Wazuh (esse não tem teto no CentralOps; o limite
    # real downstream é o OS_MAXSTR=64KiB do Wazuh). Postgres Text/TOAST
    # suporta ~1GB, então este número é higiene de storage/UI, não restrição
    # de DB. Acima do limite, o writer poda campos grandes mantendo JSON
    # VÁLIDO + escalares de topo (inspeção e reprocesso parcial preservados).
    # Default subido de 64 KiB (histórico hardcoded) para 256 KiB.
    QUARANTINE_RAW_MAX_BYTES: int = 256 * 1024  # 256 KiB

    @field_validator("QUARANTINE_RAW_MAX_BYTES")
    @classmethod
    def _validate_quarantine_max_bytes(cls, value: int) -> int:
        # Piso defensivo: abaixo de 4 KiB nem os escalares de topo cabem.
        if value < 4 * 1024:
            raise ValueError("QUARANTINE_RAW_MAX_BYTES deve ser >= 4096 (4 KiB)")
        return value

    # ── Validação OCSF ─────────────────────────────────────────────────────
    # ON (default): o structural gate (tier-1, ~µs, puro-Python) valida identidade,
    # enums, ``time`` e tipos básicos contra o manifest OCSF vendorado, conta o
    # veredito por integração (tela Governança OCSF) e ETIQUETA o envelope. A AÇÃO
    # em evento inválido é da política por-org, com fallback no default global
    # abaixo, que NÃO retém nada. OFF é o kill-switch: hook no-op, nada é medido.
    OCSF_VALIDATION_ENABLED: bool = True
    # Gate estrutural para o que a PRÓPRIA CentralOps produz (1006 da scheduled
    # query, 2004 do achado e da detecção em voo), aplicado em
    # ``_enqueue_dispatch`` — o funil por onde todo produtor interno passa e
    # que o hook do laço de coleta não cobre. Independente de
    # ``OCSF_VALIDATION_ENABLED`` e da política por org, e FAIL-CLOSED: um
    # evento interno estruturalmente inválido é bug do builder, não dado do
    # cliente; descartá-lo com contador e log de erro é mais barato do que
    # entregar ao SIEM um Detection Finding que nenhum consumidor classifica.
    # Custa microssegundos por evento INTERNO (poucos por ciclo); eventos de
    # vendor não passam por aqui.
    OCSF_VALIDATE_INTERNAL_PRODUCERS: bool = True
    # Default GLOBAL de enforcement quando a org não tem linha em
    # ``organization_ocsf_policy``: tag_and_pass | quarantine | fail_closed.
    # Default SEGURO = tag_and_pass (nada é descartado). Validado no boot contra ocsf_policy.ENFORCEMENT_MODES (um teste garante).
    OCSF_DEFAULT_ENFORCEMENT: str = "tag_and_pass"
    # Teto de ESCRITAS de validate-quarentena por ciclo de coleta: sob um
    # mapping regredido (100% inválido) evita amplificação de escrita no DB. Acima do
    # teto os inválidos ainda NÃO são despachados (honra o modo quarantine/fail_closed)
    # e o counter de métrica segue SEM amostragem (fidelidade), mas a escrita é pulada.
    OCSF_QUARANTINE_MAX_PER_RUN: int = 100
    # Teto de ESCRITAS de quarentena por RAZÃO por ciclo, para as razões que não
    # são validate-OCSF (missing_mapping, map, missing_customer_id). ADR-0015,
    # Fase 0: antes só o caminho validate tinha teto; sob uma regressão sistêmica
    # (mapping deletado, customer_id que parou de resolver, vendor mudando schema)
    # TODO evento do ciclo virava escrita no DB — a mesma forma do poison-loop de
    # coletor já vivido em produção. Por RAZÃO e não compartilhado: uma enxurrada
    # de missing_mapping não pode consumir o orçamento e esconder o único erro de
    # map do ciclo. Acima do teto o evento segue NÃO despachado e a métrica
    # ``collector_quarantine_total`` conta com fidelidade total (só a escrita é
    # pulada), e um WARNING é emitido uma vez por razão por ciclo.
    # Invariante coberta por backend/tests/test_adr0015_quarantine_budget.py.
    QUARANTINE_MAX_PER_KIND_PER_RUN: int = 100

    # ── Classificação em voo (ADR-0015, Fase 1) ──────────────────────────
    # Regras single-event avaliadas no hot path, emitindo Detection ANTES de o
    # dado chegar ao SIEM. Cada teto abaixo fecha um modo de falha nomeado, e
    # cada um tem teste de invariante (regra R8 da ADR — este produto já foi
    # mordido 3x por invariante que era só comentário).
    #
    # Teto de regras compiladas por ciclo. 0 = KILL-SWITCH de ambiente (a carga
    # sai cedo, mas conta as regras habilitadas e AVISA no log — senão o
    # diagnóstico viraria "não há regras" quando o operador desligou a feature).
    INFLIGHT_MAX_RULES_PER_CYCLE: int = 50
    # Teto de cláusulas por regra. O produto (regras × cláusulas) é o trabalho
    # máximo por evento e é validado no BOOT — é o número que de fato protege o
    # hot path, não os dois isolados.
    INFLIGHT_MAX_WHERE_CLAUSES: int = 10
    # Teto de chaves de dedup DISTINTAS por regra por ciclo. A variável perigosa
    # é a CARDINALIDADE do group_by_field, não a taxa de match: uma regra que
    # casa 100% dos eventos com group_by=None gera UMA chave. No teto, os matches
    # seguem contados e nenhum evento é descartado — só não há Detection nova.
    #
    # 256, não 50 (W1.5): medido contra 121k eventos reais, ``sophos.siem_event``
    # agrupado por ``endpoint_id`` chega a 192 chaves em ciclos de 200 eventos e
    # estourava o antigo teto em 74% deles — ou seja, a regra mais óbvia do
    # stream de maior volume perdia chaves em silêncio na maioria dos ciclos.
    # 256 cobre o máximo observado com folga e continua limitado por
    # ``INFLIGHT_MAX_DETECTIONS_PER_FLUSH`` por cima. ``CorrelationRule.
    # max_dedup_keys`` sobrepõe por regra: o número certo depende do par
    # (stream, group_by), e só a regra sabe qual é.
    INFLIGHT_MAX_DEDUP_KEYS_PER_RULE_PER_CYCLE: int = 256
    # Janela deslizante em voo (W1.6): ``min_count`` em ``window_seconds`` para
    # regras inflight, com contadores por (regra, group_by) no Redis, escritos
    # só no flush. Teto de 1 h: acima disso a regra pertence ao modo em lote
    # (busca federada), que tem o histórico; e cada chave viva custa 11 GETs
    # por flush. ``MAX_WINDOW_COUNT`` só evita um min_count digitado errado
    # transformar a regra em "nunca dispara".
    INFLIGHT_MAX_WINDOW_SECONDS: int = 3600
    INFLIGHT_MAX_WINDOW_COUNT: int = 10000
    # Truncamento do valor de group_by dentro do dedup_key. É o único teto que
    # protege escrita REAL: o valor vem do evento e entra num índice B-tree
    # (ix_detections_org_dedup).
    INFLIGHT_MAX_GROUP_VALUE_LEN: int = 200
    # A detecção em voo SAI como evento OCSF 2004 (Detection Finding), roteado
    # pelo caminho normal de dispatch. Sem isto a detecção só existe numa tabela
    # que a UI do EE lê, e a pergunta que elimina o produto numa POC — "onde
    # chega o alerta? meu SOC vive no Splunk/Sentinel" — não tem resposta.
    #
    # OFF por default, e isto NÃO é timidez: ligar a emissão numa instalação
    # existente acrescenta eventos ao SIEM do cliente, ou seja, muda o VOLUME e
    # o CUSTO dele sem que ele tenha pedido. ADR-0015 §7 é explícita sobre não
    # inverter default que afeta dado. Quem quer, liga.
    INFLIGHT_EMIT_OCSF_EVENT: bool = False
    # Sequência entre fontes (X1): teto de PERNAS por regra ``rule_type=
    # 'sequence'``. Cada perna é uma regra a mais para o matcher (custo por
    # evento cresce com o número de pernas do conjunto, não com a janela) e
    # um campo a mais no hash de estado por chave de junção. 4 cobre "MFA
    # falhou + processo suspeito + IP novo + EDR" — acima disso a regra
    # deixou de ser uma sequência e virou um relatório.
    INFLIGHT_MAX_LEGS: int = 4
    # ── Ausência de evento (ADR-0016) ──
    # Liga o tique que decide silêncio. Sem regra ``rule_type='absence'`` o
    # único custo é uma consulta indexada por minuto no worker de manutenção.
    ABSENCE_RULES_ENABLED: bool = True
    ABSENCE_TICK_SECONDS: int = 60
    # Prazo máximo de silêncio que uma regra pode vigiar. Teto PRÓPRIO, e não
    # os 3600 s de ``INFLIGHT_MAX_WINDOW_SECONDS``: aquele protege a memória dos
    # buckets da janela deslizante; aqui o estado é UM timestamp por chave, e o
    # caso de uso típico (backup diário) precisa de 26 h.
    ABSENCE_MAX_WINDOW_SECONDS: int = 7 * 24 * 60 * 60
    # Depois de quanto silêncio uma chave DEIXA de ser esperada. Sem isto um
    # cliente que saiu vira alerta eterno. Default por regra = 3 × prazo.
    ABSENCE_MAX_FORGET_SECONDS: int = 30 * 24 * 60 * 60
    # Teto de chaves vigiadas por regra (tamanho do hash no Redis; o tique lê
    # o hash inteiro a cada minuto). 5000 × ~100 B = 0,5 MB por regra.
    ABSENCE_MAX_KEYS_PER_RULE: int = 5000
    # Batimento do observador: se o flush não gravou ``meta.last_cycle`` há
    # mais que isto, o tique NÃO alerta (worker parado, regra fora do teto por
    # ciclo, Redis falhou no flush). Um alerta de ausência sem observador vivo
    # diz que o backup falhou quando foi o coletor que parou.
    ABSENCE_OBSERVER_MAX_AGE_SECONDS: int = 15 * 60
    # Folga somada ao prazo antes de alertar: relógio de worker, latência de
    # coleta, jitter do beat.
    ABSENCE_GRACE_SECONDS: int = 300
    # Teto GLOBAL de Detections novas por tique, compartilhado entre as regras:
    # uma regra de alta cardinalidade que acorde calada inteira não gasta o
    # tique das outras.
    ABSENCE_MAX_ALERTS_PER_TICK: int = 200
    # A chave que volta a aparecer fecha a própria Detection (e emite o 2004 de
    # fechamento com DETECTION_LIFECYCLE_EVENTS). Um silêncio que acabou é um
    # alerta resolvido por definição; quem prefere fechar à mão desliga.
    ABSENCE_AUTO_CLOSE: bool = True
    # A TRIAGEM de uma Detection (open → ack → closed) sai como evento OCSF
    # 2004 de Update/Close pelo roteamento normal, com o mesmo
    # ``finding_info.uid`` (= ``dedup_key``) do achado original. É o que
    # permite a um SOAR fechar o caso que abriu. OFF por default pelo mesmo
    # motivo de ``INFLIGHT_EMIT_OCSF_EVENT``: liga quem quer o volume.
    DETECTION_LIFECYCLE_EVENTS: bool = False
    # Teto de eventos de detecção emitidos por CICLO de coleta. O teto
    # estrutural que já existe (RULES_PER_CYCLE × DEDUP_KEYS_PER_RULE = 2500)
    # é alto demais para servir de proteção: a 1 ciclo/2min seriam 75k eventos
    # de alerta por hora, por integração, entrando na fatura do cliente.
    #
    # Deliberadamente NÃO há validador de boot como o de
    # ``_validate_inflight_budget``: lá o número protege o HOT PATH deste
    # produto (elevá-lo degrada a ingestão de todos os tenants do worker, e
    # falhar o boot é o único jeito de o erro ser barato); aqui o número protege
    # o SIEM do cliente e degrada com GRAÇA — no teto a emissão para, conta em
    # ``collector_inflight_events_not_emitted_total{reason="cycle_cap"}`` e a
    # Detection continua sendo gravada. Derrubar a ingestão inteira por causa
    # desse knob seria trocar um dano pequeno por um grande.
    INFLIGHT_EMIT_MAX_EVENTS_PER_CYCLE: int = 200
    # Teto GLOBAL de Detections gravadas por FLUSH (1 flush por ciclo, por org).
    # Os dois tetos acima limitam POR REGRA e não somam a nada: 50 regras × 50
    # chaves = 2500 chaves pendentes num único flush, e
    # ``DetectionRepository.record`` COMMITA POR CHAVE — em Postgres são 5
    # round-trips por chave (pg_advisory_xact_lock, SELECT da janela de
    # supressão, INSERT/UPDATE, COMMIT, refresh), ou seja até 12.500 round-trips
    # EM SÉRIE dentro do ``finally`` do ciclo de coleta. A 5 ms de RTT isso é
    # ~60 s por ciclo, por org, de trabalho serial que não coleta nada — dentro
    # do ``task_soft_time_limit`` de 12 min, mas com a forma exata do poison-loop
    # já vivido em produção (o ciclo estoura, faz rollback e não coleta).
    #
    # DEGRADAÇÃO DECLARADA, porque descartar em silêncio seria trocar um
    # problema de performance por PERDA DE DETECÇÃO — a mesma classe de erro que
    # ``flush_lost`` acabou de curar. No teto, as chaves excedentes não viram
    # Detection e: (1) a perda é contada em
    # ``collector_inflight_errors_total{reason="flush_cap"}`` com breakdown POR
    # REGRA no observability_store; (2) sai um WARNING 1x por ciclo; (3)
    # ``acc.matches`` fica intacto, então a regra não parece morta; (4) a
    # seleção é ROUND-ROBIN entre as regras — uma regra de alta cardinalidade
    # não consome o orçamento e cala as outras.
    #
    # Por que perder detecção em vez de gravar tudo: o excedente não tem para
    # onde ser adiado. O acumulador morre com o ciclo, os eventos do cliente já
    # foram despachados muito antes e as claims de dedupe fazem o retry
    # descartá-los — um "carry-over" exigiria estado durável, isto é,
    # exatamente as escritas que este teto existe para limitar. Gravar tudo
    # trocaria uma perda LIMITADA de detecção de uma org por uma perda
    # ILIMITADA de COLETA de todos os tenants daquele worker.
    #
    # 500 ≥ ``INFLIGHT_MAX_DEDUP_KEYS_PER_RULE_PER_CYCLE`` (UMA regra pode
    # encher o próprio teto de 256 antes de este morder) e bem abaixo do teto
    # estrutural (50 × 256 = 12.800), então ele de fato morde antes do pior
    # caso em vez de ser decorativo. Não sobe junto com o teto por regra de
    # propósito: o custo que ele contém é SERIAL (``record`` commita por chave,
    # 5 round-trips no Postgres) e não fica mais barato porque uma regra tem
    # mais chaves. As duas invariantes são verificadas em
    # backend/tests/test_adr0015_inflight_flush_cap.py.
    #
    # Sem validador de boot, pelo mesmo critério escrito acima para
    # ``INFLIGHT_EMIT_MAX_EVENTS_PER_CYCLE``: este número degrada com GRAÇA (no
    # teto a coleta segue e só a detecção excedente se perde), e derrubar o boot
    # por causa dele trocaria um dano pequeno por um grande.
    INFLIGHT_MAX_DETECTIONS_PER_FLUSH: int = 500
    # Gate de commit: 422 em ``create_version`` quando o mapping emite OCSF
    # inválido. OFF = permissivo (só grava ``ocsf_validation_stats``, não bloqueia).
    OCSF_MAPPING_GATE_ENABLED: bool = False
    # Versão-alvo do schema OCSF vendorado (global; per-org fica para depois).
    OCSF_VALIDATION_VERSION: str = "1.8.0"

    # ── Enriquecimento em stream (ADR-LOCAL-0002) ──────────────────────────
    # ON por default desde 2026-08. Nasceu OFF, e fazia sentido enquanto a
    # feature não tinha superfície de operação: com a flag desligada nenhum
    # call-site novo roda no laço de coleta e o hot path fica byte-idêntico.
    #
    # O que mudou: existe a página de enriquecimento no console, com editor,
    # catálogo de fontes, publicação e versionamento. Com a flag OFF, o
    # operador monta a política, publica, e NADA acontece. Sem erro, sem aviso,
    # sem contador. É a classe de falha silenciosa que este produto persegue em
    # todo lugar, e estava embutida no próprio default.
    #
    # Ligar não liga enriquecimento nenhum sozinho. Só habilita o subsistema:
    # ``load_policy_for_org`` devolve None quando a org não tem política
    # habilitada, e o applier é curto-circuitado quando a política não tem
    # regra (pipeline.py, ``_enrich_policy is not None and _enrich_policy.rules``).
    #
    # Custo honesto de quem NÃO usa: uma consulta indexada por org por ciclo de
    # coleta, executada via ``to_thread`` (fora do event loop). Não é por
    # evento. Quem quiser zero custo desliga a flag, e o comportamento antigo
    # volta inteiro.
    ENRICHMENT_ENABLED: bool = True
    # Teto de bytes RESIDENTES de UMA tabela, por processo. A conta é a de
    # ``enrich.sizing``, próxima da memória real e a mesma que a API usa ao publicar:
    # 200 mil linhas de quatro campos dão ~102 MB. Estourar RECUSA a carga; nunca
    # descobrir o teto por falta de memória.
    ENRICH_MAX_TABLE_BYTES: int = 128 * 1024 * 1024
    # Teto do conjunto de tabelas por processo, em BYTES (não em número: 6 tabelas de
    # 10 MB e 6 de 200 MB ocupariam "o mesmo" espaço).
    ENRICH_LRU_BYTES: int = 192 * 1024 * 1024
    # Por quanto tempo a última tabela boa ainda serve quando renová-la falha.
    ENRICH_TABLE_MAX_STALE_S: float = 24 * 3600.0
    # Prazo de UMA carga de tabela, com todas as páginas de um feed.
    ENRICH_TABLE_LOAD_TIMEOUT_S: float = 300.0
    # Maior resposta aceita de um provedor ou página de feed, já descomprimida. Uma
    # carga inteira aceita até oito vezes isto.
    ENRICH_HTTP_MAX_BYTES: int = 32 * 1024 * 1024
    # Quanto um lote espera pelo enriquecimento REMOTO, tudo somado (banco, L2,
    # provedor). O que chega no prazo enriquece; o evento sem resposta segue marcado
    # (``on_error``) e a consulta termina em segundo plano, para os próximos.
    ENRICH_REMOTE_BATCH_BUDGET_S: float = 0.3
    # Teto da soma dessa espera num CICLO.
    ENRICH_CYCLE_BUDGET_S: float = 30.0
    # Prazo da CONSULTA ao provedor, contado à parte do lote. Passar dele é falha do
    # provedor e conta no disjuntor; passar só do prazo do lote, não.
    ENRICH_REMOTE_LATE_TIMEOUT_S: float = 30.0
    # Consultas sem terminar ao mesmo tempo, por processo. No teto, a regra falha na
    # hora em vez de enfileirar.
    ENRICH_REMOTE_LATE_MAX_TASKS: int = 32
    # Redis DEDICADO do cache de enriquecimento (L2). VAZIO por default e isso é
    # fail-closed deliberado: sem ele o enriquecimento REMOTO não roda. Cair no
    # REDIS_URL principal colocaria chaves com TTL na instância que roda
    # `--maxmemory 512mb --maxmemory-policy volatile-lru` junto do dedupe — cuja
    # evicção é silenciosa e reaparece como REENTREGA no SIEM. DB lógico não isola
    # memória; a política de eviction é global por instância.
    ENRICH_REDIS_URL: str = ""
    # Prazo de conexão e de resposta do L2. Curto: é esperado de dentro do lote.
    ENRICH_REDIS_TIMEOUT_S: float = 0.25
    ENRICH_L1_MAX_ENTRIES: int = 10_000
    # Quanto o lote espera por chaves que outro worker já está consultando. É uma
    # espera só para todas, e nunca passa do prazo do lote.
    ENRICH_SINGLEFLIGHT_WAIT_MS: int = 300
    # Circuit breaker por (org, fonte) dos enrichers REMOTOS, no Redis L2 —
    # compartilhado entre workers, como o dos destinos. Sem ele, um provedor
    # fora do ar era re-tentado em TODO ciclo (a cada ~2 min) e consumia o
    # orçamento do lote antes de falhar; `_disabled_this_cycle` zera a cada
    # ciclo e não é memória. Abre após N falhas consecutivas na janela; o
    # cooldown DOBRA a cada reabertura até o teto (2 → 4 → … → 32 min) e o
    # meio-aberto deixa UMA sonda passar por cooldown. Falha do Redis é
    # fail-open (enriquecer é observador; o breaker é otimização, não gate).
    ENRICH_BREAKER_FAILURE_THRESHOLD: int = 3
    ENRICH_BREAKER_WINDOW_S: int = 600
    ENRICH_BREAKER_COOLDOWN_S: int = 120
    ENRICH_BREAKER_MAX_COOLDOWN_S: int = 1920
    # Diretório das bases MaxMind (.mmdb) do enricher ``geoip``. A base NÃO vem
    # com o produto (EULA GeoLite2 / GeoIP2 comercial): o operador baixa com a
    # própria conta e monta aqui. A fonte aponta só o NOME do arquivo — um
    # caminho livre na config (escrita por admin de org via API) seria ler
    # qualquer arquivo do worker que o parser mmdb aceitasse.
    ENRICH_GEOIP_DIR: str = "/var/lib/centralops/geoip"

    # ── Receptor syslog nativo (W3.2) — processo próprio, fora da API ──────
    # Porta 0 desliga o listener. TLS só abre com cert+key; CA opcional
    # liga mTLS (só quem apresenta certificado da CA fala com a porta).
    SYSLOG_BIND: str = "0.0.0.0"
    SYSLOG_UDP_PORT: int = 514
    SYSLOG_TCP_PORT: int = 514
    SYSLOG_TLS_PORT: int = 6514
    # Porta publicada no host (compose). Só o 0 importa: desliga o listener também.
    SYSLOG_UDP_HOST_PORT: Optional[int] = None
    SYSLOG_TCP_HOST_PORT: Optional[int] = None
    SYSLOG_TLS_HOST_PORT: Optional[int] = None
    SYSLOG_TLS_CERT: str = ""
    SYSLOG_TLS_KEY: str = ""
    SYSLOG_TLS_CA: str = ""
    # Recarga da tabela de fontes (CIDR → integração) e lote para o Redis.
    SYSLOG_SOURCE_REFRESH_S: int = 15
    SYSLOG_BATCH_MAX: int = 500
    SYSLOG_FLUSH_MS: int = 250
    SYSLOG_MAX_LINE_BYTES: int = 64 * 1024
    # Conexões simultâneas, por porta e por IP de origem. Cada conexão TLS custa ~0,4 MB
    # no pico: 300 cabem nos 512 MB do contêiner; para subir, aumente a memória junto.
    SYSLOG_MAX_CONNECTIONS: int = 300
    SYSLOG_MAX_CONNECTIONS_PER_IP: int = 100
    # Fila em memória: teto do JSON dos eventos (o processo gasta um pouco mais) e de itens.
    SYSLOG_QUEUE_MAX_BYTES: int = 32 * 1024 * 1024
    SYSLOG_QUEUE_MAX_EVENTS: int = 50_000
    # Spool em disco para broker fora ou rajada. Dir vazio ou teto 0 = só memória.
    SYSLOG_SPOOL_DIR: str = "/var/lib/centralops/syslog-spool"
    SYSLOG_SPOOL_MAX_BYTES: int = 1024 * 1024 * 1024
    # SO_RCVBUF do UDP; o kernel limita por net.core.rmem_max. 0 = não mexe.
    SYSLOG_UDP_RCVBUF_BYTES: int = 8 * 1024 * 1024
    # Processos com SO_REUSEPORT; os tetos acima são do conjunto.
    SYSLOG_WORKERS: int = 1

    @field_validator("OCSF_DEFAULT_ENFORCEMENT")
    @classmethod
    def _validate_ocsf_enforcement(cls, value: str) -> str:
        allowed = {"tag_and_pass", "quarantine", "fail_closed"}
        if value not in allowed:
            raise ValueError(
                f"OCSF_DEFAULT_ENFORCEMENT inválido: {value!r} (use um de {sorted(allowed)})"
            )
        return value

    @field_validator("OTEL_TRACES_SAMPLER_RATIO")
    @classmethod
    def _validate_otel_sampler_ratio(cls, value: float) -> float:
        # Fail-fast no boot em vez do clamp silencioso do tracing — config errada
        # (ex.: 2.0, -1) não deve virar 1.0 sem o operador saber.
        if not (0.0 <= value <= 1.0):
            raise ValueError("OTEL_TRACES_SAMPLER_RATIO deve estar em [0.0, 1.0]")
        return value

    # Concurrency por domínio do vendor
    # JSON-encoded via env var: '{"sophos":20,"microsoft_defender":30,"ninjaone":15}'
    DOMAIN_CONCURRENCY_LIMITS: Dict[str, int] = {
        "sophos": 20,
        "microsoft_defender": 30,
        "ninjaone": 15,
    }

    # Rate budget distribuído por (tenant, vendor) — valores derivam dos
    # limites reais que cada vendor documenta + margem de segurança.
    # Ajustes:
    # - sophos: docs mencionam ~500 req/min por client OAuth. 400/min
    #   mantém 20% de buffer; per_second=10 evita burst curto.
    # - microsoft_defender (Graph): throttling global ~15k req/10s por app
    #   + sub-limit por tenant. 600/min é seguro.
    # - ninjaone: docs não publicam limite firme; 300/min é padrão prático.
    RATE_LIMITS_BY_VENDOR: Dict[str, Dict[str, int]] = {
        "sophos": {"per_second": 10, "per_minute": 400, "per_hour": 20000},
        "microsoft_defender": {"per_second": 15, "per_minute": 600, "per_hour": 15000},
        "ninjaone": {"per_second": 5, "per_minute": 300, "per_hour": 5000},
        # vicarius_vrx: 60 consultas/60 s por ORGANIZAÇÃO (customer-portal
        # "api-max-throughput"), somadas entre todos os clientes da chave. 50/min
        # deixa folga para scripts do próprio cliente; os 3 streams dividem a cota.
        "vicarius_vrx": {"per_minute": 50},
    }

    # Coleta: flush de lote para o dispatch
    COLLECTOR_BATCH_SIZE: int = 200
    COLLECTOR_BATCH_FLUSH_SECONDS: int = 5

    # Detecção de drift: fração de eventos amostrados para
    # registrar campos desconhecidos. 0.1 = 1 em cada 10. 0 desliga.
    DRIFT_SAMPLE_RATE: float = 0.1
    # Janela de aprendizado (auto-discovery à la Cribl/Axoflow): os primeiros N
    # eventos de uma combinação NOVA (org, vendor, event_type) vista pelo processo
    # são amostrados a 100%, independentemente de DRIFT_SAMPLE_RATE. Faz um syslog
    # recém-apontado (ex.: FortiGate via edge-collector) aparecer IMEDIATAMENTE no
    # Drift Explorer com o schema completo, em vez de gotejar 1 campo a cada 10
    # eventos. Depois da janela, cai para a amostragem estacionária. 0 desliga o boost.
    DRIFT_LEARNING_EVENTS: int = 200
    # O que a coluna ``sample_value`` do Drift Explorer guarda.
    #
    # "masked" (default): um CLASSIFICADOR DE FORMATO no lugar do valor —
    #   ``<ipv4>``, ``<email>``, ``<uuid>``, ``<timestamp>``, ``<string:12>``.
    #   Preserva o que o autor de mapping precisa (que TIPO de dado é o campo,
    #   para escolher o target OCSF) sem persistir o dado do cliente.
    # "raw": comportamento anterior — valor truncado em 200 chars. Persiste
    #   usuário, host, IP, caminho e o que mais caia num campo não mapeado numa
    #   tabela lida por perfil VIEWER (Permission.DRIFT_READ e MAPPING_READ),
    #   com retenção de 90 dias e ``last_seen`` reescrito a cada ocorrência — ou
    #   seja, campo recorrente nunca expira. Use só com base legal para isso.
    # "none": não persiste amostra nenhuma.
    DRIFT_SAMPLE_VALUE_MODE: str = "masked"

    @field_validator("DRIFT_SAMPLE_VALUE_MODE")
    @classmethod
    def _validate_drift_sample_mode(cls, v: str) -> str:
        allowed = {"masked", "raw", "none"}
        if v not in allowed:
            raise ValueError(f"DRIFT_SAMPLE_VALUE_MODE deve ser um de {sorted(allowed)}")
        return v

    @field_validator("DOMAIN_CONCURRENCY_LIMITS", "RATE_LIMITS_BY_VENDOR", mode="before")
    @classmethod
    def _parse_json_mapping(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip():
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON mapping: {exc}") from exc
        return value

    @field_validator("WAZUH_DISPATCH_MODE")
    @classmethod
    def _validate_dispatch_mode(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"syslog", "jsonl", "both"}:
            raise ValueError("WAZUH_DISPATCH_MODE must be 'syslog', 'jsonl' or 'both'")
        return normalized

    @field_validator("DFIR_IRIS_URL", mode="before")
    @classmethod
    def _validate_iris_url(cls, value):
        """Fail-fast no boot se DFIR_IRIS_URL for malformada (era
        um 503 em runtime). Vazio/None = integração desabilitada (ok)."""
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            return None
        from urllib.parse import urlparse

        parsed = urlparse(s)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                "DFIR_IRIS_URL inválida: precisa de scheme http(s) e host "
                f"(ex.: https://iris.exemplo.com) — recebido: {s!r}"
            )
        return s.rstrip("/")

    # ── Secrets backend ───────────────────────────────────────────────
    # Backend de secrets ativo. Valores aceitos:
    #   "local_fernet"         — default histórico (AES-128 + PBKDF2 local).
    #   "kms_wrapped_fernet"   — envelope encryption via KMS (recomendado prod).
    # Trocar para "kms_wrapped_fernet" requer configurar KMS_LOCAL_STUB_MASTER_KEY_PATH
    # (dev/test) ou uma implementação real de KmsBackend (prod).
    SECRETS_BACKEND: str = "local_fernet"

    # Caminho do arquivo de master key para LocalKmsStubBackend (dev/test apenas).
    # Em produção, esse arquivo não existe — o KMS real (AWS, Vault) fornece a chave.
    KMS_LOCAL_STUB_MASTER_KEY_PATH: str = "/var/lib/centralops/kms-master.key"

    # TTL em segundos do cache in-memory de DEKs desempacotadas.
    # Cache reduz round-trips ao KMS em listagens batch (ex: listar integrações).
    # Valor 0 desabilita o cache completamente.
    KMS_DEK_CACHE_TTL_SECONDS: int = 60

    # Provedor de KMS usado quando SECRETS_BACKEND="kms_wrapped_fernet".
    # Separa o MECANISMO (envelope encryption) do PROVEDOR — novos KMS plugam
    # aqui sem novo SECRETS_BACKEND. Valores:
    #   "local_stub"    — dev/test, master key em arquivo (NÃO usar em prod).
    #   "vault_transit" — HashiCorp Vault Transit (CE-compatível; recomendado prod).
    #   ("aws_kms"      — TODO: boto3 KMS::Encrypt/Decrypt.)
    KMS_PROVIDER: str = "local_stub"

    # ── HashiCorp Vault (Transit engine) — KMS_PROVIDER="vault_transit" ──
    # Transit é open-source: funciona em Vault Community Edition self-hosted.
    VAULT_ADDR: Optional[str] = None
    # Nome da chave Transit (deve existir: `vault write -f transit/keys/<name>`).
    VAULT_TRANSIT_KEY_NAME: str = "centralops"
    # Mount do engine Transit (default `transit`).
    VAULT_TRANSIT_MOUNT: str = "transit"
    # Auth: "token" (estático) ou "approle" (recomendado p/ serviços).
    VAULT_AUTH_METHOD: str = "token"
    VAULT_TOKEN: Optional[str] = None
    VAULT_ROLE_ID: Optional[str] = None
    VAULT_SECRET_ID: Optional[str] = None
    VAULT_APPROLE_MOUNT: str = "approle"
    # Namespace é Vault Enterprise (no-op em CE; forward-compat).
    VAULT_NAMESPACE: Optional[str] = None
    # Validar o cert TLS do Vault (False só p/ dev com self-signed).
    VAULT_VERIFY_TLS: bool = True
    # Timeout (connect+read, s) das chamadas ao Vault — bound do hot-path.
    VAULT_TIMEOUT_SECONDS: float = 5.0

    # ── Logging estruturado / Wazuh forwarding ────────────────────────
    # Habilitar handler de arquivo JSONL para consumo pelo agente Wazuh.
    LOGGING_WAZUH_JSONL_ENABLED: bool = False
    # Caminho do arquivo JSONL; rotation diária, retenção 7 dias.
    LOGGING_WAZUH_JSONL_PATH: str = "/var/log/centralops/app.jsonl"

    # ── Internal service-to-service API ─────────────────────────────
    # Shared secret consumed by /api/internal/* (TenantContext.bind() Level 0).
    # Empty disables the endpoints entirely (returns 503).
    CENTRALOPS_INTERNAL_API_KEY: Optional[str] = None

    # ── Coletores AWS: papel cross-account (AssumeRole) ──────────────
    # O CentralOps assume, na conta do CLIENTE, um papel que confia na identidade
    # AWS do próprio CentralOps. Essa identidade é a salva pela UI (Configuração ›
    # Identidade AWS, tabela ``aws_collector_identity``) e, sem ela, a da cadeia
    # PADRÃO do SDK (env AWS_ACCESS_KEY_ID/…, perfil, instance profile, IRSA).
    # Com identidade salva, este campo é IGNORADO (a tela tem o seu). Ele só existe
    # para o template de onboarding: é o ARN que a trust policy do cliente deve
    # confiar. Vazio ⇒ descoberto por ``sts:GetCallerIdentity`` (sessão de papel
    # assumido vira o ARN do papel). Preencha quando o papel do CentralOps tem
    # PATH (``role/sub/caminho/Nome``), que a STS não devolve.
    AWS_TRUST_PRINCIPAL_ARN: Optional[str] = None

    # ── DFIR-IRIS integration (OPCIONAL) ──────────────────────────────
    # Provisionamento de customers no IRIS é uma integração de borda OPCIONAL
    # (não gateia a entrega de eventos). Vazio = desabilitado.
    DFIR_IRIS_URL: Optional[str] = None
    DFIR_IRIS_API_KEY: Optional[str] = None
    DFIR_IRIS_TLS_SKIP_VERIFY: bool = False

    # ── Sophos Partner Mode — sync policy ───────────────────────────
    # Cron expression for the periodic sync of all active Partner integrations.
    # Empty string disables the periodic sync (manual /sync-tenants still works).
    SOPHOS_PARTNER_SYNC_CRON: str = "0 4 * * *"  # 04:00 UTC daily

    # Auto-seed de tenant-admin no provisionamento partner.
    # OFF (default, fail-safe): materialize_child NÃO cria usuário (postura
    # histórica). ON: ao materializar um tenant APROVADO, semeia 1 admin-de-org
    # ESCOPADO (OrgRoleBinding role=admin/scope=org/inherit=self) como conta
    # PENDENTE (is_active=False, sem senha) — ativação via convite/set-password ou
    # SSO/SCIM JIT é fluxo separado. Idempotente (re-sync não duplica). Nunca
    # concede is_global; nunca seed silencioso (gated por esta flag + tenant aprovado).
    PARTNER_AUTO_SEED_TENANT_ADMIN: bool = False

    # O flag ENVELOPE_USE_IRIS_CUSTOMER_ID foi REMOVIDO. O
    # ``_centralops.customer_id`` do envelope agora é SEMPRE o ``Organization.id``
    # interno — a entrega de eventos não depende mais da identidade do IRIS. O
    # mapeamento Organization → customer id externo (IRIS/SOAR) vive em
    # ``destination_customer_mappings`` e é resolvido só na borda do connector.

    # ── Microsoft Entra ID — OIDC SSO ─────────────────────────────────
    # Login federado backend-driven (confidential client + PKCE). Quando
    # ENTRA_ENABLED=true E tenant/client/secret/redirect preenchidos, a tela
    # de login mostra "Entrar com Microsoft" e o fluxo Authorization Code roda
    # em /api/auth/sso/login → /api/auth/sso/callback. Single-tenant: o token
    # só é aceito se o claim ``tid`` == ENTRA_TENANT_ID.
    ENTRA_ENABLED: bool = False
    ENTRA_TENANT_ID: Optional[str] = None
    ENTRA_CLIENT_ID: Optional[str] = None
    ENTRA_CLIENT_SECRET: Optional[str] = None
    # URL absoluta de callback, idêntica à registrada no App Registration.
    # Ex: https://centralops.exemplo.com/api/auth/sso/callback
    ENTRA_REDIRECT_URI: Optional[str] = None
    # Authority base — troque apenas em clouds soberanas (US Gov / China).
    ENTRA_AUTHORITY: str = "https://login.microsoftonline.com"
    # Scopes OIDC (openid é obrigatório para receber id_token).
    ENTRA_SCOPES: str = "openid profile email"
    # Mapa App Role (claim ``roles``) → papel local. JSON via env:
    # '{"CentralOpsAdmin":"admin","CentralOpsEngineer":"engineer"}'.
    # Sem match, usa ENTRA_DEFAULT_ROLE. Múltiplos roles → o de maior nível.
    ENTRA_ROLE_MAP: Dict[str, str] = {}
    ENTRA_DEFAULT_ROLE: str = "viewer"
    # Concede escopo global (vê todas as orgs) às contas criadas via SSO —
    # caso típico do SOC interno (toda a equipe monitora todos os clientes).
    ENTRA_DEFAULT_IS_GLOBAL: bool = False
    # Just-in-time: cria a conta no 1º login. False = conta deve existir antes
    # (modo "provisioning governa" — SCIM/Graph-sync).
    ENTRA_JIT_PROVISIONING: bool = True
    # Allowlist opcional de domínios de e-mail (defense-in-depth). Vazio =
    # qualquer e-mail do tenant. CSV: "empresa.com,empresa.com.br".
    ENTRA_ALLOWED_EMAIL_DOMAINS: Union[List[str], str] = ""
    # Rótulo do botão de SSO (frontend lê via /api/auth/status).
    ENTRA_BUTTON_LABEL: str = "Entrar com Microsoft"
    # Caminho no frontend para onde redirecionar após login bem-sucedido.
    ENTRA_POST_LOGIN_REDIRECT: str = "/"

    # Cron de 5 campos para o sync periodico de usuarios do Entra via Graph.
    # Vazio = desabilitado (o beat nao registra a entry). Mudar o valor exige
    # restart do processo Beat para ter efeito (comportamento identico ao
    # SOPHOS_PARTNER_SYNC_CRON).
    # Exemplo: "0 */4 * * *" = a cada 4 horas.
    ENTRA_SYNC_CRON: str = ""

    @field_validator("ENTRA_ROLE_MAP", mode="before")
    @classmethod
    def _parse_entra_role_map(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip():
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid ENTRA_ROLE_MAP JSON: {exc}") from exc
        return value

    @field_validator("ENTRA_ALLOWED_EMAIL_DOMAINS", mode="before")
    @classmethod
    def _parse_entra_email_domains(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [d.strip().lower() for d in value.split(",") if d.strip()]
        return value

    # ── Debug ─────────────────────────────────────────────────────────
    DEBUG_REQUESTS: bool = False

    @field_validator("SESSION_SECURE_COOKIE", mode="before")
    @classmethod
    def empty_secure_cookie_means_unset(cls, value: object, info) -> object:
        """String vazia = "não configurado" (seguro em produção), nunca bool_parsing.

        O compose interpola ``SESSION_SECURE_COOKIE=${SESSION_SECURE_COOKIE:-...}``;
        um default vazio (ou operador exportando a var vazia) chegava aqui como ``''``
        e derrubava o BOOT com ``bool_parsing`` — foi o que deixou todos os collectors
        em crash-loop (jul/2026). Vazio vira o default seguro do ambiente: True em
        produção, False fora dela.
        """
        if isinstance(value, str) and not value.strip():
            return info.data.get("APP_ENV", "production") == "production"
        return value

    @field_validator("SESSION_SECURE_COOKIE")
    @classmethod
    def enforce_secure_cookie_in_production(cls, value: bool, info) -> bool:
        """Garante SESSION_SECURE_COOKIE=true em ambiente de produção.

        APP_ENV é normalizado para lowercase pelo validator normalize_app_env,
        que é declarado APÓS este validator na classe. Como validators Pydantic
        v2 rodam na ordem de declaração dos campos (não dos validators), e
        APP_ENV (linha 26) é declarado antes de SESSION_SECURE_COOKIE (linha 51),
        o valor normalizado já está disponível em info.data ao rodar este validator.
        """
        app_env = info.data.get("APP_ENV", "production")
        if app_env == "production" and value is False:
            raise ValueError(
                "SESSION_SECURE_COOKIE deve ser True em produção. "
                "Configure SESSION_SECURE_COOKIE=true no env ou use APP_ENV != production."
            )
        return value

    @field_validator("APP_MASTER_KEY")
    @classmethod
    def validate_master_key(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("APP_MASTER_KEY must be explicitly configured")
        if normalized in _INSECURE_MASTER_KEYS:
            raise ValueError("APP_MASTER_KEY is using an insecure placeholder value")
        if len(normalized) < 32:
            raise ValueError("APP_MASTER_KEY must contain at least 32 characters")
        return normalized

    @field_validator("APP_ENV")
    @classmethod
    def normalize_app_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("APP_ENV must not be empty")
        return normalized

    @property
    def api_docs_enabled(self) -> bool:
        if self.ENABLE_API_DOCS is not None:
            return self.ENABLE_API_DOCS
        return self.APP_ENV != "production"


settings = Settings()

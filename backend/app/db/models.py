from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text as _sa_text,
)
from sqlalchemy.orm import relationship
from sqlalchemy.orm.exc import DetachedInstanceError
from datetime import datetime
from uuid import uuid4

from .database import Base


# ── Multi-integration domain models ──────────────────────────────────

class Organization(Base):
    """A customer/company that can have multiple integrations."""
    __tablename__ = "organizations"
    __table_args__ = (
        UniqueConstraint(
            "external_provider", "external_id",
            name="uq_organization_provider_external",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    slug = Column(String, unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    # Sophos Partner auto-onboarding (kind=partner spawns child Organizations)
    external_provider = Column(String, nullable=True, index=True)  # "sophos"
    external_id = Column(String, nullable=True, index=True)  # Sophos tenant UUID
    auto_managed = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    iris_customer_id = Column(Integer, nullable=True, index=True)
    # External ID do STS que os papéis AWS desta org exigem do CentralOps (trust
    # policy ``sts:ExternalId``). Gerado pelo SERVIDOR na primeira vez que alguém
    # abre o onboarding AWS e IMUTÁVEL depois: se o cliente pudesse escolhê-lo, ou
    # se ele mudasse, um papel feito para uma org poderia ser assumido em nome de
    # outra (confused deputy). Ver ``collectors/auth/aws.py``.
    aws_external_id = Column(String, nullable=True)
    # Pacotes de regras embarcadas já instalados (JSON list, ex.: ["ioc-v1"]).
    # Marcador de "já instalei", não de "as regras existem": apagar uma regra do
    # pacote não a ressuscita no boot — ver ``collectors/inflight/rule_pack``.
    rule_packs_installed = Column(Text, nullable=True)
    partner_integration_id = Column(
        Integer,
        ForeignKey(
            "integrations.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_organizations_partner_integration",
        ),
        nullable=True,
        index=True,
    )

    # ── hierarquia de tenants (árvore) ─────────────────────────
    # Aresta EXPLÍCITA org→org (substitui o 2-hop via partner_integration_id como
    # FONTE da verdade da hierarquia; partner_integration_id segue vivo só p/
    # herança de creds). NULL = raiz sob a plataforma. RESTRICT: não deleta um pai
    # com filhos (reparent/delete primeiro) — invariante anti-órfão.
    parent_organization_id = Column(
        Integer,
        ForeignKey(
            "organizations.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_organizations_parent",
        ),
        nullable=True,
        index=True,
    )
    # root_id denormalizado = raiz da subárvore (= si mesmo p/ raízes). Eixo de
    # subtree-scoping O(1) no caso 1-nível (``WHERE root_id = :r``) e de
    # sharding/residência. SET NULL no delete p/ não auto-bloquear a
    # deleção de uma raiz-folha (que referencia a si mesma). Populado pelo serviço
    # ``db.hierarchy``; NULL é lido como "sou minha própria raiz".
    root_id = Column(
        Integer,
        ForeignKey(
            "organizations.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_organizations_root",
        ),
        nullable=True,
        index=True,
    )
    # Guard de profundidade da árvore (0 = raiz).
    depth = Column(Integer, nullable=False, default=0, server_default=_sa_text("0"))
    # 'customer' (folha, default) | 'reseller' (ramo com filhos). Conceder
    # 'reseller' é privilégio do dono da plataforma, não self-service.
    kind = Column(
        String,
        nullable=False,
        default="customer",
        server_default="customer",
        index=True,
    )

    integrations = relationship(
        "Integration",
        back_populates="organization",
        cascade="all, delete-orphan",
        foreign_keys="Integration.organization_id",
    )
    users = relationship("AppUser", back_populates="organization")
    retention_config = relationship(
        "OrganizationRetentionConfig",
        back_populates="organization",
        uselist=False,
        cascade="all, delete-orphan",
    )
    partner_integration = relationship(
        "Integration",
        foreign_keys=[partner_integration_id],
        post_update=True,
    )
    customer_mappings = relationship(
        "DestinationCustomerMapping",
        back_populates="organization",
        cascade="all, delete-orphan",
    )


# ── tenant-hierarchy tables carved out to the Enterprise package ─────────
# ``OrgClosure`` (org_closure), ``OrgRoleBinding`` (org_role_bindings) and
# ``PartnerProgram`` (partner_programs) are the NUCLEAR multi-tenant/reseller feature.
# Under the open-core split they live ONLY in ``centralops_ee.models`` (on the separate
# ``BaseEE`` MetaData). The Community artifact must NOT ship them — the ``org_closure``
# etc. tables are created by ``centralops_ee.migrate`` on Enterprise deploys. The
# hierarchy COLUMNS on ``Organization`` (parent_organization_id/root_id/depth/kind) stay
# here, inert in Community (FLAT: root=self, depth=0) — see
# ``db.hierarchy.materialize_node``.


class DestinationCustomerMapping(Base):
    """mapeia uma Organization ao seu "customer id" EXTERNO num
    destino/ferramenta de IR/SOAR (IRIS, TheHive, Splunk SOAR, Cortex XSOAR).

    Tira a identidade do IRIS do HOT PATH de entrega: o envelope usa o
    ``Organization.id`` INTERNO; o id externo vive aqui e é resolvido APENAS na
    BORDA do connector daquele destino (não no core do pipeline). Generaliza o
    antigo ``Organization.iris_customer_id`` (agora deprecado) para qualquer
    sistema downstream — "external customer id por destino".

    Unicidade por (organization_id, destination_kind): uma org tem no máximo um
    customer id por sistema externo. ``external_customer_id`` é String para
    cobrir IDs não-inteiros (TheHive/Cortex usam strings; IRIS usa inteiro,
    armazenado como string).
    """

    __tablename__ = "destination_customer_mappings"
    __table_args__ = (
        # Uma org tem no máximo um customer id por sistema externo.
        UniqueConstraint(
            "organization_id",
            "destination_kind",
            name="uq_dest_customer_org_kind",
        ),
        # ...e um customer id externo pertence a no máximo UMA org por destino —
        # torna a resolução inversa (external_id → org) INEQUÍVOCA (sem cruzar
        # tenant por colisão de id).
        UniqueConstraint(
            "destination_kind",
            "external_customer_id",
            name="uq_dest_customer_kind_extid",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # "iris" | "thehive" | "splunk_soar" | "cortex_xsoar" | ...
    destination_kind = Column(String, nullable=False, index=True)
    external_customer_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    organization = relationship("Organization", back_populates="customer_mappings")


class Integration(Base):
    """A connection to a security platform (Sophos, Wazuh, etc.) within an organization."""
    __tablename__ = "integrations"
    __table_args__ = (
        # Uma chave de idempotência vale por organização. Sem chave (NULL) não colide.
        Index(
            "uq_integrations_org_idempotency_key",
            "organization_id", "idempotency_key",
            unique=True,
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String, nullable=False)
    platform = Column(String, nullable=False)  # "sophos" | "wazuh"
    is_active = Column(Boolean, nullable=False, default=True)

    # Hierarchy / Partner mode (Sophos Partner spawns child Integrations)
    # kind: "tenant" (default — single-cred per integration), "partner", "organization"
    kind = Column(String, nullable=False, default="tenant", server_default="tenant", index=True)
    parent_integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # External identity returned by /whoami/v1 (partner_id when kind=partner, tenant_id when kind=tenant)
    external_id = Column(String, nullable=True, index=True)
    id_type = Column(String, nullable=True)  # echo of Sophos /whoami idType
    data_geography = Column(String, nullable=True)  # Sophos field (US, EU, ...)
    # Filtros de COLETA por stream: {"detections": {"min_rule_level": 7}}. JSON string.
    # NULL/vazio = não filtra nada — o default de toda instalação, e o que mantém a
    # atualização byte-idêntica para quem nunca abriu a tela.
    #
    # O vocabulário aceito NÃO vive aqui: cada plugin declara os seus
    # ``CollectionFilterField`` na ``CollectorRegistration``, e a API valida contra
    # essa declaração (fail-closed em chave/valor fora do contrato). Por isso a
    # coluna é opaca ao banco — mesmo contrato do ``cursor`` do CollectionState.
    #
    # POR QUE o filtro é na COLETA e não só no roteamento: o teto por ciclo limita o
    # volume BRUTO puxado, mas o descarte por severidade acontece depois. Medido em
    # jul/2026 num coletor Wazuh: 2.906.255 de backlog, 97,6% descartados pela regra
    # seguinte, cursor 15h atrás crescendo 32min/hora. O teto estava do lado errado do
    # funil. ATENÇÃO: o que é filtrado aqui NUNCA entra na plataforma — não aparece no
    # drift nem na captura ao vivo, e não fica disponível p/ uma rota futura.
    collection_filters = Column(Text, nullable=True)
    last_tenant_sync_at = Column(DateTime, nullable=True)  # only for kind=partner
    tenant_sync_status = Column(String, nullable=True)  # "ok" | "partial" | "error"
    auto_managed = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    # Sophos Partner — política de descoberta de novos tenants. Só relevante
    # quando ``kind in ("partner", "organization")``. ``False`` (default seguro)
    # quer dizer: sync vai gravar tenants novos como ``state='pending'`` e o
    # operador escolhe quais habilitar via UI. ``True`` materializa cada
    # tenant descoberto automaticamente (comportamento legado).
    #
    # ATENÇÃO: usar ``server_default=text("false")`` em vez de literal string
    # ``"false"``. SQLAlchemy passa string-literal como TEXT em SQLite — o
    # storage retorna o literal ``'false'`` (Python truthy!) em vez do
    # boolean coerced. ``text()`` força SQL keyword sem aspas, então o
    # SQLite trata como TRUE/FALSE token e o ORM converte direito.
    auto_approve_new_tenants = Column(
        Boolean, nullable=True, default=False, server_default=_sa_text("false")
    )

    # Sophos-specific fields
    client_id = Column(String, nullable=True)
    client_secret = Column(String, nullable=True)
    region = Column(String, nullable=True)
    # Generic vendor base URL (ex.: NinjaOne ``https://app.ninjarmm.com``). Sophos
    # deriva o host via ``api_host``/``region``; vendors novos declaram ``base_url``
    # nos auth_fields do capability model. ``tenant_id`` (abaixo) também
    # é reutilizado de forma genérica (ex.: Microsoft Defender / Azure tenant).
    base_url = Column(String, nullable=True)
    # Source of truth for the API hostname. When populated, collectors and
    # services use it verbatim (``f"https://{api_host}/..."``) instead of
    # deriving via ``f"api-{region}.central.sophos.com"``. Necessary because
    # Sophos ``/partner/v1/tenants`` returns ``apiHost`` (e.g.
    # ``https://api-eu03.central.sophos.com``) while ``dataRegion`` is a
    # geo code (``EU``/``US``) — deriving from the latter produced
    # ``api-EU.central.sophos.com`` which doesn't exist in DNS.
    api_host = Column(String, nullable=True)
    tenant_id = Column(String, nullable=True)  # legacy — superseded by external_id when kind=tenant
    access_token = Column(String, nullable=True)
    refresh_token = Column(String, nullable=True)
    # config NÃO-secreta de vendor que não cabe em coluna fixa (JSON).
    # Ex.: lake = {layout, prefix, source}. auth_fields não-coluna/não-secret caem
    # aqui no create (antes eram descartados silenciosamente). Nunca guarda segredo.
    config_json = Column(Text, nullable=True)

    # Wazuh-specific fields
    manager_url = Column(String, nullable=True)  # e.g. https://wazuh-manager:55000
    indexer_url = Column(String, nullable=True)  # e.g. https://wazuh-indexer:9200
    manager_api_username = Column(String, nullable=True)  # encrypted
    manager_api_password = Column(String, nullable=True)  # encrypted
    indexer_username = Column(String, nullable=True)  # encrypted
    indexer_password = Column(String, nullable=True)  # encrypted
    # Legacy shared credentials kept temporarily for backward-compatible migration.
    api_username = Column(String, nullable=True)  # encrypted
    api_password = Column(String, nullable=True)  # encrypted
    verify_ssl = Column(Boolean, nullable=True, default=True)
    auth_status = Column(String, nullable=False, default="unknown")
    last_checked_at = Column(DateTime, nullable=True)
    last_successful_check_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)

    # Pausa de COLETA (``integration.pause``). Diferente de ``is_active=False``,
    # que é soft-delete: pausada, a integração continua listada, com credencial,
    # cursor e entradas do Beat intactos — só o ciclo de coleta é pulado na porta
    # (``pipeline._load_cycle_integration``), ANTES de tocar o cursor. Retomar
    # continua exatamente de onde parou. Coluna criada pela revisão Alembic 0002.
    collection_paused = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    collection_paused_at = Column(DateTime, nullable=True)

    # Alcance de rede: "any" ou "public_only" (só endereço da internet pública).
    # Conferido em cada conexão por ``core/network_guard.py``. Revisão Alembic 0003.
    network_scope = Column(String, nullable=False, default="any", server_default="any")

    # ``Idempotency-Key`` do POST que criou a linha. Revisão Alembic 0004.
    idempotency_key = Column(String(255), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    organization = relationship(
        "Organization",
        back_populates="integrations",
        foreign_keys=[organization_id],
    )
    health_checks = relationship("IntegrationHealthCheck", back_populates="integration", cascade="all, delete-orphan")
    # Sem ``cascade="all, delete-orphan"`` em ``search_results`` e
    # ``histories`` — a política de FK é ``SET NULL`` (preservação
    # forense). Cascade ORM removeria as rows antes do DB aplicar a
    # rule, anulando o intent (vide ``docs/runbooks/fk-cascade-policy.md``).
    search_results = relationship("SearchResult", back_populates="integration", foreign_keys="SearchResult.integration_id")
    histories = relationship("History", back_populates="integration")
    parent = relationship(
        "Integration",
        remote_side="Integration.id",
        foreign_keys=[parent_integration_id],
        backref="children",
    )
    # storage de segredo vendor-neutro. ``lazy="selectin"`` carrega
    # os segredos JUNTO da integração — sobrevive a ``db.expunge`` (providers leem
    # creds com a row detached). cascade delete-orphan: apagar a integração apaga
    # os segredos. Vendors legados (sophos/wazuh) ainda usam as colunas.
    credentials = relationship(
        "IntegrationCredential",
        back_populates="integration",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def is_authenticated(self) -> bool:
        if self.auth_status in {"healthy", "degraded"}:
            return True
        # Filha de Partner/Organization NÃO tem credencial própria: o OAuth
        # vive no pai e o provider lê de lá pra servir chamadas do tenant (ver
        # ``IntegrationRepository.create_child``). Ela nasce ``auth_status=
        # "unknown"`` e nada a promove — ``record_auth_state`` não tem
        # chamador e não há health check periódico —, então sem herdar o
        # estado do pai um tenant perfeitamente utilizável se reporta como
        # não-autenticado pra sempre, sumindo das telas que filtram por isto.
        if not self.parent_integration_id:
            return False
        try:
            parent = self.parent
        except DetachedInstanceError:
            # Row destacada da sessão (ex.: providers após ``db.expunge_all()``):
            # sem lazy-load possível, degrada pro estado próprio.
            return False
        return parent is not None and parent.auth_status in {"healthy", "degraded"}

    def _has_active_secret(self, logical_name: str) -> bool:
        """Presence-check de um segredo ATIVO no store ``integration_credentials``.

        Inline (sem importar ``services.integration_secrets``) para não criar o
        ciclo models ↔ services. Lê da relationship ``credentials`` (lazy=selectin),
        então funciona mesmo com a row detached."""
        return any(
            c.logical_name == logical_name and c.revoked_at is None
            for c in (self.credentials or ())
        )

    @property
    def manager_credentials_configured(self) -> bool:
        # deriva do store (corte limpo — sem fallback api_* legado).
        return self._has_active_secret("manager_api_username") and self._has_active_secret("manager_api_password")

    @property
    def indexer_credentials_configured(self) -> bool:
        return self._has_active_secret("indexer_username") and self._has_active_secret("indexer_password")


class IntegrationCredential(Base):
    """Segredo de credencial de integração, vendor-neutro.

    Um segredo LÓGICO por linha (``logical_name`` único por integração):
    ``client_secret``, ``access_token``, ``refresh_token``, ou creds exóticas
    (``aws_secret_access_key``, ``gcp_sa_json``, …). O ciphertext fica em
    ``secret_ref`` (via ``core.crypto.encrypt`` — Vault-aware quando
    ``KMS_PROVIDER=vault_transit``; a master key nunca toca o processo). Espelha o
    lifecycle de credencial de ``Destination`` (``secret_version``/``rotated_at``/
    ``revoked_at``) — habilita rotação/revogação/auditoria por segredo.

    Vendors OAuth genéricos (ninjaone/defender/…) usam esta tabela. Sophos/Wazuh
    seguem nas colunas batizadas (quando o código é reescrito)."""

    __tablename__ = "integration_credentials"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "logical_name", name="uq_integration_credential"
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Nome lógico do segredo (= auth_field.key): "client_secret" | "access_token" | …
    logical_name = Column(String, nullable=False)
    # Ciphertext inline (mesmo formato/backend de Destination.secret_ref).
    secret_ref = Column(String, nullable=False)
    # Versão da master key do KMS (rotação Transit) — opcional, p/ re-encrypt.
    key_version = Column(String, nullable=True)
    # Lifecycle (espelha Destination): incrementa a cada rotate; revoga sem apagar.
    secret_version = Column(Integer, nullable=False, default=1, server_default=_sa_text("1"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    rotated_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)

    integration = relationship("Integration", back_populates="credentials")


class IntegrationDailyCount(Base):
    """Eventos por integração e dia UTC de processamento.

    Somada pelo papel ``processor`` (``collectors/daily_counts.py``), lida por
    ``GET /integrations/daily-counts``. Um dia sem linha não é zero: pode não ter
    sido medido."""

    __tablename__ = "integration_daily_counts"

    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    day = Column(Date, primary_key=True, index=True)
    collected = Column(BigInteger, nullable=False)
    normalized = Column(BigInteger, nullable=False)
    quarantined = Column(BigInteger, nullable=False)
    updated_at = Column(DateTime, nullable=False)


class IntegrationOcsfDailyCount(Base):
    """Veredito da validação OCSF por integração, dia UTC e motivo.

    ``reason`` é o enum fechado ``validator.OCSF_REASONS`` (``ok`` = válido), então
    são poucas linhas por integração e dia. Gravada por ``collectors/daily_counts.py``
    e lida por ``GET /ocsf/compliance``. Independe do modo de enforcement: é a única
    medida de inválidos em ``tag_and_pass`` e ``fail_closed``."""

    __tablename__ = "integration_ocsf_daily_counts"

    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    day = Column(Date, primary_key=True, index=True)
    reason = Column(String(32), primary_key=True)
    events = Column(BigInteger, nullable=False)


class CollectionState(Base):
    """Cursor/checkpoint por (integration, stream) para coleta incremental.

    Fonte da verdade persistente do estado da coleta. Redis guarda o hot
    path (``collection:cursor:{integration_id}:{stream}``) para leitura de
    baixa latência; esta tabela garante retomada idempotente após restart
    do Redis ou do próprio worker (RF02, RNF01).
    """

    __tablename__ = "collection_state"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "stream", name="uq_collection_state_int_stream"
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # "alerts" | "detections" | "incidents" | "activities" — semântica do
    # cursor é opaca ao banco; cada collector interpreta.
    stream = Column(String, nullable=False)
    cursor = Column(Text, nullable=True)  # JSON string
    # Instante do FORNECEDOR até onde o cursor consumiu, extraído pelo próprio
    # coletor (``BaseCollector.watermark_at``) — o cursor em si é opaco ao core.
    # É o que permite medir o atraso REAL: ``agora − watermark_at``.
    #
    # Não confunda com ``last_success_at``, que é ``agora`` a cada ciclo que
    # termina sem erro — inclusive quando o ciclo processou o dia ANTERIOR. Foi
    # essa confusão que deixou um coletor 15h atrasado reportando ``lag_seconds:
    # 0`` e status ``healthy`` por semanas (incidente jul/2026).
    watermark_at = Column(DateTime, nullable=True)
    # O último ciclo terminou por bater o teto de páginas ⇒ SOBROU backlog.
    # Sozinho, watermark atrasado não prova nada: um stream sem eventos mantém o
    # watermark legitimamente parado (ver test_empty_window_keeps_watermark_parked).
    # É a COMBINAÇÃO watermark atrasado + teto atingido que caracteriza backlog.
    last_run_capped = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    last_success_at = Column(DateTime, nullable=True)
    last_attempt_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    consecutive_failures = Column(Integer, nullable=False, default=0)
    events_collected_total = Column(Integer, nullable=False, default=0)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


class IntegrationHealthCheck(Base):
    """Periodic health/status snapshot for an integration."""
    __tablename__ = "integration_health_checks"

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String, nullable=False)  # "healthy" | "degraded" | "error" | "unknown"
    details = Column(Text, nullable=True)  # JSON with provider-specific info
    checked_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    integration = relationship("Integration", back_populates="health_checks")


class IntegrationTenantSelection(Base):
    """Estado de seleção de cada tenant descoberto sob um Partner/Organization Sophos.

    Roda 1:1 com cada tenant retornado em ``GET /partner/v1/tenants``. O sync
    materializa apenas children cujo ``state='approved'``. Estados:

      * ``pending``  — descoberto mas ainda não aprovado pelo operador.
      * ``approved`` — child Integration deve existir/permanecer ativo.
      * ``excluded`` — operador escolheu não monitorar; child fica
        ``is_active=False`` (soft-delete) preservando histórico.
      * ``detached`` — a organização do tenant passou a ser autogerida: a
        integração deixou de ser filha do parceiro e usa chave própria. O sync
        nunca re-materializa nem desativa; só o vincular devolve a ``approved``.

    Snapshots (``name_snapshot``, ``region_snapshot``, ``api_host_snapshot``,
    ``data_geography_snapshot``) servem pra UI exibir o tenant mesmo quando
    o último sync é antigo, sem refazer chamada ao Sophos. ``last_seen_at``
    indica a última vez que o tenant apareceu no payload do partner — quando
    fica defasado e o tenant não está mais no payload, a UI mostra ``stale``.
    """

    __tablename__ = "integration_tenant_selections"
    __table_args__ = (
        UniqueConstraint(
            "parent_integration_id", "external_id",
            name="uq_tenant_selection_parent_external",
        ),
        Index(
            "ix_tenant_selection_parent_state",
            "parent_integration_id", "state",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    parent_integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    external_id = Column(String, nullable=False)  # UUID Sophos do tenant
    state = Column(String, nullable=False)  # 'pending' | 'approved' | 'excluded' | 'detached'

    decided_by_user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    decided_at = Column(DateTime, nullable=True)

    # Snapshots do último sync — UI exibe sem refetch ao Sophos.
    name_snapshot = Column(String, nullable=True)
    region_snapshot = Column(String, nullable=True)
    data_geography_snapshot = Column(String, nullable=True)
    api_host_snapshot = Column(String, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


class AppUser(Base):
    __tablename__ = "app_users"
    __table_args__ = (
        # Garante 1 conta por sujeito de IdP externo (o ``oid``/``sub`` do
        # Entra). Contas locais têm ``external_subject=NULL`` e múltiplos NULL
        # não conflitam (Postgres e SQLite), então N contas locais convivem.
        UniqueConstraint(
            "auth_provider", "external_subject",
            name="uq_app_users_provider_subject",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String, unique=True, nullable=False, index=True, default=lambda: str(uuid4()))
    username = Column(String, unique=True, nullable=False, index=True)
    # E-mail corporativo. Nullable porque contas locais legadas não têm; passa
    # a ser o identificador casado com o claim do IdP (OIDC/SCIM).
    email = Column(String, nullable=True, unique=True, index=True)
    display_name = Column(String, nullable=True)
    # Origem da identidade: "local" (senha) ou "entra" (federado).
    auth_provider = Column(String, nullable=False, default="local", server_default="local")
    # Subject imutável no IdP externo (Entra ``oid``/``sub``). NULL p/ locais.
    external_subject = Column(String, nullable=True, index=True)
    # Nullable: contas federadas (auth_provider != "local") não têm senha.
    password_hash = Column(String, nullable=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    role = Column(String, nullable=False, default="user")
    # Escopo global de leitura: quando True, o usuário enxerga TODAS as
    # organizations com as permissões da sua role (analista de SOC interno),
    # sem ser admin. Ver core/tenant.has_global_scope.
    is_global = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    is_active = Column(Boolean, nullable=False, default=True)
    # Preferência de idioma da UI: "pt"/"en"/"es". NULL = seguir
    # o Accept-Language do navegador. Sincronizada pelo seletor de idioma do SPA.
    locale = Column(String, nullable=True)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    sessions = relationship("UserSession", back_populates="user", cascade="all, delete-orphan")
    organization = relationship("Organization", back_populates="users")
    histories = relationship("History", back_populates="user")
    audit_logs = relationship("AuditLog", back_populates="user")
    search_results = relationship("SearchResult", back_populates="user")
    api_tokens = relationship(
        "ApiToken",
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="ApiToken.user_id",
    )


class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash = Column(String, unique=True, nullable=False, index=True)
    user_agent = Column(String, nullable=True)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("AppUser", back_populates="sessions")


class OidcAuthState(Base):
    """Estado efêmero do fluxo OIDC (state/nonce/PKCE) entre /sso/login e
    /sso/callback. Uso único, TTL curto; consumido no callback e limpo por
    housekeeping. Ver core/oidc.py e routers/sso.py."""

    __tablename__ = "oidc_auth_states"

    id = Column(Integer, primary_key=True, index=True)
    state = Column(String, unique=True, nullable=False, index=True)
    nonce = Column(String, nullable=False)
    code_verifier = Column(String, nullable=False)
    redirect_to = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)


class IdentityConfig(Base):
    """Singleton (id=1) de configuração de identidade/SSO operada pela UI.

    Mesmo padrão de ``CollectorConfig``: o ``.env`` (ENTRA_*) é só seed da
    primeira subida; depois o admin edita pela UI (/config → Identidade & SSO)
    e o backend lê via ``core.identity_config``. O ``client_secret`` é
    armazenado **cifrado** (``core.crypto.encrypt``) e nunca devolvido em claro.
    """

    __tablename__ = "identity_config"

    id = Column(Integer, primary_key=True)

    # ── Microsoft Entra — OIDC ──────────────────────────────────────
    entra_enabled = Column(Boolean, nullable=False, default=False)
    entra_tenant_id = Column(String, nullable=True)
    entra_client_id = Column(String, nullable=True)
    entra_client_secret = Column(String, nullable=True)  # cifrado (enc::...)
    entra_redirect_uri = Column(String, nullable=True)
    entra_authority = Column(
        String, nullable=False, default="https://login.microsoftonline.com"
    )
    entra_scopes = Column(String, nullable=False, default="openid profile email")
    # JSON serializado (compat SQLite/Postgres).
    entra_role_map = Column(Text, nullable=False, default="{}")
    entra_default_role = Column(String, nullable=False, default="viewer")
    entra_default_is_global = Column(Boolean, nullable=False, default=False)
    entra_jit_provisioning = Column(Boolean, nullable=False, default=True)
    entra_allowed_email_domains = Column(Text, nullable=False, default="[]")  # JSON list
    entra_button_label = Column(
        String, nullable=False, default="Entrar com Microsoft"
    )
    entra_post_login_redirect = Column(String, nullable=False, default="/")

    # ── Graph-sync de usuarios ────────────────────────────────
    # Toggle de sync periodico via Graph. Falso por padrao (opt-in).
    entra_sync_enabled = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    # Quando True, desativa contas que saem do App Registration.
    entra_sync_deprovision = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))
    # Timestamp e status do ultimo sync. Nulos ate o primeiro sync.
    entra_last_sync_at = Column(DateTime, nullable=True)
    entra_last_sync_status = Column(String, nullable=True)   # 'ok'|'error'|'running'|'never'
    entra_last_sync_summary = Column(Text, nullable=True)    # JSON serializado do dict de resultado

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class McpConfig(Base):
    """Singleton (id=1) do servidor MCP embutido (``/api/mcp``), operado pela UI.

    Mesmo padrão de ``IdentityConfig``: por-DEPLOY (não por-org). Desligado por
    padrão — o admin liga em /config → Assistentes (MCP). Não há seed por env:
    a decisão de expor uma superfície de automação é do operador, na tela.

    ``response_mode``: ``json`` (Streamable HTTP com ``application/json``,
    padrão) ou ``sse`` (``text/event-stream``).
    """

    __tablename__ = "mcp_config"

    id = Column(Integer, primary_key=True)
    enabled = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    response_mode = Column(String, nullable=False, default="json", server_default=_sa_text("'json'"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class AwsCollectorIdentity(Base):
    """Singleton (id=1): a identidade AWS PRÓPRIA do CentralOps, operada pela UI.

    É quem chama ``sts:AssumeRole`` nos papéis só-leitura que os clientes criam
    nas contas deles (modo papel + External ID, inclusive as contas filhas do
    modo AWS Organization). Por-DEPLOY, não por-org: todas as trust policies dos
    clientes confiam neste mesmo principal.

    Sem linha ⇒ vale a cadeia padrão do SDK no ambiente do servidor (variáveis
    ``AWS_*``, perfil, instance profile, IRSA), como antes. A
    ``secret_access_key`` é guardada **cifrada** (``core.crypto.encrypt``) e nunca
    volta em claro pela API.

    ``verified_*`` é o resultado do ``sts:GetCallerIdentity`` feito ao salvar: o
    ARN em que os clientes devem confiar sai daqui, sem rede a cada leitura.
    """

    __tablename__ = "aws_collector_identity"

    id = Column(Integer, primary_key=True)
    access_key_id = Column(String, nullable=False)
    secret_access_key = Column(String, nullable=False)  # cifrado (enc::...)
    #: ARN exibido aos clientes quando difere do que a STS devolve (papel com
    #: path, por exemplo). Vazio ⇒ ``verified_arn``.
    principal_arn_override = Column(String, nullable=True)
    verified_arn = Column(String, nullable=True)
    verified_account_id = Column(String, nullable=True)
    verified_at = Column(DateTime, nullable=True)
    #: Última verificação (ao salvar ou pelo botão "Testar"): instante, resultado
    #: e mensagem segura (sem segredo), para a tela distinguir "nunca testada" de
    #: "falhou" de "ok".
    last_check_at = Column(DateTime, nullable=True)
    last_check_ok = Column(Boolean, nullable=True)
    last_check_detail = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class LicenseConfig(Base):
    """Singleton (id=1) da licença Enterprise ATIVADA pela UI.

    O token assinado (EdDSA) é persistido **cifrado** (``core.crypto.encrypt``) e é a
    FONTE DA VERDADE lida pelo resolver de edição (``core.edition`` → DB-first, com
    fallback p/ env/arquivo). Por-DEPLOY (não por-org), mesmo padrão de
    ``IdentityConfig``. A chave PRIVADA nunca vive aqui — só o keyring público verifica.
    """

    __tablename__ = "license_config"

    id = Column(Integer, primary_key=True)
    # Token JWT assinado, cifrado em repouso (enc::... / kmsenc::...). NULL = sem licença.
    license_token = Column(Text, nullable=True)
    activated_by = Column(String, nullable=True)   # admin que ativou (e-mail/username)
    activated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class History(Base):
    __tablename__ = "history"

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    operation = Column(String, nullable=False)
    endpoint = Column(String, nullable=False)
    payload = Column(Text)
    response_summary = Column(Text)
    timestamp = Column(DateTime, default=datetime.utcnow)

    integration = relationship("Integration", back_populates="histories")
    user = relationship("AppUser", back_populates="histories")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    username = Column(String, nullable=True)
    user_role = Column(String, nullable=True)
    #: Org do ATOR no momento da ação. Sem esta coluna não existe como
    #: escopar a trilha por tenant, e num MSSP o admin de um cliente enxergava
    #: a atividade administrativa de todos os outros: quem entrou, de qual IP,
    #: em qual endpoint. É reconhecimento de graça sobre a base inteira.
    #:
    #: NULL tem dois significados legítimos e ambos são tratados como "não é
    #: de nenhum tenant": ação de usuário global (admin de plataforma) e linha
    #: gravada ANTES desta coluna existir. A leitura escopada esconde os dois,
    #: que é a escolha fail-closed. Ver ``AuditLogRepository.list``.
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    action = Column(String, nullable=False)
    endpoint = Column(String, nullable=False)
    method = Column(String, nullable=True)
    status_code = Column(Integer, nullable=True)
    ip_address = Column(String, nullable=True)
    user_agent = Column(Text, nullable=True)
    request_payload = Column(Text, nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("AppUser", back_populates="audit_logs")


class SearchResult(Base):
    __tablename__ = "search_results"

    id = Column(Integer, primary_key=True, index=True)
    search_id = Column(String, unique=True, nullable=False)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    schedule_id = Column(
        Integer,
        ForeignKey("scheduled_queries.id", ondelete="SET NULL"),
        nullable=True,
    )
    platform = Column(String, nullable=True)  # "sophos" | "wazuh"
    statement = Column(Text, nullable=False)
    table = Column(String, nullable=False)
    from_ts = Column(String, nullable=False)
    to_ts = Column(String, nullable=False)
    status = Column(String, nullable=False)
    result_json = Column(Text)
    engine = Column(String, nullable=False, default="query")
    language = Column(String, nullable=False, default="sql")
    error_message = Column(Text, nullable=True)
    result_count = Column(Integer, nullable=True)
    # index=True: retenção por data faz DELETE WHERE created_at < cutoff. O índice
    # nomeia ``ix_search_results_created_at``
    # — o MESMO que a migração lightweight cria em DBs existentes (consistência
    # model↔schema; guarda ``test_autogenerate_is_clean``).
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    # Versão do mapping OCSF aplicado ao resultado (anti-drift; populada de
    # ``QueryCapability.ocsf_mapping_version`` no writer).
    ocsf_mapping_version = Column(String, nullable=True)
    # org_id fail-closed: toda linha de resultado carrega a org
    # (derivada da integração no insert). nullable p/ linhas legadas.
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # Liga a linha (por-fonte) ao ``QueryJob`` federado pai.
    query_job_id = Column(
        Integer,
        ForeignKey("query_jobs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    integration = relationship("Integration", back_populates="search_results", foreign_keys=[integration_id])
    user = relationship("AppUser", back_populates="search_results")
    query_job = relationship("QueryJob", back_populates="results")


class QueryJob(Base):
    """Job store durável de uma query federada ao vivo.

    Pai de N ``SearchResult`` (1 por fonte consultada). Submete-se via
    ``POST /query-jobs`` (retorna ``job_id`` e LIBERA o request) e poll-a via
    ``GET /query-jobs/{job_id}`` — o trabalho roda num worker da fila DEDICADA
    ``collect.query`` (nunca na ``collect.bulk`` da ingestão).

    ``organization_id`` é fail-closed: todo job carrega a org; o
    fan-out nunca cruza tenant. Estado: ``submitted`` → ``running`` →
    ``finished`` | ``partial`` | ``failed``."""

    __tablename__ = "query_jobs"

    id = Column(Integer, primary_key=True, index=True)
    # uuid público opaco (o que vaza na URL/poll — não o PK sequencial).
    job_id = Column(String, unique=True, nullable=False, index=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    dialect = Column(String, nullable=False)            # ex.: "opensearch_dsl"
    statement = Column(Text, nullable=False)            # nativo executado (pós-tradução)
    # forma do statement submetido (passthrough|sigma) + o original
    # ANTES da tradução central (provenance/debug de hunts ad-hoc Sigma; o nativo
    # executado fica em ``statement``). nullable p/ rows legadas.
    spec_kind = Column(String, nullable=True, default="passthrough")
    original_statement = Column(Text, nullable=True)
    from_ts = Column(String, nullable=False)
    to_ts = Column(String, nullable=False)
    # JSON list dos integration_id alvo (fan-out). Mesmo org (validado no submit).
    integration_ids = Column(Text, nullable=False)
    allow_partial_results = Column(Boolean, nullable=False, default=False)
    # Job submetido pelo AGENDAMENTO de uma regra de correlação em lote
    # (``CorrelationRule.schedule_*``): o finish avalia SÓ essa regra, não
    # todas as da org — a busca é dela, com o statement e a janela dela. NULL
    # = job humano/ad-hoc, avaliado por todas as regras como sempre.
    correlation_rule_id = Column(
        Integer, ForeignKey("correlation_rules.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    status = Column(String, nullable=False, default="submitted")
    total_results = Column(Integer, nullable=False, default=0)
    # JSON {integration_id: {status, count, error, partial}} — facets por fonte.
    per_source = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    finished_at = Column(DateTime, nullable=True)

    results = relationship(
        "SearchResult", back_populates="query_job", foreign_keys="SearchResult.query_job_id"
    )


class Detection(Base):
    """Alerta de detecção de 1ª classe.

    Substitui o alerta best-effort syslog Critical FIXO de scheduled query por um
    registro DURÁVEL, org-scoped (fail-closed), com severidade
    configurável (não mais fixa em Critical) e dedup por janela de supressão.
    Populado por ambos os caminhos: ``scheduled_query`` e ``correlation``.

    Dedup LÓGICO por ``(organization_id, dedup_key)``: um match repetido DENTRO da
    ``suppression_window_seconds`` BUMPA ``count``+``last_seen`` em vez de criar um
    novo alerta (anti-spam). Sem UniqueConstraint — após a janela, um novo alerta é
    legítimo."""

    __tablename__ = "detections"

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    # "scheduled_query" | "live_query" | "correlation" | "inflight"
    # ``inflight`` (ADR-0015 Fase 1) = classificação single-event no pipeline de
    # ingestão, emitida ANTES de o dado chegar ao SIEM. Difere de ``correlation``
    # (multi-evento, ao final de uma busca federada) na origem e na latência.
    source = Column(String, nullable=False)
    source_query_id = Column(
        Integer, ForeignKey("predefined_queries.id", ondelete="SET NULL"), nullable=True
    )
    integration_id = Column(
        Integer, ForeignKey("integrations.id", ondelete="SET NULL"), nullable=True
    )
    dialect = Column(String, nullable=True)
    rule_id = Column(String, nullable=True)
    rule_name = Column(String, nullable=True)
    # OCSF severity_id (0..6/99). Default high (4) — configurável, NÃO fixo em
    # Critical (5) como era o alerta legado (severidade derivada de regra).
    severity_id = Column(Integer, nullable=False, default=4)
    status = Column(String, nullable=False, default="open")  # open | ack | closed
    dedup_key = Column(String, nullable=False)
    suppression_window_seconds = Column(Integer, nullable=False, default=3600)
    first_seen = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen = Column(DateTime, default=datetime.utcnow, nullable=False)
    count = Column(Integer, nullable=False, default=1)
    # Link ao evento normalizado / SearchResult que originou a detecção.
    search_result_id = Column(
        Integer, ForeignKey("search_results.id", ondelete="SET NULL"), nullable=True
    )
    ocsf_ref = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_detections_org_dedup", "organization_id", "dedup_key"),
        Index("ix_detections_org_created", "organization_id", "created_at"),
    )


class CorrelationRule(Base):
    """Regra de correlação cross-source.

    Avalia os resultados (cross-source) de uma query federada e emite um
    ``Detection(source="correlation")`` de 1ª classe quando o padrão dispara.
    org-scoped fail-closed. MVP = tipo ``threshold`` ("≥ ``min_count`` eventos
    casando ``where``, agrupados por ``group_by_field``, dentro de
    ``window_seconds``"); ``rule_type`` deixa espaço p/ sequence/aggregation."""

    __tablename__ = "correlation_rules"

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    # OCSF severity_id da Detection emitida (configurável, não fixo).
    severity_id = Column(Integer, nullable=False, default=4)
    rule_type = Column(String, nullable=False, default="threshold")  # threshold | (futuro)
    # ADR-0015 Fase 1 — DISCRIMINADOR DE EXECUÇÃO. "batch" (default,
    # preserva o comportamento de toda regra existente) = avaliada pelo
    # CorrelationService ao final de uma busca federada. "inflight" = avaliada
    # POR EVENTO no pipeline de ingestão, antes de o dado chegar ao SIEM.
    #
    # Em modo "inflight" os campos de agregação são IGNORADOS — ``rule_type``,
    # ``min_count``, ``window_seconds`` e ``timestamp_field`` não têm sentido
    # sobre um único evento — e ``group_by_field`` muda de papel: deixa de
    # agrupar para virar o SELETOR DA CHAVE DE DEDUP da Detection emitida
    # (NULL ⇒ uma Detection por regra por janela de supressão). ``where_json``
    # aceita ``in``/``nin``/``exists`` SÓ neste modo.
    eval_mode = Column(String, nullable=False, default="batch")  # batch | inflight
    # PRIORIDADE DE AVALIAÇÃO em modo ``inflight``. MAIOR roda primeiro, e é
    # quem SOBREVIVE ao teto ``INFLIGHT_MAX_RULES_PER_CYCLE``. Sem ela o corte
    # era por ``id ASC``, ou seja, descartava sempre a regra MAIS RECENTE — a
    # que o operador acabou de escrever e está testando. Ele a via habilitada
    # na lista e nada acontecia.
    #
    # DEFAULT 0 para TODA regra, nova ou existente, é o que preserva o
    # comportamento de hoje: com o campo empatado em 0 a ordenação degenera
    # exatamente no desempate ``id ASC``, byte-idêntica à anterior. Nenhuma
    # instalação muda de conjunto avaliado sem alguém digitar um número.
    #
    # ``nullable=False`` é LOAD-BEARING, não higiene: ``ORDER BY x DESC`` põe
    # NULL em posições OPOSTAS nos dois dialetos (Postgres = NULLS FIRST, ou
    # seja no TOPO; SQLite trata NULL como o menor, ou seja no FIM). Uma coluna
    # anulável aqui faria as regras legadas rodarem primeiro em produção e
    # último no teste — divergência que só aparece no deploy, a mesma forma do
    # ``DATETIME`` vs ``TIMESTAMP`` das migrações leves.
    #
    # Por que campo NOVO e não reuso de ``severity_id``: aquele descreve a
    # SAÍDA (quão grave é a Detection emitida) e seu domínio é OCSF, onde
    # ``99`` (Other) e ``0`` (Unknown) ordenam ACIMA de ``6`` (Fatal) — um
    # ``ORDER BY`` numérico sobre ele estaria errado justamente nos dois
    # valores que significam "não sei". Pior: acoplaria "quão alto o alerta
    # grita" a "a regra chega a rodar", e baixar a severidade de uma regra
    # barulhenta a tiraria da avaliação em SILÊNCIO — trocaria o modo de falha
    # mudo atual por outro igualmente mudo.
    eval_priority = Column(Integer, nullable=False, default=0, server_default=_sa_text("0"))
    # ── emissão POR REGRA (ADR-0015, W1.4) ───────────────────────────────
    # A Detection em voo sai como evento OCSF 2004 roteado quando ESTA regra
    # pede — ``INFLIGHT_EMIT_OCSF_EVENT`` (env) continua existindo como
    # interruptor global "emite tudo", mas a decisão de produto é por regra:
    # é o operador, na tela, que escolhe qual alerta chega ao SIEM e paga
    # volume por ele. DEFAULT false = byte-idêntico: nenhuma instalação passa
    # a emitir evento novo por subir de versão (ADR-0015 §7). ``DEFAULT false``
    # e NUNCA ``0`` — Postgres rejeita inteiro em BOOLEAN (gotcha já pago em
    # ``protect_detection``).
    emit_event = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    # Origem da regra quando veio de um pacote embarcado (``rule_pack.IOC_RULES``);
    # NULL para regra escrita pelo operador.
    template_key = Column(String, nullable=True, index=True)
    # ── agendamento em LOTE (W1.1) ───────────────────────────────────────
    # Regra ``batch`` só rodava no finish de um ``QueryJob`` criado por um
    # humano em ``POST /query-jobs``. Estes campos fazem a regra ter a PRÓPRIA
    # busca: a cada ``schedule_seconds`` o beat do EE submete um QueryJob com
    # o statement da ``PredefinedQuery`` apontada, janela ``[now - lookback,
    # now]``, e o finish avalia SÓ esta regra (``QueryJob.correlation_rule_id``).
    # ``NULL`` em ``schedule_seconds`` = manual, exatamente como hoje.
    # ``schedule_lookback_seconds`` NULL ⇒ ``window_seconds + schedule_seconds``
    # (a janela da regra mais um período, para nenhum evento cair entre dois
    # ciclos). Os ``schedule_last_*`` são observabilidade, não política: é o
    # que faz a tela responder "rodou? quando? qual job? deu erro?".
    schedule_seconds = Column(Integer, nullable=True)
    schedule_query_id = Column(
        Integer, ForeignKey("predefined_queries.id", ondelete="SET NULL"), nullable=True,
    )
    schedule_lookback_seconds = Column(Integer, nullable=True)
    schedule_next_run_at = Column(DateTime, nullable=True, index=True)
    schedule_last_run_at = Column(DateTime, nullable=True)
    schedule_last_job_id = Column(String, nullable=True)
    schedule_last_error = Column(Text, nullable=True)
    # ── teto de chaves de dedup POR REGRA (W1.5) ──────────────────────────
    # ``NULL`` = o env ``INFLIGHT_MAX_DEDUP_KEYS_PER_RULE_PER_CYCLE``. Medido
    # contra 121k eventos reais: ``sophos.siem_event`` agrupado por
    # ``endpoint_id`` chega a 192 chaves/ciclo e estoura o antigo teto de 50 em
    # 74% dos ciclos — o número certo depende do par (stream, group_by), e só a
    # regra sabe qual é. O teto GLOBAL por flush segue valendo por cima.
    max_dedup_keys = Column(Integer, nullable=True)
    # Sequência entre fontes (X1, só ``eval_mode='inflight'`` +
    # ``rule_type='sequence'``): JSON com as PERNAS —
    # ``[{"label","stream","where":[...],"join_path"}]``. Cada perna casa um
    # evento de uma fonte; a regra dispara quando TODAS as pernas foram vistas
    # com o mesmo valor de ``join_path`` dentro de ``window_seconds``. NULL nas
    # regras clássicas.
    legs_json = Column(Text, nullable=True)
    # Ausência (ADR-0016): depois de quanto silêncio a chave vigiada deixa de
    # ser esperada. NULL = 3 × ``window_seconds`` (o prazo). Só tem efeito em
    # ``rule_type='absence'``.
    absence_forget_seconds = Column(Integer, nullable=True)
    # ── threshold ────────────────────────────────────────────────────────
    # Campo (dotted path) p/ agrupar (ex.: "agent.name", "host", "data.srcip").
    group_by_field = Column(String, nullable=True)
    # Mínimo de eventos no grupo (dentro da janela) p/ disparar.
    min_count = Column(Integer, nullable=False, default=5)
    # Janela deslizante (s) sobre ``timestamp_field``; 0 ⇒ conta todos do grupo.
    window_seconds = Column(Integer, nullable=False, default=300)
    # Campo de timestamp do evento (dotted path) p/ a janela deslizante.
    timestamp_field = Column(String, nullable=True)
    # JSON list de filtros {field, op, value} (op: eq|ne|contains|gt|lt|gte|lte).
    where_json = Column(Text, nullable=True)
    # Janela de supressão da Detection emitida (anti-spam; herda do dedup).
    suppression_window_seconds = Column(Integer, nullable=False, default=3600)
    created_by_user_id = Column(
        Integer, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class PredefinedQuery(Base):
    __tablename__ = "predefined_queries"

    id = Column(Integer, primary_key=True, index=True)
    # title NÃO é mais unique GLOBAL (colidia entre tenants) — a
    # unicidade é por (organization_id, title) via __table_args__ abaixo.
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    statement = Column(Text, nullable=False)
    table = Column(String, nullable=False, default="xdr_data")
    client_ids = Column(Text, nullable=True)  # comma separated ids (→ query_target, futuro)
    # dialeto do statement (↔ QueryCapability.dialect) + forma do
    # statement (passthrough | sigma | ocsf_queryspec). nullable p/ rows legadas.
    dialect = Column(String, nullable=True)
    spec_kind = Column(String, nullable=True, default="passthrough")
    # Severidade OCSF (0..6/99) que a Detection E os eventos 1006/2004 desta
    # query carregam — o MESMO valor nos três. Antes a Detection gravava o
    # default (4) e os eventos saíam com 5 fixo: toda hunt virava CRITICAL no
    # SIEM e a linha no banco dizia outra coisa. NULL = default global
    # (``QUERY_DETECTION_DEFAULT_SEVERITY_ID``).
    severity_id = Column(Integer, nullable=True)
    # Forma do achado no fio: ``summary`` (um 2004 com a tabela em
    # ``evidences[]``), ``per_row`` (um 2004 e uma Detection POR LINHA, com
    # device/actor/process no nível da classe) ou ``both``. NULL = both.
    finding_shape = Column(String, nullable=True, default="both")
    # Auditoria multi-tenant: dono do recurso. Usuário escopado (não-global)
    # só vê/edita queries da própria org; NULL = global (visível apenas a
    # admin/is_global). Nullable p/ reconciliar create_all com a migração leve.
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "title", name="uq_predefined_queries_org_title"),
    )


class ScheduledQuery(Base):
    __tablename__ = "scheduled_queries"

    id = Column(Integer, primary_key=True, index=True)
    query_id = Column(
        Integer,
        ForeignKey("predefined_queries.id", ondelete="CASCADE"),
        nullable=False,
    )
    client_ids = Column(Text, nullable=False)
    interval_minutes = Column(Integer, nullable=False)
    interval_value = Column(Integer, nullable=True)
    interval_unit = Column(String, nullable=True)
    days_back = Column(Integer, nullable=False, default=1)
    lookback_value = Column(Integer, nullable=False, default=1)
    lookback_unit = Column(String, nullable=False, default="days")
    notify_on_results = Column(Boolean, nullable=False, default=False)
    # index=True: o tick varre next_run<=now a cada 60s — sem índice
    # é full scan. ``ix_scheduled_queries_next_run`` (mesmo nome da migração lightweight).
    next_run = Column(DateTime, nullable=False, index=True)
    last_run_at = Column(DateTime, nullable=True)
    # ── org fail-closed + estado de saúde do schedule ────────────────────
    # CONVERGÊNCIA: UM único
    # ``organization_id`` serve aos dois — escopo de leitura/delete (não-global só
    # vê os da própria org) E fail-closed do alerta (sem org → roteia GLOBAL).
    # ``SET NULL``: org deletada não cascateia o schedule.
    # nullable: linhas antigas viram org NULL (visível só a admin/is_global);
    # backfillado da 1ª integração no run e setado no create.
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Saúde: hoje ``next_run`` avançava INCONDICIONAL → schedule morto (token expirado,
    # 429 crônico) "pulava" e PARECIA rodar. Agora o sucesso reseta; a falha incrementa
    # ``consecutive_failures`` + status (healthy/degraded/failing) — dead schedule VISÍVEL.
    consecutive_failures = Column(Integer, nullable=True, default=0)
    last_error = Column(Text, nullable=True)
    last_error_at = Column(DateTime, nullable=True)
    status = Column(String, nullable=True, default="healthy")  # healthy|degraded|failing
    # Pausa: o tick do agendador IGNORA o agendamento e NÃO mexe no ``next_run``.
    # Retomar devolve o agendamento ao tick como estava — se a janela já passou,
    # ele roda no próximo tick (≤ 60 s), uma vez, sem "recuperar" as perdidas.
    # Coluna criada pela revisão Alembic 0002.
    paused = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    paused_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class NotificationEmail(Base):
    __tablename__ = "notification_emails"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False)
    # destinatário é ESCOPADO por org. Resultado de
    # scheduled query do tenant X só vai para e-mails do tenant X — sem isto a
    # lista era GLOBAL e vazava contagem/nome de integração entre tenants.
    # nullable: e-mail "de sistema" (teste/auth global) não recebe resultado de
    # query org-específica (escopo estrito fecha o leak).
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )


class EmailConfig(Base):
    __tablename__ = "email_config"

    id = Column(Integer, primary_key=True, index=True)
    smtp_host = Column(String, nullable=False, default="localhost")
    smtp_port = Column(Integer, nullable=False, default=25)
    smtp_user = Column(String, nullable=True)
    smtp_password = Column(String, nullable=True)
    use_tls = Column(Boolean, nullable=False, default=False)
    sender = Column(String, nullable=False, default="noreply@example.com")


class ActionRun(Base):
    """Audit log for block-actions and other bulk operations."""
    __tablename__ = "action_runs"

    id = Column(Integer, primary_key=True, index=True)
    action_type = Column(String, nullable=False)  # "block_ip" | "block_item" | "query"
    client_ids = Column(Text, nullable=False)  # JSON array of client IDs
    payload = Column(Text, nullable=False)  # JSON of the original request
    status = Column(String, nullable=False, default="pending")  # "pending" | "completed" | "partial" | "failed"
    result_summary = Column(Text, nullable=True)  # JSON with per-client results
    created_at = Column(DateTime, default=datetime.utcnow)


# ── Agente de borda ─────────────────────────────────────────────────

class EdgeAgent(Base):
    """Um agente instalado na rede de UM cliente. Recebe syslog dos equipamentos e
    repassa a linha crua; quem decide integração e stream é o servidor.

    A organização sai desta linha, nunca de algo que o agente declare. Código de
    registro e token ficam só como SHA-256. A revogação guarda o ``token_hash``: o
    agente recebe 403 ("revogado") em vez de 401, e o token só some quando um código
    novo é usado."""
    __tablename__ = "edge_agents"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    #: Para onde vai o evento de origem sem fonte cadastrada. NULL = descartado e contado.
    default_integration_id = Column(Integer, ForeignKey("integrations.id", ondelete="SET NULL"), nullable=True)
    default_stream = Column(String(63), nullable=True)

    enroll_code_hash = Column(String(64), nullable=True)
    enroll_expires_at = Column(DateTime, nullable=True)
    token_hash = Column(String(64), nullable=True)
    enrolled_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)

    #: Último contato autenticado de qualquer tipo (registro, eventos ou sinal).
    last_seen_at = Column(DateTime, nullable=True)
    #: Último lote com evento aceito.
    last_event_at = Column(DateTime, nullable=True)
    remote_ip = Column(String(64), nullable=True)

    # ── o que o agente informa no sinal ──
    version = Column(String(255), nullable=True)
    hostname = Column(String(255), nullable=True)
    os = Column(String(255), nullable=True)
    os_name = Column(String(255), nullable=True)
    arch = Column(String(255), nullable=True)
    started_at = Column(DateTime, nullable=True)
    #: Contadores desde ``started_at``, lidos em ``counters_at``.
    counters_at = Column(DateTime, nullable=True)
    received_events = Column(BigInteger, nullable=True)
    kernel_drops = Column(BigInteger, nullable=True)
    lost_events = Column(BigInteger, nullable=True)
    queue_bytes = Column(BigInteger, nullable=True)
    queue_capacity_bytes = Column(BigInteger, nullable=True)
    oldest_batch_age_s = Column(BigInteger, nullable=True)
    #: Derivados de dois sinais seguidos.
    events_per_min = Column(BigInteger, nullable=True)
    last_drop_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# ── Receptor syslog (W3.2) ──────────────────────────────────────────

class SyslogSource(Base):
    """Uma fonte que fala syslog com o receptor nativo: quem (CIDR de origem +
    porta/transporte de escuta) e para qual integração PUSH os eventos vão.

    A credencial é a REDE, não um token: porta 514 não tem cabeçalho. Por isso
    o CIDR é obrigatório e ``0.0.0.0/0`` é recusado pela API — aceitar de
    qualquer IP é aceitar da internet inteira. Com ``agent_id`` quem autentica é o
    agente, e a rede só escolhe o destino dentro dele. ``classifier_json`` decide o
    ``stream`` por conteúdo (``collectors/classify``); ``default_stream`` é o
    que vale quando nenhuma regra casa."""
    __tablename__ = "syslog_sources"
    __table_args__ = (
        Index("ix_syslog_sources_integration", "integration_id"),
        Index("ix_syslog_sources_agent", "agent_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    integration_id = Column(Integer, ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False)
    #: Agente de borda por onde a fonte chega. NULL = fala direto com o receptor.
    #: CASCADE e nunca SET NULL: sem o agente, a linha viraria uma fonte do receptor,
    #: com uma rede que só fazia sentido dentro do cliente (até ``0.0.0.0/0``).
    agent_id = Column(Integer, ForeignKey("edge_agents.id", ondelete="CASCADE"), nullable=True)
    name = Column(String, nullable=False)
    source_cidr = Column(String, nullable=False)  # "203.0.113.7/32", "10.0.0.0/24", "2001:db8::/48"
    listen_port = Column(Integer, nullable=True)  # NULL = qualquer porta do receptor
    transport = Column(String, nullable=False, default="any", server_default="any")  # any|udp|tcp|tls
    default_stream = Column(String, nullable=False)
    classifier_json = Column(Text, nullable=True)  # {"rules":[{"when","stream"}]}
    #: Certificado (público) que o cliente TLS tem de apresentar. Separa clientes que
    #: saem pelo mesmo IP, como os de um console em nuvem.
    client_cert_pem = Column(Text, nullable=True)
    #: Fuso IANA do equipamento, para timestamp sem fuso (RFC3164). NULL = UTC.
    timezone = Column(String(64), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

# ── Collector subsystem config ──────────────────────────────────────

class CollectorConfig(Base):
    """Singleton de configuração do subsistema Collector. Linha id=1.

    Migra do ``.env`` para o banco os parâmetros **runtime-mutáveis** do
    Collector. Workers leem via ``backend.app.collectors.config_loader``
    (cache Redis 30s + fallback a ``settings``). O ``.env`` permanece só
    como seed inicial (populado em ``database._run_lightweight_migrations``).

    Não migram: ``APP_MASTER_KEY``, ``DATABASE_URL``, ``REDIS_URL``,
    ``CELERY_BROKER_URL``, ``CELERY_RESULT_BACKEND`` — são lidas no
    import de ``celery_app.py``, antes de existir banco.

    Notas:
    - ``wazuh_syslog_use_tls``: Wazuh Manager vanilla **não** aceita
      Syslog-over-TLS (issue aberta desde 2021). Default ``False`` para
      ir direto em TCP 514; ``True`` apenas quando há stunnel/rsyslog
      intermediário ou SIEM alternativo (Graylog/Splunk) que aceita TLS.
    - ``wazuh_ca_bundle``: path dentro do container; só usado quando
      ``use_tls=True``. Não é secret, não é cifrado.
    - ``domain_concurrency_limits`` e ``rate_limits_by_vendor``: JSON
      serializado (``Text``) para compatibilidade SQLite/Postgres.
    """

    __tablename__ = "collector_config"

    id = Column(Integer, primary_key=True)

    # ── Destino Wazuh ───────────────────────────────────────────────
    wazuh_syslog_host = Column(String, nullable=True)
    wazuh_syslog_port = Column(Integer, nullable=False, default=514)
    wazuh_syslog_use_tls = Column(Boolean, nullable=False, default=False)
    wazuh_ca_bundle = Column(String, nullable=True)
    wazuh_dispatch_mode = Column(String, nullable=False, default="syslog")  # syslog|jsonl|both
    # formato Syslog. RFC 3164 é o novo default (Wazuh-compatible).
    # RFC 5424 mantido como legado para configs existentes em prod (preserva quem usa rfc5424).
    # Linhas existentes no banco recebem 'rfc5424' via ALTER TABLE (idempotente em migration).
    wazuh_syslog_format = Column(
        String, nullable=False, default="rfc3164", server_default="rfc3164"
    )
    collector_jsonl_dir = Column(
        String, nullable=False, default="/var/log/centralops/collectors"
    )

    # ── Batching / dedupe ───────────────────────────────────────────
    collector_batch_size = Column(Integer, nullable=False, default=200)
    collector_batch_flush_seconds = Column(Integer, nullable=False, default=5)
    # LEGADO (sem leitor desde o ADR-0018 Onda 5): configuravam o TTL da chave
    # Redis de dedupe por evento, que saiu — o dedupe é a janela em memória do
    # processor (RAW_DEDUPE_WINDOW_*). As colunas ficam para não migrar dados.
    dedupe_ttl_days = Column(Integer, nullable=False, default=1)
    dedupe_ttl_seconds = Column(Integer, nullable=True)

    # ── JSON-serialized mappings ────────────────────────────────────
    domain_concurrency_limits = Column(Text, nullable=False, default="{}")
    rate_limits_by_vendor = Column(Text, nullable=False, default="{}")

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


# ── Saída desacoplada: destinos & rotas ──────────────────


class Destination(Base):
    """Destino de saída de primeira classe. 1:N.

    Diferente do ``CollectorConfig`` (singleton com batching/dedupe
    **globais**), há N destinos. A config específica do ``kind`` vive em
    ``config`` (JSON validado pelo ``config_schema`` do kind no registry);
    ``delivery`` carrega batch/retry/backpressure/queue; ``secret_ref``
    referencia a credencial no cofre (``core/secrets``) — **NUNCA** o
    segredo em claro. ``config_version`` = sha1(config+delivery) → o
    ``destination_cache`` recria o singleton granularmente quando muda.

    ``organization_id`` NULL = destino global; preenchido = escopado ao
    tenant (multi-tenant/MSSP). Mudanças são auditadas à parte
    (append-only, espelhando ``MappingAuditLog``).

    A migração lightweight materializa ``wazuh-default`` a partir das
    colunas ``wazuh_*`` do ``CollectorConfig`` → caminho Wazuh idêntico. O
    o roteamento por regra é o modelo único de despacho (GA, sem flag): rotas
    em ``routes`` selecionam destinos (first-match), com catch-all ->
    wazuh-default garantindo zero perda.
    """

    __tablename__ = "destinations"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    name = Column(String, nullable=False, unique=True)
    kind = Column(String, nullable=False, index=True)  # chave do DestinationRegistry
    enabled = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))
    config = Column(Text, nullable=False, default="{}")  # JSON (config_schema do kind)
    secret_ref = Column(String, nullable=True)  # ref no cofre; nunca o segredo
    delivery = Column(Text, nullable=False, default="{}")  # JSON batch/retry/backpressure
    config_version = Column(String, nullable=False, default="")
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,  # NULL = global
        index=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )
    # ── S5: ciclo de vida de credencial ──────────────────────────────
    # ``secret_version`` é incrementado a cada rotate; permite detectar
    # rotações concorrentes (optimistic lock parcial).
    # ``secret_created_at`` é populado na criação via POST /credential/rotate
    # (ou no ``add()`` quando um hec_token é fornecido na criação).
    # ``secret_rotated_at`` registra a última rotação.
    # ``secret_expires_at`` suporta TTL de credencial (futuro: job de aviso).
    # ``secret_revoked_at`` é setado por revoke; distingue expiração de revogação.
    secret_version = Column(Integer, nullable=False, default=1, server_default=_sa_text("1"))
    secret_created_at = Column(DateTime, nullable=True)
    secret_rotated_at = Column(DateTime, nullable=True)
    secret_expires_at = Column(DateTime, nullable=True)
    secret_revoked_at = Column(DateTime, nullable=True)
    # ── data residency ──────────────────────────
    # Localidade de armazenamento declarada pelo operador. Quando preenchido,
    # o engine de roteamento EXCLUI este destino de qualquer fan-out cujo
    # evento carrega uma ``data_geography`` INCOMPATÍVEL com este valor —
    # enforcement conservador (nunca perde dado silenciosamente; cai no
    # fallback wazuh-default se o fan-out ficar vazio).
    # Valores conhecidos (não-exaustivo): "EU" | "US" | "BR" | "global".
    # NULL = sem restrição de residência (comportamento default).
    data_residency = Column(String, nullable=True, index=True)
    # ── vendor-neutro: destino de FALLBACK (catch-all) ────────────
    # Quando True, este destino recebe os eventos que não casam NENHUMA rota
    # (substitui o ``wazuh-default`` hardcoded). No máximo UM default por org
    # (índice único parcial em _run_lightweight_migrations). NULL-org = default
    # GLOBAL (fallback de todas as orgs sem default próprio). Sem nenhum default
    # configurado, não-roteados vão à DLQ/quarentena (zero perda, vendor-neutro).
    is_default = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )


class Route(Base):
    """Regra de roteamento. ``condition`` → destino(s).

    Avaliadas por ``priority`` (menor primeiro), first-match com
    ``is_final``: ON para no match (exclusivo); OFF clona e continua
    (fan-out). ``action='drop'`` descarta (cost-control). ``condition`` é
    label-driven (platform/stream/organization_id/event_type/severity_id/
    vendor) — JSON, sem regex frágil. ``destination_ids`` é um JSON array.

    Sem rotas, tudo vai para ``wazuh-default`` (back-compat).
    """

    __tablename__ = "routes"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    name = Column(String, nullable=False)
    priority = Column(Integer, nullable=False, default=100)
    condition = Column(Text, nullable=False, default="{}")  # JSON label-match
    action = Column(String, nullable=False, default="route")  # "route" | "drop"
    destination_ids = Column(Text, nullable=False, default="[]")  # JSON array (fan-out)
    is_final = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))
    # Canary rollout 0-100. 100 = full; <100 aplica a rota só a essa
    # fração determinística (hash do event_id) dos eventos que casam — cutover
    # gradual SIEM→SIEM. O restante cai pra próxima rota.
    canary_percent = Column(Integer, nullable=False, default=100, server_default=_sa_text("100"))
    # fail-safe de detecção. TRUE (default) =
    # esta rota alimenta detecção e NUNCA é amostrada/agregada pelas alavancas de
    # redução, mesmo com REDUCTION_SAMPLE/AGGREGATE ligados. O operador faz opt-out
    # explícito (FALSE) nas rotas onde reduzir volume é seguro. Default-protege: a
    # redução exige decisão consciente por-rota, não o contrário.
    protect_detection = Column(
        Boolean, nullable=False, default=True, server_default=_sa_text("true")
    )
    # sampling estatístico de REDUÇÃO (0-100). 100 (default) = sem
    # amostragem (byte-idêntico). <100 = só essa fração determinística (consistent-hash
    # por event_id) chega aos destinos desta rota. NUNCA aplicado a rotas
    # protect_detection=True. Só tem efeito com REDUCTION_SAMPLE_ENABLED on.
    sample_percent = Column(Integer, nullable=False, default=100, server_default=_sa_text("100"))
    # suppression durável por assinatura (rate-limit Number-to-Allow).
    # suppress_key = CSV de labels DE ROTEAMENTO p/ a assinatura (mesma allowlist da
    # condition — ver routing.ALLOWED_FIELDS; ex.: "vendor,severity_id"); NULL/vazio
    # = sem supressão. suppress_allow = quantos passam por janela (0 = desligado, default).
    # suppress_window_s = janela (s). Reduz ruído repetitivo sem perder a 1ª ocorrência.
    suppress_key = Column(Text, nullable=True)
    suppress_allow = Column(Integer, nullable=False, default=0, server_default=_sa_text("0"))
    suppress_window_s = Column(Integer, nullable=False, default=30, server_default=_sa_text("30"))
    # descarta o bloco ``raw`` (evento bruto do vendor) do envelope entregue por
    # ESTA rota. FALSE (default) = byte-idêntico. É a decisão POR-DESTINO que o
    # mapping não pode tomar: o mesmo evento vai íntegro ao lago (DFIR precisa do
    # bruto) e enxuto ao SIEM (que cobra por volume). Complementa o
    # ``raw_reduction`` do mapping, que remove o lixo invariante de destino.
    # NUNCA aplicado a rotas protect_detection=True (mesmo fail-safe do sampling).
    drop_raw = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    transform_ref = Column(String, nullable=True)  # mapping/redação por rota (futuro)
    # redação de PII por rota (JSON declarativo:
    # {"version":1,"rules":[{path,action,...}]}). NULL = sem redação (default,
    # byte-idêntico). A mesma origem chega íntegra no lago e mascarada no SIEM.
    pii_redaction = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class RouteAuditLog(Base):
    """Append-only audit trail of route mutations.

    One row per create/update/delete of a Route, with the FULL route ``snapshot``
    (JSON) at that point. Powers (1) governance (who changed routing, when) and
    (2) granular rollback — restore a route to any prior snapshot. Append-only by
    convention: the app only INSERTs here; it never UPDATEs/DELETEs a row.

    ``route_id`` is a plain String (no FK) so the trail survives the route's
    deletion (forensics). ``organization_id`` CASCADE-deletes with the org.
    """

    __tablename__ = "route_audit_log"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    route_id = Column(String, nullable=False, index=True)
    action = Column(String, nullable=False)  # created | updated | deleted | rolled_back
    actor = Column(String, nullable=True)  # username; nullable for system actions
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    snapshot = Column(Text, nullable=False, default="{}")  # JSON of the route state
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


#: ``destination_id`` das linhas da DLQ que o ``processor`` grava: eventos crus
#: que não chegaram a destino nenhum. Não existe ``Destination`` com esse id.
RAW_DLQ_DESTINATION = "__raw__"


class DestinationDeadLetter(Base):
    """Dead-letter queue for failed destination deliveries.

    Populated by the dispatcher when a delivery attempt is
    permanently rejected (non-retryable). Created now so the schema is
    stable; populated in a later PR.

    ``organization_id`` CASCADE-deletes with the owning Organization so
    data-erasure flows are honoured. ``destination_id`` is a plain String
    (no FK) because destinations can be deleted; the DLQ entry is kept for
    forensics even after the destination is removed.

    The ``(destination_id, event_id)`` UNIQUE constraint enforces E1 dedup at
    the DB level (review LOW): concurrent redeliveries can't create duplicate
    forensic rows — the loser of the race hits IntegrityError and is skipped.
    """

    __tablename__ = "destination_dlq"
    __table_args__ = (
        UniqueConstraint(
            "destination_id", "event_id", name="uq_dest_dlq_dest_event"
        ),
        # pruning/erase por tenant + tempo. Índice composto
        # ``(organization_id, created_at)`` torna eficiente o DELETE/listagem
        # ``WHERE organization_id = ? AND created_at < ?`` (retenção e erase-by-org)
        # sem o custo/lifecycle de particionamento declarativo — estas tabelas são
        # sinks de erro de baixo volume (o hot-path NÃO persiste eventos) e o
        # unique ``(destination_id, event_id)`` é um guard de dedup que RANGE-partition
        # por tempo quebraria (a chave de partição teria de entrar no unique).
        Index("ix_destination_dlq_org_created", "organization_id", "created_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    destination_id = Column(String, nullable=False, index=True)
    event_id = Column(String, nullable=False, index=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    error_kind = Column(String, nullable=False)
    error_detail = Column(Text, nullable=True)
    payload = Column(Text, nullable=True)  # JSON-serialized original event
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class CredentialAccessLog(Base):
    """Append-only audit trail for credential-level access on Destinations (S6).

    Captures every decrypt, test, rotate, and revoke operation so operators
    can answer "who accessed or changed this credential, and when?".

    Design choices (mirroring RouteAuditLog):
      - ``destination_id`` is a plain String (no FK) so the trail survives
        the destination's deletion (forensics).
      - ``organization_id`` CASCADE-deletes with the owning Organization so
        data-erasure / GDPR flows are honoured.
      - ``actor`` is the username string; nullable for system/automated actions.
      - ``action`` is one of: decrypt | test | rotate | revoke.
      - ``detail`` is optional free-form JSON or short text (never contains
        the plaintext credential — only metadata like version numbers or
        IP address).
      - ``created_at`` is indexed for time-range audit queries.

    Append-only by convention: the app only INSERTs here; it never
    UPDATEs/DELETEs a row.
    """

    __tablename__ = "credential_access_log"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    destination_id = Column(String, nullable=False, index=True)
    actor = Column(String, nullable=True)  # username; nullable for system actions
    action = Column(String, nullable=False)  # decrypt | test | rotate | revoke
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    detail = Column(Text, nullable=True)  # free-form JSON metadata (never plaintext)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class DestinationAuditLog(Base):
    """Append-only audit trail of Destination CRUD mutations.

    One row per create/update/delete of a Destination, with the destination
    ``snapshot`` (JSON) at that point — powering enterprise governance ("who
    changed which destination, when"). Mirrors ``RouteAuditLog`` exactly.

    CRITICAL security invariant: the ``snapshot`` NEVER contains the secret
    (``secret_ref`` / ``hec_token`` / token) in clear — only ``has_secret:
    bool``. The repository scrubs sensitive fields before serializing.

    Design choices (mirroring RouteAuditLog / CredentialAccessLog):
      - ``destination_id`` is a plain String (no FK) so the trail survives the
        destination's deletion (forensics).
      - ``organization_id`` CASCADE-deletes with the owning Organization so
        data-erasure / GDPR flows are honoured.
      - ``actor`` is the username string; nullable for system actions.
      - ``action`` is one of: create | update | delete.
      - ``created_at`` is indexed for time-range audit queries.

    Append-only by convention: the app only INSERTs here; it never
    UPDATEs/DELETEs a row.
    """

    __tablename__ = "destination_audit_log"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    destination_id = Column(String, nullable=False, index=True)
    action = Column(String, nullable=False)  # create | update | delete
    actor = Column(String, nullable=True)  # username; nullable for system actions
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    snapshot = Column(Text, nullable=False, default="{}")  # JSON of the destination state (no secret)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


# ── Normalization subsystem ───────────


class RestConnector(Base):
    """Conector REST declarativo: uma plataforma de coleta descrita em JSON.

    Global, como as definições de mapping. Vira a plataforma ``rest_<slug>``
    (``collectors/vendors/rest_declarative.py``). ``spec`` segue
    ``collectors/rest_spec.ConnectorSpec`` e nunca guarda credencial: ela é da
    integração. ``revision`` sobe a cada edição e é a trava contra gravação cruzada."""

    __tablename__ = "rest_connectors"

    id = Column(Integer, primary_key=True)
    slug = Column(String(48), nullable=False, unique=True)
    display_name = Column(String(120), nullable=False)
    description = Column(Text, nullable=True)
    docs_url = Column(String(500), nullable=True)
    spec = Column(Text, nullable=False)
    revision = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_by_user_id = Column(
        Integer, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )


class MappingDefinition(Base):
    """Catálogo de mappings — uma linha por (vendor, event_type).

    O ponteiro ``current_version_id`` resolve qual ``MappingVersion`` é
    aplicada em runtime. Pode ser ``NULL`` enquanto o mapping ainda não
    teve versão criada (caso típico do seed inicial). Eventos que caem
    em ``(vendor, event_type)`` sem versão atual vão para quarentena.
    """

    __tablename__ = "mapping_definitions"
    __table_args__ = (
        UniqueConstraint("vendor", "event_type", name="uq_mapping_def_vendor_event"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    vendor = Column(String, nullable=False, index=True)
    event_type = Column(String, nullable=False)
    ocsf_class_uid = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)
    # ``use_alter=True`` resolve cycle de FK entre ``mapping_definitions``
    # e ``mapping_versions`` (cada lado referencia o outro). Sem isso,
    # ``drop_all`` em testes emite SAWarning; em runtime não muda nada.
    current_version_id = Column(
        String,
        ForeignKey(
            "mapping_versions.id",
            use_alter=True,
            name="fk_mapping_def_current_version",
        ),
        nullable=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    versions = relationship(
        "MappingVersion",
        back_populates="definition",
        cascade="all, delete-orphan",
        foreign_keys="MappingVersion.definition_id",
    )
    current_version = relationship(
        "MappingVersion", foreign_keys=[current_version_id], post_update=True
    )


class MappingVersion(Base):
    """Versão imutável de um mapping. RF3.8 — cada save = nova linha.

    Não tem ``updated_at`` nem soft-delete: histórico é append-only para
    audit trail (RF5.4). Para "trocar" o mapping atual, atualiza-se
    ``MappingDefinition.current_version_id``; rollback = apontar de
    volta para uma versão anterior.

    ``rules`` guarda a DSL (JSON serializada) que será interpretada
    pelo engine de normalização (Sprint 2). ``dry_run_stats`` é cache
    do resultado da validação obrigatória no save (RF3.7).
    """

    __tablename__ = "mapping_versions"
    __table_args__ = (
        UniqueConstraint(
            "definition_id", "version_number",
            name="uq_mapping_version_def_num",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    definition_id = Column(
        String,
        ForeignKey("mapping_definitions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number = Column(Integer, nullable=False)
    rules = Column(Text, nullable=False)  # JSON serializada da DSL
    author_user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    commit_message = Column(Text, nullable=False)  # obrigatório (RF5.3)
    diff_from_previous = Column(Text, nullable=True)  # JSON do diff
    dry_run_stats = Column(Text, nullable=True)  # JSON {ok, fail, novos campos}
    # resultado da validação OCSF no commit — JSON
    # {checked, valid, invalid, by_reason{...}, missing_required{class:[...]},
    # class_uid_declared_vs_emitted}. Espelha ``dry_run_stats``. Nullable p/ conciliar
    # create_all (DB novo) com a migração lightweight (versões legadas ficam NULL).
    ocsf_validation_stats = Column(Text, nullable=True)
    dsl_version = Column(Integer, nullable=False, default=2)  # DSL v2 (dict com preprocess+rules)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    definition = relationship(
        "MappingDefinition",
        back_populates="versions",
        foreign_keys=[definition_id],
    )


class OrganizationOcsfPolicy(Base):
    """Política de enforcement OCSF por organização.

    Uma linha por org. ``enforcement_mode`` decide o que o hook de validação OCSF
    (``pipeline.py``) faz com um evento estruturalmente inválido:

    - ``tag_and_pass`` — só etiqueta ``_centralops.ocsf_valid`` + métrica; despacha
      mesmo assim (default seguro no rollout; orgs existentes são backfilladas aqui).
    - ``quarantine`` — envia p/ quarentena (``ERROR_KIND_VALIDATE``), NÃO despacha;
      recuperável via reprocess. Default enterprise seguro na GA.
    - ``fail_closed`` — descarta sem quarentena (só p/ orgs que exigem explicitamente).

    Escopo de tenant: resolvido SEMPRE por ``organization_id`` do envelope —
    sem default cross-tenant. ``ocsf_version`` per-org NÃO existe: a versão
    alvo vem do global ``settings.OCSF_VALIDATION_VERSION``.
    """

    __tablename__ = "organization_ocsf_policy"

    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    enforcement_mode = Column(String, nullable=False, default="tag_and_pass")
    # TIMESTAMP, NÃO DATETIME (Postgres não tem DATETIME; gotcha de migração).
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class UnknownField(Base):
    """Campos do raw que nenhum mapping consome (RF3.6).

    Populado pelo detector de drift (Sprint 3) com sampling 1:N. UI
    expõe via "Drift Explorer". ``status`` permite o operador
    marcar campo como ``ignored`` (esperado, não interessa) ou
    ``mapped`` (depois de criar regra para ele).
    """

    __tablename__ = "unknown_fields"
    __table_args__ = (
        # ``organization_id`` entra na unicidade — antes a
        # inferência de drift era por (vendor, event_type, field_path) SEM
        # tenant, vazando campos desconhecidos entre clientes do mesmo vendor.
        UniqueConstraint(
            "vendor", "event_type", "field_path", "organization_id",
            name="uq_unknown_field_vendor_event_org",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    vendor = Column(String, nullable=False, index=True)
    event_type = Column(String, nullable=False)
    field_path = Column(String, nullable=False)  # ex: "alert.threat.details.hash"
    # escopo de tenant. Nullable no ORM para conciliar
    # create_all (DB novo) com a migração lightweight (backfill de rows
    # legadas); o isolamento de leitura é garantido pelo filtro por org.
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    sample_value = Column(Text, nullable=True)  # truncado em ~200 chars no insert
    sample_type = Column(String, nullable=True)  # "string|number|object|array|null|bool"
    occurrence_count = Column(Integer, nullable=False, default=1)
    first_seen = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen = Column(DateTime, default=datetime.utcnow, nullable=False)
    status = Column(String, nullable=False, default="new")  # "new|ignored|mapped"


class QuarantineEvent(Base):
    """Eventos que falharam parsing/normalização (RF2.6).

    Não devem ir para o Wazuh sem revisão. Retenção mínima 7 dias
    (``expires_at`` = +7d por default) para investigação. UI expõe
    listar/inspecionar/reprocessar/descartar.

    ``error_kind`` categoriza a falha:
    - ``parse``: payload do vendor não decodificou (raro);
    - ``map``: regra ``required`` do mapping resolveu para nada;
    - ``validate``: envelope produzido viola schema (ex: class_uid inválido);
    - ``missing_customer_id``: tenant não pôde ser resolvido (RF4.2).
    """

    __tablename__ = "quarantine_events"
    __table_args__ = (
        # eixo tenant+tempo para pruning/erase eficientes.
        # Antes desta migração a quarentena NÃO tinha coluna de tenant (só
        # integration_id) — gap real de isolamento multi-tenant. O índice composto
        # ``(organization_id, created_at)`` serve retenção, erase-by-org e listagem
        # escopada por org sem o custo de particionamento declarativo (sink de erro
        # de baixo volume; ver nota em DestinationDeadLetter).
        Index("ix_quarantine_events_org_created", "organization_id", "created_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    vendor = Column(String, nullable=False, index=True)
    event_type = Column(String, nullable=True)  # null se falhou antes de classificar
    raw_payload = Column(Text, nullable=False)  # JSON serializado
    error_kind = Column(String, nullable=False)
    error_detail = Column(Text, nullable=True)
    mapping_version_id = Column(
        String,
        ForeignKey("mapping_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)  # default = created_at + 7d
    reprocessed_at = Column(DateTime, nullable=True)


class BackfillJob(Base):
    """Job de backfill — coleta histórica controlada (RF2.4).

    Criado via POST /api/integrations/{id}/backfill com janela e streams.
    Worker dedicado em fila 'collect.backfill' executa de forma assíncrona,
    com cursor isolado do polling normal.

    Campos de status possíveis:
    - "pending"   : criado, aguardando execução pelo worker.
    - "running"   : worker ativo processando.
    - "completed" : concluído com sucesso.
    - "failed"    : erro durante execução (ver last_error).
    - "cancelled" : cancelado pelo operador antes de concluir.
    """

    __tablename__ = "backfill_jobs"
    __table_args__ = (
        # Permite listar jobs por integration ordenados por mais recente
        # primeiro sem full-table-scan.
        Index("idx_backfill_jobs_integration_ts", "integration_id", "requested_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    streams = Column(Text, nullable=False)  # JSON list de streams
    from_ts = Column(DateTime, nullable=False)
    to_ts = Column(DateTime, nullable=False)

    status = Column(String, nullable=False, default="pending")
    # "pending" | "running" | "completed" | "failed" | "cancelled"

    # Progresso
    events_collected = Column(Integer, nullable=False, default=0)
    events_dispatched = Column(Integer, nullable=False, default=0)
    current_cursor = Column(Text, nullable=True)  # JSON, isolado do polling
    progress_pct = Column(Integer, nullable=False, default=0)  # 0–100

    # Lifecycle
    requested_by_user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    requested_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)

    # Rastreabilidade Celery
    celery_task_id = Column(String, nullable=True, index=True)


class OrganizationRetentionConfig(Base):
    """Política de retenção por organização (RNF7.2).

    Define janelas de retenção separadas para raw (forense) e normalizado
    (operacional). Job periódico (Celery beat) poda dados expirados.
    """

    __tablename__ = "organization_retention_config"

    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    # Quarentena (raw payload) — padrão 7 dias.
    quarantine_retention_days = Column(Integer, nullable=False, default=7)
    # Drift entries (UnknownField) — padrão 90 dias.
    drift_retention_days = Column(Integer, nullable=False, default=90)
    # History (audit de chamadas) — padrão 30 dias.
    history_retention_days = Column(Integer, nullable=False, default=30)
    # Search results — padrão 7 dias.
    search_result_retention_days = Column(Integer, nullable=False, default=7)
    # Audit logs gerais — padrão 365 (RNF4.4 audit imutável 1 ano).
    audit_log_retention_days = Column(Integer, nullable=False, default=365)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    organization = relationship(
        "Organization",
        back_populates="retention_config",
        uselist=False,
    )


class DataDeletionJob(Base):
    """Job de right-to-delete (RNF7.3 — LGPD/GDPR).

    Criado por DELETE /api/organizations/{id}/data. O executor Celery
    percorre as tabelas dependentes em ordem e atualiza status ao final.
    """

    __tablename__ = "data_deletion_jobs"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    # ``RESTRICT`` evita deletar Organization enquanto existir job de
    # right-to-delete em qualquer estado — preserva o snapshot pra trilha
    # forense LGPD/GDPR. Para deletar a org, opera-se primeiro o job
    # (concluir ou cancelar e arquivar).
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Snapshot do slug para manter rastreabilidade após deleção da org.
    organization_slug = Column(String, nullable=False)
    requested_by_user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    requested_by_username = Column(String, nullable=True)
    reason = Column(Text, nullable=True)
    # "pending" | "running" | "completed" | "partial" | "failed"
    status = Column(String, nullable=False, default="pending")
    # JSON com contagem de linhas deletadas por tabela.
    rows_deleted = Column(Text, nullable=True)
    last_error = Column(Text, nullable=True)
    requested_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    celery_task_id = Column(String, nullable=True)


class MappingAuditLog(Base):
    """Audit trail imutável de mudanças em mappings (RF5.4).

    Existe separado do ``AuditLog`` genérico do app para garantir
    retenção mínima de 1 ano (RNF4.4) e schema dedicado com diff
    estruturado. Append-only por convenção — sem coluna de update,
    sem endpoint de delete.

    Em uma futura fase de hardening, considerar exportar para storage
    WORM (S3 Object Lock) — Postgres permite ``DELETE`` privilegiado
    e portanto não atende WORM real.
    """

    __tablename__ = "mapping_audit_log"

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    # Auditoria imutável — ao deletar parents (definition/version/integration/
    # user), preserva a row e nuca o FK para NULL. Snapshots em ``username``
    # / ``user_role`` mantêm contexto humano mesmo após a deleção do parent.
    mapping_definition_id = Column(
        String,
        ForeignKey("mapping_definitions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    mapping_version_id = Column(
        String,
        ForeignKey("mapping_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # rastreabilidade por integração (discard_quarantine)
    integration_id = Column(
        Integer,
        ForeignKey("integrations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    action = Column(String, nullable=False)
    # Vocabulário em ``mapping_audit.ACTIONS`` (fonte única). NÃO repita a lista
    # aqui: a versão anterior deste comentário citava três ações que o código
    # nunca gravou (``create_definition``, ``set_current``, ``create_from_drift``)
    # e omitia as três de reprocessamento de quarentena.
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    username = Column(String, nullable=True)
    user_role = Column(String, nullable=True)
    diff = Column(Text, nullable=True)  # JSON
    detail = Column(Text, nullable=True)  # commit_message ou contexto livre
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


# ── Service Accounts (credencial machine-to-machine) ───────


class ServiceAccount(Base):
    """Identidade non-human pra workloads M2M (workers, IASOC, scripts).

    Diferente de ``AppUser``:
      - Não loga em browser (não tem ``password_hash`` nem ``UserSession``).
      - Tem ``role`` própria (operador escolhe na criação) que é o teto
        de permissões dos PATs ligados a ela.
      - Tokens emitidos referenciam o SA via ``ApiToken.service_account_id``
        em vez de ``user_id`` (relação XOR — vide constraint).

    Audit trail: requests autenticados via PAT-de-SA gravam ``username``
    como ``"sa:<name>"`` no ``AuditLog`` (transformação no shim de
    auth, não persistida aqui). Isso preserva diferenciabilidade no log
    sem esticar o schema de ``app_users``.
    """

    __tablename__ = "service_accounts"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True, index=True)
    # Texto livre — pra que/por que existe (referência humana).
    description = Column(Text, nullable=True)
    # Role do mesmo conjunto que ``AppUser`` (viewer/operator/engineer/admin).
    # Funciona como teto: PATs ligados a este SA não podem escalar privilégio.
    role = Column(String, nullable=False, default="viewer")
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_active = Column(Boolean, nullable=False, default=True)
    created_by_user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    organization = relationship("Organization")
    created_by = relationship("AppUser", foreign_keys=[created_by_user_id])
    api_tokens = relationship(
        "ApiToken",
        back_populates="service_account",
        cascade="all, delete-orphan",
        foreign_keys="ApiToken.service_account_id",
    )


# ── Personal Access Tokens (PAT) ──────


class ApiToken(Base):
    """Token Bearer pra ``Authorization: Bearer copsk_<...>``.

    Cobre dois casos (XOR):
      1. **PAT pessoal** — ``user_id`` setado, ``service_account_id`` nulo.
         Token herda permissões da role do ``AppUser``.
      2. **Token de Service Account** — ``service_account_id``
         setado, ``user_id`` nulo. Token herda permissões da role do SA.

    Nunca os dois ao mesmo tempo, nunca nenhum dos dois.
    Garantido por ``CheckConstraint`` (DB) **e** validação de service
    layer (ApiTokenService) — defesa em profundidade porque CHECK em
    SQLite só é avaliada com `PRAGMA foreign_keys=ON` e expressões boolean
    funcionais.

    **Scopes:**
    - ``scopes_json = NULL`` ou ``[]`` → "full inherit" da role (legacy,
      mantém comportamento de tokens já emitidos).
    - ``scopes_json = ["mapping.read", ...]`` → permissões efetivas =
      INTERSEÇÃO(scopes_json, role.permissions). Operador não consegue
      ampliar privilégio adicionando scope que a role não tem.

    **is_eternal:**
    - Substitui o ``expires_at IS NULL`` semanticamente. Tokens criados
      sem expiração precisam ser explicitamente marcados ``is_eternal``,
      o que dispara warnings na UI e telemetria. Backwards: tokens
      antigos com ``expires_at IS NULL`` são tratados como eternos pela
      query do housekeeping.

    Decisões (o token do Threat Intel legado, hoje removido, usava SHA-256):
    PAT são alvo de alto valor (acesso ao app inteiro com a role do dono),
    enquanto threat-intel tokens são credenciais read-only de feed externo
    e baixo valor se vazadas. Por isso PATs usam Argon2id (~50 ms/verify),
    custo aceitável dado que a UI mantém cookie session — Bearer é só para
    integrações non-browser.

    Lookup: index único em ``token_prefix`` permite localizar o candidato
    em O(log N) e fazer apenas 1 ``argon2.verify`` por request, mesmo
    com milhares de tokens emitidos.
    """

    __tablename__ = "api_tokens"

    id = Column(Integer, primary_key=True, index=True)
    # XOR: exatamente um de user_id / service_account_id é NOT NULL.
    # Constraint enforced por CheckConstraint (DB) + ApiTokenService (app).
    user_id = Column(
        Integer,
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    service_account_id = Column(
        Integer,
        ForeignKey("service_accounts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    name = Column(String, nullable=False)  # rótulo humano (livre, único por owner)
    # Primeiros 12 chars do raw token (ex: "copsk_aB3xK7"); permite display
    # parcial na UI ("...e9f1") + lookup rápido antes do argon2.verify.
    token_prefix = Column(String, nullable=False, unique=True, index=True)
    # Hash Argon2id — formato $argon2id$v=19$...$... (encode próprio do argon2-cffi).
    token_hash = Column(String, nullable=False)
    # Optional. ``None`` ou ``is_eternal=True`` significa "nunca expira"
    # (UI mostra warning amarelo + housekeeping job alerta).
    expires_at = Column(DateTime, nullable=True)
    is_eternal = Column(Boolean, nullable=False, default=False)
    # JSON array de strings (ex: ["mapping.read","integration.read"]).
    # NULL ou "[]" = full inherit da role (legacy).
    # Valores devem ser membros de Permission enum — validado em service layer.
    scopes_json = Column(Text, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String, nullable=True)
    # Counter atualizado no resolver Bearer (best-effort, fora do hot-path do auth).
    use_count = Column(Integer, nullable=False, default=0)
    revoked_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("AppUser", back_populates="api_tokens", foreign_keys=[user_id])
    service_account = relationship(
        "ServiceAccount",
        back_populates="api_tokens",
        foreign_keys=[service_account_id],
    )

    __table_args__ = (
        # Nome único por dono — mas dono é "user OU SA". Mantemos o constraint
        # antigo (user_id, name) e adicionamos par equivalente para SA.
        # Scopo de unicidade pequeno o bastante pra duplicar não dói; alternativa
        # seria coalescer pra um único expression index, mas SQLite tem limites.
        UniqueConstraint("user_id", "name", name="uq_api_tokens_user_name"),
        UniqueConstraint(
            "service_account_id", "name",
            name="uq_api_tokens_sa_name",
        ),
        # XOR — exatamente um dos dois owners. Postgres aceita; SQLite >=3.3.0
        # aceita CHECK em CREATE TABLE (mas não via ALTER TABLE ADD CONSTRAINT).
        # Para tabelas existentes, a defesa é
        # via ApiTokenService.create() — vide service_layer comments.
        CheckConstraint(
            "(user_id IS NOT NULL AND service_account_id IS NULL) "
            "OR (user_id IS NULL AND service_account_id IS NOT NULL)",
            name="ck_api_tokens_owner_xor",
        ),
    )


# ── Enriquecimento em stream (ADR-LOCAL-0002) ─────────────────────────

class EnrichmentSource(Base):
    """Instância CONFIGURADA de um enricher do catálogo, escopada a uma org.

    É para o enricher o que ``Destination`` é para o sink: o registry diz o que um
    *kind* sabe fazer (``config_schema``, ``required_secrets``); esta linha diz
    com QUE credencial e contra QUE endpoint ele roda **nesta organização**.

    **Por que uma linha em vez de config embutida na regra.** A regra é JSON que
    o admin da org escreve pela API. ``secret_ref`` NÃO é um ponteiro para um
    cofre com controle de acesso — é o **próprio ciphertext**
    (``integration_secrets.py:95``: ``secret_ref=encrypt(plaintext)``), e resolver
    é ``backend.decrypt(ref)``, sem noção de organização. Aceitar ``secret_ref``
    vindo do corpo da requisição deixaria um admin da Org A colar o ciphertext da
    Org B e USAR a credencial dela — a cota, a identidade e o egresso do vizinho,
    sem nunca ver o texto claro. Guardando a referência numa linha escopada por
    org e citando-a por NOME na regra, o vínculo credencial↔org passa a ser do
    servidor. É o mesmo motivo pelo qual ``table`` é citada por nome.

    **A API nunca devolve ``secret_ref``** — expõe ``secret_configured: bool``,
    como ``Integration`` faz com ``manager_api_password_configured``.
    """

    __tablename__ = "enrichment_sources"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_enrich_source_org_name"),
        Index("ix_enrich_source_org_enricher", "organization_id", "enricher"),
    )

    #: ``organization_id`` é a org DONA (quem cadastrou e paga a credencial).
    #: Quem pode USAR está em :class:`EnrichmentSourceOrg`, que sempre inclui a
    #: dona. Ver a docstring daquela classe para o porquê de duas coisas.

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Nome citado pela regra (``source: "opencti-interno"``). Único POR ORG.
    name = Column(String, nullable=False)
    #: Chave do enricher no registry (``opencti``, ``virustotal``, ...).
    enricher = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    #: JSON validado contra o ``config_schema`` do enricher NO COMMIT, não em
    #: runtime — config torta tem que falhar para quem a escreveu, não no ciclo.
    config = Column(Text, nullable=False, default="{}")
    #: Ciphertext, JAMAIS o segredo em claro; escrito só pelo servidor.
    secret_ref = Column(String, nullable=True)
    enabled = Column(Boolean, default=True, nullable=False)
    #: Atende TODA a subárvore da dona — as filhas de hoje e as que entrarem
    #: depois (Enterprise). Materializado em :class:`EnrichmentSourceOrg`, como
    #: a lista manual: o runtime segue resolvendo pelo mesmo join, e a filha
    #: nova ganha a linha no gancho de criação
    #: (``services.enrichment_inheritance.on_org_attached``). Sem isto, cada
    #: cliente novo do MSP ficava sem a credencial até alguém editar a fonte.
    share_with_descendants = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    #: Resultado da última sondagem (``POST /sources/{id}/test``).
    #:
    #: Persistir isto é o que transforma "testar" de gesto efêmero em ESTADO: uma
    #: fonte nunca testada e uma fonte que falhou no último teste são situações
    #: diferentes, exigem ações diferentes, e antes as duas apareciam iguais na
    #: tela. ``last_test_message`` guarda a mensagem do PROVEDOR (o 401 com o
    #: texto dele), que é o que permite agir sem abrir log de worker.
    last_test_at = Column(DateTime, nullable=True)
    last_test_ok = Column(Boolean, nullable=True)
    last_test_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class EnrichmentSourceOrg(Base):
    """Quais organizações podem USAR uma fonte. Sempre inclui a org dona.

    Existe para o caso MSP: a matriz cadastra a chave do VirusTotal uma vez e
    escolhe quais clientes filhos ela atende. Sem isto, a alternativa seria copiar
    a fonte para cada filha, e aí rotacionar a credencial vira N edições, com o
    risco de esquecer uma e ficar com um tenant chamando a API com chave revogada.

    Uma linha por org (em vez de uma coluna JSON na fonte) porque a pergunta do
    caminho quente é "que fonte chamada X esta org pode usar?", e isso é um join
    indexado. Guardar a lista como JSON obrigaria a varrer todas as fontes.

    **Compartilhar com mais de uma org é Enterprise** (``feature multi_tenant``).
    Na edição Community a fonte atende só a org dona, porque o próprio escopo de
    subárvore que torna a hierarquia visível já é EE (``core/tenant.py``: o
    resolver default do Core é FLAT).
    """

    __tablename__ = "enrichment_source_orgs"
    __table_args__ = (
        UniqueConstraint("source_id", "organization_id", name="uq_enrich_srcorg"),
        Index("ix_enrich_srcorg_org", "organization_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    source_id = Column(
        String,
        ForeignKey("enrichment_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class EnrichmentPolicy(Base):
    """Política de enriquecimento de UMA organização.

    Escopo por org é OBRIGATÓRIO e é a diferença estrutural em relação a
    ``MappingDefinition``, que **não tem** ``organization_id``
    (unique só em vendor+event_type). Um CMDB ou uma allowlist de cliente numa
    tabela global vazaria entre tenants — foi a primeira razão pela qual o ADR
    descartou estender a DSL de mapping.

    Uma política ATIVA por org: o ponteiro ``current_version_id`` é a fonte da
    verdade do que roda em produção, exatamente como
    ``MappingDefinition.current_version_id``. Resolver por "maior número de
    versão" seria errado — rollback re-aponta para uma versão ANTIGA.
    """

    __tablename__ = "enrichment_policies"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_enrich_policy_org_name"),
        Index("ix_enrich_policy_org_enabled", "organization_id", "enabled"),
        # UMA política habilitada por org, garantida pelo BANCO. O guard do
        # ``enable`` é check-then-act: dois cliques concorrentes em políticas
        # diferentes passavam os dois pelo SELECT e deixavam duas ligadas, e o
        # runtime aplicava a mais antiga em silêncio. Índice PARCIAL porque
        # desligadas são quantas o operador quiser. SQLite e Postgres aceitam
        # ``WHERE enabled``; bases antigas ganham o índice na migração de boot
        # (``database._ensure_single_active_enrichment_policy``).
        Index(
            "uq_enrich_policy_one_enabled",
            "organization_id",
            unique=True,
            sqlite_where=_sa_text("enabled"),
            postgresql_where=_sa_text("enabled"),
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    #: OFF por default: criar a política não a coloca no hot path.
    enabled = Column(Boolean, default=False, nullable=False)
    current_version_id = Column(String, nullable=True)
    #: MODELO da matriz (Enterprise). Continua sendo uma política normal da org
    #: dona — pode inclusive estar em vigor lá. A marca só habilita o "aplicar
    #: às filhas", que MATERIALIZA uma versão derivada em cada uma.
    #:
    #: Não existe política global, e esta marca não cria uma. O runtime segue
    #: lendo a política da PRÓPRIA org pelo ponteiro ``current_version_id``: o
    #: modelo é um gesto de autoria, não um segundo caminho de resolução. Foi
    #: assim que a herança coube sem tocar o hot path — e é o que impede que um
    #: CMDB de um cliente sirva de contexto para outro.
    is_template = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    #: Modelo SINCRONIZADO: publicar uma versão do modelo reaplica nas filhas, e
    #: a filha que entra na subárvore recebe o modelo na hora. Continua sendo
    #: materialização — cada filha ganha versão própria —, só que sem depender
    #: de alguém lembrar de clicar "aplicar".
    template_sync = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    #: Na sincronização, LIGAR a política herdada da filha (a cópia nasce
    #: desligada por padrão). Nunca por cima de política própria ligada: essa
    #: filha é ``overridden`` e fica de fora.
    template_enable_children = Column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class EnrichmentPolicyVersion(Base):
    """Versão IMUTÁVEL de uma política. Append-only, como ``MappingVersion``.

    A imutabilidade não é purismo: é o que permite o **point-in-time** do
    backfill. Enriquecimento é time-dependent (um IP que era de um datacenter em
    maio é de outro em agosto), e reprocessar 90 dias com a política de hoje
    produziria atribuição errada. Resolver a versão por ``as_of`` só funciona se
    versões antigas nunca forem reescritas.
    """

    __tablename__ = "enrichment_policy_versions"
    __table_args__ = (
        UniqueConstraint(
            "policy_id", "version_number", name="uq_enrich_version_policy_num"
        ),
        Index("ix_enrich_version_policy_created", "policy_id", "created_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    policy_id = Column(
        String,
        ForeignKey("enrichment_policies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number = Column(Integer, nullable=False)
    #: Documento JSON ``{"version": 1, "enrichment": [...]}``, validado por
    #: ``enrich.dsl.compile_policy`` ANTES do commit (422 em regra inválida).
    rules = Column(Text, nullable=False)
    #: Versão do MODELO da matriz que originou esta. ``None`` em versão escrita
    #: à mão.
    #:
    #: Sem FK de propósito: a versão de origem vive noutra ORGANIZAÇÃO, e um
    #: ``ON DELETE CASCADE`` faria apagar a política da matriz apagar o
    #: histórico das filhas — destruindo a auditoria de quem nem participou da
    #: decisão. O campo é rastro, não vínculo; um id órfão aqui significa
    #: exatamente "o modelo de origem não existe mais", que é a verdade.
    derived_from_version_id = Column(String, nullable=True)
    #: ``auth.persistable_user_id()`` — NUNCA o id cru de service account, que é
    #: negativo e inexistente em ``app_users`` (FK violation + audit perdido).
    author_user_id = Column(
        Integer, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    commit_message = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class EnrichmentTable(Base):
    """Tabela de lookup do cliente (CMDB, allowlist, watchlist, plano de rede).

    ``match_mode`` decide a estrutura materializada em memória:
    ``exact`` → dict; ``cidr`` → radix tree com longest-prefix. O segundo é o
    diferencial competitivo — nem Vector nem Cribl fazem longest-prefix
    nativamente — e resolve NetBox, Spamhaus DROP e plano de endereçamento
    corporativo com a mesma primitiva.
    """

    __tablename__ = "enrichment_tables"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_enrich_table_org_name"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    organization_id = Column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    #: "exact" | "cidr"
    match_mode = Column(String, default="exact", nullable=False)
    #: ∈ ``enrich.contract.KEY_KINDS``
    key_kind = Column(String, default="ip", nullable=False)
    current_version_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class EnrichmentTableVersion(Base):
    """Conteúdo imutável de uma versão de tabela.

    ``rows`` é o JSON completo ``{chave: {campo: valor}}``. Guardar o corpo
    inteiro (em vez de uma tabela de linhas) é deliberado: a carga é
    ``1 SELECT``/ciclo em vez de ``N`` linhas paginadas, e a versão é a unidade
    de troca atômica — o runtime cacheia por ``(table_id, version_id)`` e faz
    swap de PONTEIRO, sem janela de indisponibilidade.

    ``entry_count`` e ``approx_bytes`` são materializados no commit para que a
    API possa recusar uma tabela acima do teto SEM carregá-la — descobrir o
    limite por OOM no worker é o modo de falha que esses campos evitam.
    """

    __tablename__ = "enrichment_table_versions"
    __table_args__ = (
        UniqueConstraint(
            "table_id", "version_number", name="uq_enrich_tblver_table_num"
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid4()))
    table_id = Column(
        String,
        ForeignKey("enrichment_tables.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number = Column(Integer, nullable=False)
    rows = Column(Text, nullable=False)
    entry_count = Column(Integer, default=0, nullable=False)
    approx_bytes = Column(Integer, default=0, nullable=False)
    author_user_id = Column(
        Integer, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    commit_message = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class EnrichmentConfig(Base):
    """Singleton (id=1) da configuração de INFRAESTRUTURA do enriquecimento.

    Faz para o enriquecimento o que :class:`CollectorConfig` fez para a coleta:
    tira do ``.env`` os parâmetros **runtime-mutáveis** e os coloca numa linha que
    a UI edita, com os workers lendo por
    ``backend.app.collectors.enrich.config_loader`` (cache Redis 30 s + memo de
    processo + fallback a ``settings``). O ``.env`` continua valendo como **seed
    inicial**, populado em ``database._run_lightweight_migrations``.

    **Por que isto existe.** ``ENRICH_REDIS_URL`` vazia é fail-closed deliberado:
    sem cache L2 dedicado o enriquecimento REMOTO não roda (``runtime.py``,
    ``resolve_remote``). Só que a variável vivia exclusivamente no ``.env``, o
    ``compose`` não a passava a serviço nenhum e a UI não a mencionava — então
    cadastrar VirusTotal, publicar a política e habilitá-la produzia silêncio, e
    o diagnóstico só aparecia como linha de falha na aba de Execução, depois do
    primeiro ciclo. Metade do catálogo (``virustotal``, ``abuseipdb``, ``otx``,
    ``greynoise``) dependia de um arquivo que o operador do console não edita.

    **O que NÃO migra, e por quê.** ``ENRICH_GEOIP_DIR`` fica no deploy. O
    diretório é lido pelo parser mmdb no worker, e um caminho livre escrito por
    admin de org via API seria ler qualquer arquivo do worker que aquele parser
    aceitasse (o mesmo raciocínio já está em ``core/config.py``). A UI mostra o
    **estado** do diretório (arquivos e datas), nunca o edita.

    **O segredo nunca sai.** ``redis_secret_ref`` guarda o ciphertext de
    ``core.secrets`` (mesmo caminho de ``EnrichmentSource.secret_ref``), e a API
    expõe apenas ``redis_secret_configured: bool`` — como ``Integration`` faz com
    ``manager_api_password_configured``.
    """

    __tablename__ = "enrichment_config"

    id = Column(Integer, primary_key=True)

    #: Espelha ``ENRICHMENT_ENABLED``. Desligado, ``load_policy_for_org`` devolve
    #: ``None`` para toda org e nenhuma política roda.
    enabled = Column(Boolean, nullable=False, default=True, server_default=_sa_text("true"))

    # ── Cache L2 dedicado (Redis) ────────────────────────────────────────────
    #: Vazio ⇒ enriquecimento REMOTO desligado (fail-closed preservado).
    redis_host = Column(String, nullable=True)
    redis_port = Column(Integer, nullable=False, default=6379)
    redis_db = Column(Integer, nullable=False, default=0)
    redis_use_tls = Column(Boolean, nullable=False, default=False, server_default=_sa_text("false"))
    #: Ciphertext de ``core.secrets``. JAMAIS o texto claro.
    redis_secret_ref = Column(String, nullable=True)

    # ── Orçamentos de resolução remota ───────────────────────────────────────
    #: Em MILISSEGUNDOS na UI e no banco; o runtime consome em segundos. Guardar
    #: inteiro evita o float com casas que aparecia no formulário.
    remote_batch_budget_ms = Column(Integer, nullable=False, default=300)
    cycle_budget_ms = Column(Integer, nullable=False, default=30_000)
    l1_max_entries = Column(Integer, nullable=False, default=10_000)
    singleflight_wait_ms = Column(Integer, nullable=False, default=50)

    # ── Circuit breaker por (org, fonte) ─────────────────────────────────────
    breaker_failure_threshold = Column(Integer, nullable=False, default=3)
    breaker_window_s = Column(Integer, nullable=False, default=600)
    breaker_cooldown_s = Column(Integer, nullable=False, default=120)
    breaker_max_cooldown_s = Column(Integer, nullable=False, default=1920)

    # ── Tabelas do cliente (memória por FORK) ────────────────────────────────
    max_table_bytes = Column(Integer, nullable=False, default=32 * 1024 * 1024)
    lru_bytes = Column(Integer, nullable=False, default=64 * 1024 * 1024)

    #: ``auth.persistable_user_id()`` — nunca o id cru de service account, que é
    #: negativo e inexistente em ``app_users`` (FK violation + audit perdido).
    updated_by_user_id = Column(
        Integer, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

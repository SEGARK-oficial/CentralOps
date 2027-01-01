"""REST do enriquecimento em stream (ADR-LOCAL-0002, Fase 2).

Três recursos, todos admin-only e **org-escopados**:

``GET /collectors/enrichment/enrichers``
    Catálogo self-describing lido do registry. É o que torna a galeria de fontes
    100% plugin-driven: adicionar um enricher é registrar um módulo, e o frontend
    não muda. Simétrico a ``/collectors/destination-types`` e ``/providers/platforms``.
    O endpoint existe desde o primeiro commit da API de propósito — o
    ``preprocess-ops`` do mapping foi documentado sem nunca existir
    (``normalize/preprocess.py:16`` vs ``routers/mappings.py:935``), e o custo disso
    foi um agente de IA chamando um endpoint fantasma.

``/collectors/enrichment/tables``
    Tabelas do cliente (CMDB, allowlist, plano de rede), com versões IMUTÁVEIS,
    ponteiro ``current_version_id``, rollback e diff.

``/collectors/enrichment/policies``
    Políticas versionadas. O corpo é validado por ``dsl.compile_policy`` no COMMIT —
    regra inválida é 422 no momento da escrita, nunca um evento processado pela
    metade em produção.

**Escopo é estrutural.** Diferente de rotas e destinos, aqui NÃO existe recurso
global: tabela e política pertencem sempre a uma organização. Um CMDB "global"
serviria o inventário de um cliente para outro — o oposto do que a feature promete.
Por isso ``organization_id`` é obrigatório e o admin escopado só enxerga a própria
subárvore.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from ..collectors.enrich import enrichers as _enrichers  # noqa: F401 — dispara registro
from ..collectors.enrich import registry as enrich_registry
from ..collectors.enrich import runtime as enrich_runtime
from ..collectors.enrich.applier import normalize_key
from ..collectors.enrich.config_loader import load_from_db_session as _load_enrich_config
from ..collectors.enrich.contract import EnrichContext
from ..collectors.enrich.dsl import compile_policy, describe_policy
from ..collectors.enrich.radix import parse_network
from ..collectors.enrich.runtime import estimate_bytes
from ..core import auth as app_auth
from ..core import tenant
from ..core import edition
from ..core.errors import ApiError
from ..core.request_locale import get_locale
from ..core.tenant import has_global_scope
from ..db import database, models
from ..services import enrichment_dry_run as dry_run_service
from ..services import enrichment_health as health
from ..services import enrichment_inheritance as inheritance
from ..services import enrichment_policy_check as policy_check
from ..services import enrichment_sample as sample_service
from ..services import enrichment_usage as usage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/collectors/enrichment", tags=["enrichment"])

#: Teto de linhas por versão de tabela. Não é limite de produto — é o guard que
#: impede subir um CSV que estouraria ``ENRICH_MAX_TABLE_BYTES`` e seria RECUSADO
#: silenciosamente no worker, longe de quem fez o upload.
MAX_TABLE_ROWS: int = 200_000


# ── schemas ─────────────────────────────────────────────────────────────────

class EnricherCatalogItem(BaseModel):
    name: str
    label: str
    category: str
    description: str
    icon_id: Optional[str] = None
    docs_url: Optional[str] = None
    tier: str
    order: int
    mode: str
    key_kinds: List[str]
    supports_bulk: bool
    p99_budget_ms: float
    suggested_ttl_s: int
    suggested_negative_ttl_s: int
    license: str
    redistributable: bool
    #: "none" | "internal" | "third_party". A UI DEVE exibir com destaque: é
    #: consentimento de privacidade, não detalhe técnico.
    egress: str
    required_secrets: List[str]
    output_fields: Dict[str, str]
    config_schema: Optional[Dict[str, Any]] = None


class SourceCreate(BaseModel):
    """Instância configurada de um enricher, escopada à organização.

    ``secret`` é WRITE-ONLY e vem em texto claro **uma única vez**: o servidor o
    cifra e guarda o ciphertext em ``secret_ref``. O cliente jamais recebe a
    referência de volta (ver :class:`SourceRead`) — como o cofre não conhece
    organização (``core.secrets.backend.decrypt(ciphertext)``), devolver o
    ciphertext permitiria a um admin colá-lo noutra org e usar a credencial alheia.
    """

    name: str = Field(..., min_length=1, max_length=120)
    enricher: str = Field(..., min_length=1, max_length=120)
    organization_id: Optional[int] = None
    description: Optional[str] = None
    config: Dict[str, Any] = Field(default_factory=dict)
    secret: Optional[str] = Field(None, max_length=8192)
    enabled: bool = True
    #: Orgs FILHAS que também usam esta fonte. A org dona entra sempre, não
    #: precisa ser repetida aqui. Lista com item exige a feature ``multi_tenant``.
    shared_organization_ids: List[int] = Field(default_factory=list)
    #: Atender TODA a subárvore, inclusive filhas futuras (Enterprise).
    share_with_descendants: bool = False


class SourceUpdate(BaseModel):
    description: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    #: ``None`` = mantém o segredo atual; string vazia = REMOVE.
    secret: Optional[str] = Field(None, max_length=8192)
    enabled: Optional[bool] = None
    #: ``None`` mantém a lista atual; lista substitui (a dona é preservada).
    shared_organization_ids: Optional[List[int]] = None
    #: ``None`` mantém. Desligar NÃO remove as linhas já criadas: elas viram a
    #: lista explícita, editável — tirar a credencial de N clientes de uma vez
    #: tem que ser um gesto explícito, não o efeito colateral de um checkbox.
    share_with_descendants: Optional[bool] = None


class UsageRead(BaseModel):
    """Uma política que cita a tabela ou a fonte na versão vigente."""

    policy_id: str
    policy_name: str
    organization_id: int
    enabled: bool
    #: Nomes das regras que citam.
    rules: List[str] = Field(default_factory=list)


class SourceRead(BaseModel):
    id: str
    organization_id: int
    name: str
    enricher: str
    description: Optional[str] = None
    config: Dict[str, Any] = Field(default_factory=dict)
    #: Booleano, NUNCA o ``secret_ref``. Mesmo padrão de
    #: ``Integration.manager_api_password_configured``.
    secret_configured: bool = False
    enabled: bool = True
    #: Filhas que usam a fonte (sem a dona). Editável depois da criação.
    shared_organization_ids: List[int] = Field(default_factory=list)
    #: Atende toda a subárvore, inclusive filhas futuras.
    share_with_descendants: bool = False
    #: Veredito da última sondagem. ``None`` em ``last_test_at`` significa NUNCA
    #: TESTADA, que é diferente de "testada e falhou" — a UI mostra as duas
    #: coisas de formas distintas porque a ação do operador é outra.
    last_test_at: Optional[str] = None
    last_test_ok: Optional[bool] = None
    #: No idioma da requisição, com a resposta do provedor no fim.
    last_test_message: Optional[str] = None
    last_test_code: Optional[str] = None
    #: Políticas que usam esta fonte, só as que quem pede pode ver.
    used_by: List[UsageRead] = Field(default_factory=list)
    #: ``True`` quando também há uso numa organização fora do alcance de quem pede.
    used_elsewhere: bool = False


class SourceTestResult(BaseModel):
    ok: bool
    #: Mensagem pronta para a UI. Em falha, o motivo real do provedor.
    message: str
    #: Código estável do resultado (``accepted``, ``rejected``, ``timeout``...).
    code: Optional[str] = None
    #: Texto do provedor, sem tradução.
    detail: Optional[str] = None
    #: Quantos registros a fonte devolveu na sondagem, quando aplicável.
    sample_count: Optional[int] = None
    #: Amostra pequena do que veio, para o operador conferir o formato.
    sample: Optional[Dict[str, Any]] = None
    elapsed_ms: Optional[float] = None


class TableCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    organization_id: Optional[int] = None
    description: Optional[str] = None
    match_mode: str = Field("exact", pattern="^(exact|cidr)$")
    key_kind: str = "ip"


class TableRead(BaseModel):
    id: str
    organization_id: int
    name: str
    description: Optional[str] = None
    match_mode: str
    key_kind: str
    current_version_id: Optional[str] = None
    entry_count: int = 0
    approx_bytes: int = 0
    #: Teto por tabela em vigor nesta instalação, a régua que o motor aplica.
    max_bytes: Optional[int] = None
    used_by: List[UsageRead] = Field(default_factory=list)


class TableFieldsRead(BaseModel):
    """Campos que existem de verdade nas linhas da versão vigente."""

    table_id: str
    entry_count: int = 0
    fields: List[str] = Field(default_factory=list)


#: Comum às publicações: a versão que quem edita tinha na tela. Ausente não
#: confere nada (compatível com quem já publica pela API); ``null`` explícito
#: quer dizer "eu vi que ainda não havia versão nenhuma".
_BASE_VERSION_DOC = (
    "Versão vigente quando a edição começou. Se ela mudou, a resposta é 409 com "
    "a versão atual. Omita para publicar sem conferir."
)


class TableVersionCommit(BaseModel):
    #: ``{chave: {campo: valor}}``. Para ``match_mode="cidr"`` a chave é um CIDR.
    rows: Dict[str, Dict[str, Any]]
    commit_message: str = Field(..., min_length=1, max_length=500)
    base_version_id: Optional[str] = Field(None, description=_BASE_VERSION_DOC)


class TableVersionRead(BaseModel):
    id: str
    version_number: int
    entry_count: int
    approx_bytes: int
    commit_message: str
    author_user_id: Optional[int] = None
    #: Nome de quem publicou. Vazio quando foi uma conta de serviço.
    author: Optional[str] = None
    created_at: Optional[str] = None
    is_current: bool = False
    #: Linhas descartadas por CIDR inválido (só ``match_mode="cidr"``).
    invalid_rows: int = 0


class PolicyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    organization_id: Optional[int] = None
    description: Optional[str] = None


class PolicyRead(BaseModel):
    id: str
    organization_id: int
    name: str
    description: Optional[str] = None
    enabled: bool
    current_version_id: Optional[str] = None
    rule_count: int = 0
    #: A política que o worker DE FATO aplica nesta org (W4.6). ``enabled`` diz
    #: o que o operador pediu; ``is_active`` diz o que acontece. Divergem só em
    #: dado legado com duas habilitadas — o enable agora recusa a segunda.
    is_active: bool = False
    #: Modelo da matriz (Enterprise). Ver ``EnrichmentPolicy.is_template``.
    is_template: bool = False
    #: Modelo sincronizado: publicar reaplica nas filhas; filha nova recebe.
    template_sync: bool = False
    #: Na sincronização, a política herdada da filha é LIGADA.
    template_enable_children: bool = False
    #: Versão do modelo que originou a versão VIGENTE desta política, quando ela
    #: veio de uma aplicação. A UI usa para dizer "herdada, e desta versão".
    derived_from_version_id: Optional[str] = None


class PolicyVersionCommit(BaseModel):
    #: ``{"version": 1, "enrichment": [...]}`` ou a lista crua de regras.
    rules: Any
    commit_message: str = Field(..., min_length=1, max_length=500)
    base_version_id: Optional[str] = Field(None, description=_BASE_VERSION_DOC)


class PolicyVersionRead(BaseModel):
    id: str
    version_number: int
    commit_message: str
    author_user_id: Optional[int] = None
    #: Nome de quem publicou. Vazio quando foi uma conta de serviço.
    author: Optional[str] = None
    created_at: Optional[str] = None
    is_current: bool = False
    summary: Optional[Dict[str, Any]] = None
    #: Só em modelo SINCRONIZADO: filhas que receberam esta versão ao publicar,
    #: e as que ficaram de fora (bloqueadas, sobrescritas). O detalhe por filha
    #: está no ``template-preflight``.
    template_sync_applied: List[int] = Field(default_factory=list)
    template_sync_skipped: List[int] = Field(default_factory=list)


class RollbackRequest(BaseModel):
    version_id: str
    base_version_id: Optional[str] = Field(None, description=_BASE_VERSION_DOC)


class DryRunRequest(BaseModel):
    rules: Any
    #: Envelope de exemplo. Aceita ``{_centralops, normalized, raw}`` completo.
    sample: Dict[str, Any]
    #: Tabelas simuladas ``{nome_da_regra: {chave: {campo: valor}}}`` — permite
    #: testar a política SEM publicar tabela nenhuma.
    tables: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    #: Política ou organização cujas tabelas PUBLICADAS entram no teste. Sem
    #: nenhuma das duas, só o conteúdo de ``tables`` é usado.
    policy_id: Optional[str] = None
    organization_id: Optional[int] = None


class DryRunWrite(BaseModel):
    target: str
    value: Any = None


class DryRunRule(BaseModel):
    """O veredito de UMA regra no teste."""

    rule_id: str
    rule_index: int
    enricher: str
    #: "hit" | "miss" | "not_applicable" | "not_tested" | "error"
    status: str
    #: Código estável do motivo; ``message`` é a frase no idioma da requisição.
    reason: Optional[str] = None
    message: str = ""
    table: Optional[str] = None
    source: Optional[str] = None
    key_path: Optional[str] = None
    #: Valor que saiu do evento de exemplo (o que quem testa enviou).
    key: Optional[str] = None
    written: List[DryRunWrite] = Field(default_factory=list)
    #: Campos do resultado que a linha encontrada não tem.
    missing_fields: List[str] = Field(default_factory=list)


class DryRunResponse(BaseModel):
    ok: bool
    summary: Dict[str, Any]
    enriched: Dict[str, Any]
    hits: Dict[str, int]
    misses: Dict[str, int]
    skipped: Dict[str, int]
    errors: Dict[str, int]
    #: Bytes que o enriquecimento acrescentaria a ESTE evento. É o número que
    #: liga a política ao card de custo — o operador vê o preço antes de publicar.
    bytes_added: int
    #: Uma linha por regra, na ordem da política.
    rules: List[DryRunRule] = Field(default_factory=list)
    #: Organização cujas tabelas entraram no teste; ``None`` se nenhuma entrou.
    organization_id: Optional[int] = None


# ── helpers de escopo ───────────────────────────────────────────────────────

def _db(db: Session = Depends(database.get_session)) -> Session:
    return db


def _resolve_scope(user: models.AppUser) -> tuple[bool, Optional[int]]:
    is_global = has_global_scope(user)
    raw = user.organization_id
    org_id: Optional[int] = int(raw) if raw is not None else None  # type: ignore[arg-type]
    return is_global, (org_id if not is_global else None)


def _resolve_target_org(user: models.AppUser, requested: Optional[int]) -> int:
    """Org do recurso a criar. **Nunca** ``None``: não existe tabela/política global.

    Um CMDB "global" serviria o inventário de um cliente para outro — a feature
    inteira existe para o oposto disso.
    """
    is_global, caller_org = _resolve_scope(user)
    org_id = requested if requested is not None else caller_org
    if org_id is None:
        raise ApiError(
            "enrichment.organization_required",
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            messages={
                "pt": "organization_id é obrigatório: não existe tabela/política de enriquecimento global.",
                "en": "organization_id is required: there is no global enrichment table/policy.",
                "es": "organization_id es obligatorio: no existe tabla/política de enriquecimiento global.",
            },
        )
    if not is_global:
        tenant.require_subtree_access(user, int(org_id))
    return int(org_id)


def _assert_visible(row: Any, user: models.AppUser, kind: str) -> Any:
    """404 (não 403) quando fora do escopo — anti-enumeração, como em rotas."""
    if row is None:
        raise ApiError(
            f"enrichment.{kind}_not_found",
            status.HTTP_404_NOT_FOUND,
            messages={
                "pt": "Recurso de enriquecimento não encontrado.",
                "en": "Enrichment resource not found.",
                "es": "Recurso de enriquecimiento no encontrado.",
            },
        )
    is_global, _ = _resolve_scope(user)
    if not is_global and not tenant.can_access_subtree(user, int(row.organization_id)):
        raise ApiError(
            f"enrichment.{kind}_not_found",
            status.HTTP_404_NOT_FOUND,
            messages={
                "pt": "Recurso de enriquecimento não encontrado.",
                "en": "Enrichment resource not found.",
                "es": "Recurso de enriquecimiento no encontrado.",
            },
        )
    return row


def _visible_org_filter(query, model, user: models.AppUser, db: Session):
    """Filtro de listagem pelo escopo do usuário.

    Usa ``tenant.accessible_org_ids``, cujo contrato é: ``None`` = vê todas;
    ``set()`` = **não vê nenhuma**. O ``set()`` vazio precisa virar filtro
    impossível, não "sem filtro" — inverter isso é o formato clássico do vazamento
    cross-org (um admin escopado sem org enxergando tudo).
    """
    orgs = tenant.accessible_org_ids(user, db)
    if orgs is None:
        return query
    if not orgs:
        return query.filter(model.organization_id.is_(None))  # nenhuma linha
    return query.filter(model.organization_id.in_(sorted(orgs)))


def _encrypt_secret(plaintext: str) -> str:
    """Cifra a credencial. O que vai para o banco é o ciphertext, nunca o claro.

    Mesmo caminho de ``destinations.py`` (``get_default_backend().encrypt(...)``).
    A cifragem acontece SÓ aqui, no servidor: o cliente manda o segredo em claro
    uma única vez e nunca o recebe de volta — o cofre não conhece organização
    (``core.secrets.backend.decrypt(ciphertext)``), então devolver o ciphertext
    deixaria um admin colá-lo noutra org e usar a credencial do vizinho.
    """
    from ..core import secrets as secrets_mod

    return secrets_mod.get_default_backend().encrypt(plaintext)


def _invalid(
    code: str,
    pt: str,
    en: str,
    es: str,
    *,
    field: Optional[str] = None,
    status_code: int = status.HTTP_422_UNPROCESSABLE_ENTITY,
    **params: Any,
) -> ApiError:
    """Recusa com código estável, campo e texto nos três idiomas.

    ``field`` viaja em ``error.details.field`` para a tela marcar o campo certo.
    """
    details = dict(params)
    if field is not None:
        details["field"] = field
    return ApiError(
        code, status_code, messages={"pt": pt, "en": en, "es": es}, params=details
    )


def _policy_problems_error(problems: List[policy_check.PolicyProblem]) -> ApiError:
    """422 com TODOS os problemas da política; a mensagem é a do primeiro."""
    first = problems[0]
    return ApiError(
        first.code,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        messages={loc: _braces(first.message(loc)) for loc in ("pt", "en", "es")},
        params={
            "field": first.field,
            "rule_index": first.rule_index,
            "rule": first.rule,
            "reason": first.reason,
            "problems": [p.as_dict(get_locale()) for p in problems],
        },
    )


def _braces(text: str) -> str:
    """``ApiError`` interpola a mensagem; o texto aqui já está pronto."""
    return text.replace("{", "{{").replace("}", "}}")


def _conflict(
    db: Session,
    user: models.AppUser,
    *,
    code: str,
    versions: Any,
    owner_filter: Any,
    current_version_id: Optional[str],
    pt: str,
    en: str,
    es: str,
) -> ApiError:
    """409 de edição concorrente, dizendo o que está em vigor agora e de quem é."""
    current = (
        db.query(versions).options(defer(_body_column(versions)))
        .filter(versions.id == current_version_id, owner_filter)
        .first()
        if current_version_id
        else None
    )
    author = _author_names(db, [current.author_user_id] if current is not None else [], user)
    return ApiError(
        code,
        status.HTTP_409_CONFLICT,
        messages={"pt": pt, "en": en, "es": es},
        params={
            "current_version_id": str(current.id) if current is not None else None,
            "current_version_number": int(current.version_number) if current is not None else None,
            "author": author.get(current.author_user_id) if current is not None else None,
            "created_at": health.utc_iso(current.created_at) if current is not None else None,
            "commit_message": str(current.commit_message) if current is not None else None,
        },
    )


def _body_column(versions: Any) -> Any:
    """Coluna pesada da versão: até dezenas de MB por linha, nunca listada."""
    return versions.rows if versions is models.EnrichmentTableVersion else versions.rules


def _author_names(
    db: Session, ids: Iterable[Optional[int]], user: models.AppUser
) -> Dict[int, str]:
    """Nome de quem publicou, só quando quem pede administra a organização dele.

    O nome de usuário costuma ser um e-mail, e a filial recebe versões publicadas
    pela matriz ou pela plataforma.
    """
    wanted = {int(i) for i in ids if i is not None}
    if not wanted:
        return {}
    visible = tenant.accessible_org_ids(user, db)
    outside = _tr(
        "administrador da matriz ou da plataforma",
        "parent organization or platform administrator",
        "administrador de la matriz o de la plataforma",
    )
    return {
        int(uid): str(display or username)
        if visible is None or uid == user.id or org_id in visible
        else outside
        for uid, username, display, org_id in db.query(
            models.AppUser.id,
            models.AppUser.username,
            models.AppUser.display_name,
            models.AppUser.organization_id,
        )
        .filter(models.AppUser.id.in_(wanted))
        .all()
    }


def _lock(db: Session, model: Any, row_id: str) -> Any:
    """Relê a linha travada: duas publicações simultâneas passam uma por vez.

    ``populate_existing`` é o que faz a segunda enxergar o ponteiro que a
    primeira acabou de gravar. No SQLite a trava não existe e o índice único da
    versão faz a recusa.
    """
    return (
        db.query(model)
        .filter(model.id == row_id)
        .populate_existing()
        .with_for_update()
        .one()
    )


def _base_changed(payload: BaseModel, current_version_id: Optional[str]) -> bool:
    if "base_version_id" not in payload.model_fields_set:
        return False
    base = getattr(payload, "base_version_id")
    return (base or None) != (str(current_version_id) if current_version_id else None)


# ── catálogo ────────────────────────────────────────────────────────────────

@router.get("/enrichers", response_model=List[EnricherCatalogItem])
def list_enrichers(
    user: models.AppUser = Depends(app_auth.require_admin_user),
) -> List[EnricherCatalogItem]:
    """Catálogo de fontes de enriquecimento. Plugin-driven, zero hardcode no front."""
    return [EnricherCatalogItem(**item) for item in enrich_registry.describe_all()]


# ── tabelas ─────────────────────────────────────────────────────────────────

def _max_table_bytes(db: Session) -> int:
    """Teto em vigor: o da configuração da instalação, que é o que o motor lê."""
    return int(_load_enrich_config(db).max_table_bytes)


def _measure_table_bytes(rows: Dict[str, Any], match_mode: str, key_kind: str) -> int:
    """Tamanho pela MESMA conta do motor, para o aceite aqui valer lá."""
    measure = getattr(enrich_runtime, "measure_table_bytes", None)
    if measure is None:
        return int(estimate_bytes(rows))
    return int(measure(rows, match_mode, key_kind))


def _table_read(
    db: Session,
    row: models.EnrichmentTable,
    *,
    max_bytes: Optional[int] = None,
    index: Optional[Dict[usage.UsageKey, List[Dict[str, Any]]]] = None,
) -> TableRead:
    entry_count = 0
    approx = 0
    if row.current_version_id:
        # Só as colunas de tamanho: ``rows`` tem o arquivo inteiro.
        found = (
            db.query(
                models.EnrichmentTableVersion.entry_count,
                models.EnrichmentTableVersion.approx_bytes,
            )
            .filter(models.EnrichmentTableVersion.id == row.current_version_id)
            .first()
        )
        if found is not None:
            entry_count, approx = int(found[0] or 0), int(found[1] or 0)
    org_id = int(row.organization_id)
    if index is None:
        index = usage.usage_index(db, [org_id])
    return TableRead(
        id=str(row.id),
        organization_id=org_id,
        name=str(row.name),
        description=row.description,
        match_mode=str(row.match_mode),
        key_kind=str(row.key_kind),
        current_version_id=row.current_version_id,
        entry_count=entry_count,
        approx_bytes=approx,
        max_bytes=max_bytes if max_bytes is not None else _max_table_bytes(db),
        used_by=[UsageRead(**u) for u in index.get((org_id, "table", str(row.name)), [])],
    )


# ── fontes configuradas (instâncias de enricher por org) ────────────────────

#: Resultado do teste → texto. O código é gravado junto da resposta do provedor,
#: e a frase é montada na LEITURA: quem testou em português não pode deixar a
#: mensagem em português para quem abre a tela em inglês.
_TEST_TEXTS: Dict[str, Tuple[str, str, str]] = {
    "connected": ("Conexão confirmada.", "Connection confirmed.", "Conexión confirmada."),
    "accepted": (
        "Credencial aceita pelo provedor.",
        "Credential accepted by the provider.",
        "Credencial aceptada por el proveedor.",
    ),
    "rejected": (
        "Credencial recusada pelo provedor.",
        "Credential rejected by the provider.",
        "Credencial rechazada por el proveedor.",
    ),
    "timeout": (
        "O provedor não respondeu a tempo.",
        "The provider did not answer in time.",
        "El proveedor no respondió a tiempo.",
    ),
    "unreachable": (
        "Não foi possível falar com o provedor.",
        "Could not reach the provider.",
        "No se pudo contactar con el proveedor.",
    ),
    "config_invalid": (
        "A configuração da fonte foi recusada.",
        "The source configuration was rejected.",
        "La configuración de la fuente fue rechazada.",
    ),
    "local_base_missing": (
        "O arquivo da base não está neste servidor.",
        "The database file is not on this server.",
        "El archivo de la base no está en este servidor.",
    ),
    "secret_missing": (
        "Esta fonte exige credencial. Informe antes de testar.",
        "This source needs a credential. Enter it before testing.",
        "Esta fuente necesita una credencial. Introdúcela antes de probar.",
    ),
    "unknown_enricher": (
        "Este tipo de fonte não existe nesta instalação.",
        "This source type does not exist in this installation.",
        "Este tipo de fuente no existe en esta instalación.",
    ),
    "failed": (
        "O teste falhou.",
        "The test failed.",
        "La prueba falló.",
    ),
}
_TEST_MARK = "test:"
#: Frases gravadas por versões anteriores, para também saírem no idioma certo.
_LEGACY_TEST_TEXTS = (
    ("Conexão ok.", "connected"),
    ("Credencial aceita pelo provedor.", "accepted"),
    ("Credencial recusada: ", "rejected"),
    ("config recusada: ", "config_invalid"),
)


def _test_text(code: str, detail: Optional[str]) -> str:
    text = _tr(*_TEST_TEXTS.get(code, _TEST_TEXTS["failed"]))
    return f"{text} {detail}" if detail else text


def _test_result(code: str, *, ok: bool, detail: Any = None, **extra: Any) -> SourceTestResult:
    clean = str(detail).strip()[:400] if detail else None
    return SourceTestResult(
        ok=ok, code=code, detail=clean, message=_test_text(code, clean), **extra
    )


def _stored_test(raw: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(código, frase no idioma da requisição)`` do que foi gravado."""
    if not raw:
        return None, None
    if raw.startswith(_TEST_MARK):
        code, _, detail = raw[len(_TEST_MARK):].partition("|")
        return code, _test_text(code, detail or None)
    for prefix, code in _LEGACY_TEST_TEXTS:
        if raw.startswith(prefix):
            return code, _test_text(code, raw[len(prefix):].strip() or None)
    return None, raw


def _last_test_text(row: models.EnrichmentSource, *, private: bool = False) -> str:
    code, message = _stored_test(row.last_test_message)
    return _test_text(code or "failed", None) if private else message or ""


def _source_read(
    db: Session,
    row: Any,
    visible_orgs: Optional[set] = None,
    index: Optional[Dict[usage.UsageKey, List[Dict[str, Any]]]] = None,
) -> SourceRead:
    """Serializa SEM o ``secret_ref``. Ver :class:`SourceRead`."""
    try:
        cfg = json.loads(row.config or "{}")
    except Exception:  # noqa: BLE001 — config torta não pode derrubar a listagem
        cfg = {}
    shared = [o for o in usage.orgs_of_source(db, row) if o != row.organization_id]
    uses = usage.source_uses(db, row, index)
    visible = _only_visible(uses, visible_orgs)
    code, message = _stored_test(getattr(row, "last_test_message", None))
    return SourceRead(
        id=row.id,
        organization_id=row.organization_id,
        name=row.name,
        enricher=row.enricher,
        description=row.description,
        config=cfg,
        secret_configured=bool(row.secret_ref),
        enabled=bool(row.enabled),
        shared_organization_ids=sorted(shared),
        share_with_descendants=bool(getattr(row, "share_with_descendants", False)),
        last_test_at=health.utc_iso(getattr(row, "last_test_at", None)),
        last_test_ok=getattr(row, "last_test_ok", None),
        last_test_message=message,
        last_test_code=code,
        used_by=[UsageRead(**u) for u in visible],
        used_elsewhere=len(visible) < len(uses),
    )


def _only_visible(
    uses: List[Dict[str, Any]], visible_orgs: Optional[set]
) -> List[Dict[str, Any]]:
    """``visible_orgs`` no contrato de ``tenant.accessible_org_ids``: ``None`` vê
    todas, conjunto vazio não vê nenhuma."""
    if visible_orgs is None:
        return list(uses)
    return [u for u in uses if u["organization_id"] in visible_orgs]


def _sync_source_orgs(
    db: Session,
    row: Any,
    user: models.AppUser,
    shared_ids: Optional[List[int]],
) -> None:
    """Reescreve a lista de orgs da fonte. A dona nunca sai.

    Três recusas, nesta ordem:

    1. **Compartilhar exige Enterprise.** Sem ``multi_tenant`` a fonte atende só a
       dona. Não é trava artificial: o escopo de subárvore que faz a matriz
       enxergar as filhas já é EE, então em CE não existe nem como escolhê-las.
    2. **Cada org da lista precisa estar na subárvore de quem edita.** Sem isso um
       admin de MSP compartilharia a própria credencial com um tenant de outra
       árvore, e o join do runtime passaria a servi-la.
    3. **Nome único por org.** O runtime resolve por ``(org, nome)``; duas fontes
       homônimas visíveis para a mesma org tornariam a escolha arbitrária.
    """
    if shared_ids is None:
        return
    wanted = {int(i) for i in shared_ids if int(i) != int(row.organization_id)}

    if wanted and not edition.feature_enabled("multi_tenant"):
        raise _source_sharing_requires_enterprise()

    for org_id in sorted(wanted):
        tenant.require_subtree_access(user, org_id, db)
        clash = (
            db.query(models.EnrichmentSource)
            .join(
                models.EnrichmentSourceOrg,
                models.EnrichmentSourceOrg.source_id == models.EnrichmentSource.id,
            )
            .filter(
                models.EnrichmentSourceOrg.organization_id == org_id,
                models.EnrichmentSource.name == row.name,
                models.EnrichmentSource.id != row.id,
            )
            .first()
        )
        if clash is not None:
            raise _source_name_clash(db, org_id, str(row.name))

    db.query(models.EnrichmentSourceOrg).filter(
        models.EnrichmentSourceOrg.source_id == row.id
    ).delete(synchronize_session=False)
    for org_id in sorted(wanted | {int(row.organization_id)}):
        db.add(models.EnrichmentSourceOrg(source_id=row.id, organization_id=org_id))


def _source_name_clash(db: Session, org_id: int, name: str) -> ApiError:
    org = db.get(models.Organization, org_id)
    return _invalid(
        "enrichment.source_name_clash",
        "A organização {organization} já tem outra fonte chamada {name}.",
        "Organization {organization} already has another source called {name}.",
        "La organización {organization} ya tiene otra fuente llamada {name}.",
        field="shared_organization_ids",
        organization=str(getattr(org, "name", "") or org_id),
        name=name,
    )


def _source_sharing_requires_enterprise() -> ApiError:
    return ApiError(
        "enrichment.source_sharing_requires_enterprise",
        status.HTTP_403_FORBIDDEN,
        messages={
            "pt": "Compartilhar uma fonte entre organizações exige a edição Enterprise. Na Community cada fonte atende uma organização.",
            "en": "Sharing a source across organizations requires the Enterprise edition. In Community each source serves one organization.",
            "es": "Compartir una fuente entre organizaciones requiere la edición Enterprise. En Community cada fuente atiende a una organización.",
        },
    )


def _apply_share_with_descendants(
    db: Session, row: Any, user: models.AppUser, flag: Optional[bool]
) -> None:
    """Liga/desliga "toda a subárvore" e materializa as filhas de HOJE.

    As de amanhã entram pelo gancho de criação de org
    (``inheritance.on_org_attached``). Cada filha passa pelo mesmo
    ``require_subtree_access`` da lista manual: o flag não é atalho para fora
    do alcance de quem edita.
    """
    if flag is None:
        return
    if flag and not edition.feature_enabled("multi_tenant"):
        raise _source_sharing_requires_enterprise()
    row.share_with_descendants = bool(flag)
    if not flag:
        return
    descendants = inheritance.descendant_org_ids(db, int(row.organization_id))
    for org_id in descendants:
        tenant.require_subtree_access(user, org_id, db)
    try:
        inheritance.share_source_with(db, row, descendants, strict=True)
    except inheritance.SourceNameClash as exc:
        raise _source_name_clash(db, exc.org_id, exc.name) from exc


def _config_reason(error: Dict[str, Any]) -> Tuple[str, str, str]:
    """Motivo de um campo recusado, nos três idiomas.

    O pydantic só fala inglês, e as frases dos validadores dos enrichers só
    português. As recusas comuns são traduzidas; as demais saem como vieram.
    """
    kind = str(error.get("type") or "")
    ctx = error.get("ctx") or {}
    if kind in ("missing", "string_too_short"):
        return "Preencha este campo.", "Fill in this field.", "Completa este campo."
    if kind == "string_too_long":
        n = ctx.get("max_length")
        return f"Use até {n} caracteres.", f"Use up to {n} characters.", f"Usa hasta {n} caracteres."
    for key, pt, en, es in (
        ("ge", "no mínimo", "at least", "como mínimo"),
        ("gt", "maior que", "greater than", "mayor que"),
        ("le", "no máximo", "at most", "como máximo"),
        ("lt", "menor que", "less than", "menor que"),
    ):
        if key in ctx:
            n = ctx[key]
            return f"O valor precisa ser {pt} {n}.", f"The value must be {en} {n}.", f"El valor debe ser {es} {n}."
    if kind in ("enum", "literal_error"):
        allowed = ctx.get("expected", "")
        return f"Valores aceitos: {allowed}.", f"Accepted values: {allowed}.", f"Valores aceptados: {allowed}."
    if kind.startswith(("int_", "float_")):
        return "Informe um número.", "Enter a number.", "Introduce un número."
    if kind.startswith("bool_"):
        return "Informe sim ou não.", "Enter yes or no.", "Introduce sí o no."
    if kind == "extra_forbidden":
        return "Este campo não existe nesta fonte.", "This source has no such field.", "Esta fuente no tiene este campo."
    raw = str(error.get("msg") or "").removeprefix("Value error, ")
    return raw, raw, raw


def _validate_source_config(enricher: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Valida a config contra o ``config_schema`` do enricher — 422 no commit.

    Validar aqui, e não no ciclo, é o que faz uma URL inválida ou um campo
    obrigatório ausente falharem para QUEM ESCREVEU a config. O mesmo schema
    aplica o guard de egresso (``normalize_service_url`` no validator de ``url``
    do OpenCTI), então SSRF é recusado antes de virar linha no banco.
    """
    try:
        reg = enrich_registry.require(enricher)
    except Exception as exc:  # noqa: BLE001
        raise _invalid(
            "enrichment.unknown_enricher",
            "O tipo de fonte {enricher} não existe nesta instalação.",
            "The source type {enricher} does not exist in this installation.",
            "El tipo de fuente {enricher} no existe en esta instalación.",
            field="enricher",
            enricher=enricher,
        ) from exc
    # Defesa em profundidade: a credencial entra SÓ pelo campo ``secret``, que o
    # servidor cifra. Se um enricher (ou um plugin EE amanhã) reintroduzir um
    # ``*_secret_ref`` no schema, aceitá-lo pela config reabriria o buraco
    # cross-tenant — ``core.secrets`` decifra qualquer ciphertext sem olhar org,
    # então o admin da Org A colaria o blob da Org B e usaria a credencial dela.
    offending = sorted(k for k in cfg if "secret" in k.lower())
    if offending:
        raise _invalid(
            "enrichment.secret_in_config",
            "A credencial não pode vir na configuração ({fields}). Use o campo próprio, que o servidor cifra.",
            "The credential cannot be sent in the configuration ({fields}). Use its own field, which the server encrypts.",
            "La credencial no puede ir en la configuración ({fields}). Usa el campo propio, que el servidor cifra.",
            field="secret",
            fields=", ".join(offending),
        )
    schema = getattr(reg, "config_schema", None)
    if schema is None:
        return dict(cfg)
    try:
        return schema(**cfg).model_dump(mode="json")
    except ValidationError as exc:
        problems = [
            {
                "field": ".".join(str(p) for p in e.get("loc") or ()),
                "message": _tr(*_config_reason(e)),
            }
            for e in exc.errors()
        ]
        first = problems[0]
        raise _invalid(
            "enrichment.invalid_source_config",
            "O campo {name} da fonte não é válido. {detail}",
            "The source field {name} is not valid. {detail}",
            "El campo {name} de la fuente no es válido. {detail}",
            field=f"config.{first['field']}" if first["field"] else "config",
            name=first["field"] or "?",
            detail=first["message"],
            problems=problems,
        ) from exc
    except Exception as exc:  # noqa: BLE001 — guard de egresso fora do pydantic
        raise _invalid(
            "enrichment.invalid_source_config",
            "A configuração da fonte não é válida: {detail}",
            "The source configuration is not valid: {detail}",
            "La configuración de la fuente no es válida: {detail}",
            field="config",
            detail=str(exc),
        ) from exc


def _config_origins(enricher: str, cfg: Dict[str, Any]) -> frozenset:
    """Endereços (esquema, host e porta) para onde esta config manda a credencial.

    Passa pelo esquema do enricher para os valores padrão contarem: trocar "sem
    endereço" (o do provedor) por um endereço próprio também é trocar o destino.
    """
    reg = enrich_registry.get(enricher)
    schema = getattr(reg, "config_schema", None)
    values = dict(cfg)
    if schema is not None:
        try:
            values = schema(**cfg).model_dump(mode="json")
        except Exception:  # noqa: BLE001 — quem valida é o salvamento
            values = dict(cfg)
    origins = set()
    for value in values.values():
        if not isinstance(value, str) or "://" not in value:
            continue
        try:
            parts = urlsplit(value.strip())
            port = parts.port or {"http": 80, "https": 443}.get(parts.scheme.lower())
        except ValueError:
            origins.add((value, None, None))
            continue
        origins.add((parts.scheme.lower(), (parts.hostname or "").lower(), port))
    return frozenset(origins)


def _require_secret_for_new_address(
    row: models.EnrichmentSource, cfg: Dict[str, Any], *, enricher: Optional[str] = None
) -> None:
    """A credencial guardada só vai para o endereço com que foi cadastrada.

    Endereço novo (ou outro provedor) exige digitá-la de novo: quem edita a
    fonte pode não ser quem conhece o segredo.
    """
    try:
        saved = json.loads(row.config or "{}")
    except json.JSONDecodeError:
        saved = {}
    same_provider = enricher is None or enricher == str(row.enricher)
    if same_provider and _config_origins(str(row.enricher), cfg) == _config_origins(
        str(row.enricher), saved
    ):
        return
    raise _invalid(
        "enrichment.secret_required_for_new_address",
        "O endereço da fonte mudou. Informe a credencial de novo para usá-la nele.",
        "The source address changed. Enter the credential again to use it there.",
        "La dirección de la fuente cambió. Introduce la credencial de nuevo para usarla allí.",
        field="secret",
    )


@router.get("/sources", response_model=List[SourceRead])
def list_sources(
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> List[SourceRead]:
    q = _visible_org_filter(db.query(models.EnrichmentSource), models.EnrichmentSource, user, db)
    rows = q.order_by(models.EnrichmentSource.name).all()
    index = usage.usage_index(db) if rows else {}
    visible_orgs = tenant.accessible_org_ids(user, db)
    return [_source_read(db, r, visible_orgs, index) for r in rows]


class SourceOption(BaseModel):
    """Fonte que uma regra da organização pode citar, própria ou herdada."""

    name: str
    enricher: str
    enabled: bool
    inherited: bool = False
    last_test_ok: Optional[bool] = None


@router.get("/source-options", response_model=List[SourceOption])
def list_source_options(
    organization_id: Optional[int] = Query(default=None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> List[SourceOption]:
    """O que o editor oferece em "Fonte": só o que o motor encontraria aqui.

    A listagem de fontes não serve para isto: mostra as de todas as organizações
    do usuário e esconde a herdada de quem administra só a filha. Da herdada sai
    o nome e o tipo, nunca o endereço: ela é configuração de outra organização.
    """
    org_id = _resolve_target_org(user, organization_id)
    return [
        SourceOption(
            name=name,
            enricher=str(row.enricher),
            enabled=bool(row.enabled),
            inherited=int(row.organization_id) != org_id,
            last_test_ok=row.last_test_ok,
        )
        for name, row in sorted(inheritance.resolve_sources(db, org_id).items())
    ]


@router.post("/sources", response_model=SourceRead, status_code=status.HTTP_201_CREATED)
def create_source(
    payload: SourceCreate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SourceRead:
    org_id = _resolve_target_org(user, payload.organization_id)
    exists = (
        db.query(models.EnrichmentSource)
        .filter(
            models.EnrichmentSource.organization_id == org_id,
            models.EnrichmentSource.name == payload.name,
        )
        .first()
    )
    if exists is not None:
        raise _invalid(
            "enrichment.source_exists",
            "Nesta organização já existe uma fonte chamada {name}.",
            "A source called {name} already exists in this organization.",
            "Ya existe una fuente llamada {name} en esta organización.",
            field="name",
            name=payload.name,
        )
    cfg = _validate_source_config(payload.enricher, payload.config)
    reg = enrich_registry.require(payload.enricher)
    if getattr(reg, "required_secrets", ()) and not payload.secret:
        raise _invalid(
            "enrichment.secret_required",
            "Esta fonte precisa de credencial ({names}).",
            "This source needs a credential ({names}).",
            "Esta fuente necesita una credencial ({names}).",
            field="secret",
            names=", ".join(reg.required_secrets),
        )
    row = models.EnrichmentSource(
        organization_id=org_id,
        name=payload.name,
        enricher=payload.enricher,
        description=payload.description,
        config=json.dumps(cfg),
        secret_ref=_encrypt_secret(payload.secret) if payload.secret else None,
        enabled=payload.enabled,
    )
    db.add(row)
    db.flush()  # precisa do id antes de gravar a lista de orgs
    _sync_source_orgs(db, row, user, payload.shared_organization_ids)
    _apply_share_with_descendants(db, row, user, payload.share_with_descendants or None)
    db.commit()
    db.refresh(row)
    return _source_read(db, row, tenant.accessible_org_ids(user, db))


@router.patch("/sources/{source_id}", response_model=SourceRead)
def update_source(
    source_id: str,
    payload: SourceUpdate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SourceRead:
    row = _assert_visible(db.get(models.EnrichmentSource, source_id), user, "source")
    # Travada até o commit: um pedido que troca o segredo e outro que troca só o
    # endereço, juntos, mandariam o segredo novo para o endereço do segundo.
    row = _lock(db, models.EnrichmentSource, str(row.id))
    if payload.description is not None:
        row.description = payload.description
    if payload.config is not None:
        cfg = _validate_source_config(row.enricher, payload.config)
        if payload.secret is None and row.secret_ref:
            _require_secret_for_new_address(row, cfg)
        if json.dumps(cfg, sort_keys=True) != json.dumps(
            _json_object(row.config), sort_keys=True
        ):
            _forget_source_test(row)
        row.config = json.dumps(cfg)
    if payload.secret is not None:
        # "" = remover explicitamente; None (ausente) = manter o que já está lá.
        row.secret_ref = _encrypt_secret(payload.secret) if payload.secret else None
        _forget_source_test(row)
    if payload.enabled is not None:
        row.enabled = payload.enabled
    _sync_source_orgs(db, row, user, payload.shared_organization_ids)
    flag = payload.share_with_descendants
    if flag is None and payload.shared_organization_ids is not None and row.share_with_descendants:
        # A lista manual acabou de ser REESCRITA; com "toda a subárvore" ligado,
        # as filhas precisam voltar, senão editar a lista desligaria o flag na
        # prática sem mudar o que a tela mostra.
        flag = True
    _apply_share_with_descendants(db, row, user, flag)
    db.commit()
    db.refresh(row)
    return _source_read(db, row, tenant.accessible_org_ids(user, db))


def _json_object(raw: Optional[str]) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _forget_source_test(row: models.EnrichmentSource) -> None:
    """Endereço ou credencial mudou: o resultado antigo descrevia outra fonte."""
    row.last_test_at = None
    row.last_test_ok = None
    row.last_test_message = None


@router.post("/sources/{source_id}/test", response_model=SourceTestResult)
def test_source(
    source_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SourceTestResult:
    """Sonda a fonte de verdade: credencial, endpoint e formato do retorno.

    Existe porque hoje a única forma de descobrir que a chave está errada é ver
    eventos saindo sem contexto, horas depois, no destino. O erro do provedor
    (401, DNS, TLS, schema GraphQL divergente) fica no log do worker, longe de
    quem cadastrou a credencial.

    Roda em modo REDUZIDO: uma página, poucos registros. Não toca em tráfego
    real, então é seguro apertar o botão quantas vezes quiser.

    **Persiste o VEREDITO** (nunca a credencial) em ``last_test_*``. Sem isso,
    "testar" seria um gesto efêmero: a lista de fontes não teria como distinguir
    uma fonte nunca testada de uma que falhou, que são situações com ações
    opostas. A gravação acontece em TODOS os caminhos de saída — por isso a
    sondagem vive numa função interna e o handler grava o que ela devolveu; um
    ``return`` novo no meio do corpo, no formato anterior, sairia sem gravar e
    ninguém notaria.
    """
    row = _assert_visible(db.get(models.EnrichmentSource, source_id), user, "source")
    result = _probe_source(row)
    _record_source_test(db, row, result)
    return result


def _record_source_test(
    db: Session, row: models.EnrichmentSource, result: SourceTestResult
) -> None:
    """Grava o veredito da sondagem. Best-effort: o resultado importa mais."""
    try:
        row.last_test_at = datetime.utcnow()
        row.last_test_ok = bool(result.ok)
        # Truncada: a mensagem do provedor pode vir com um corpo inteiro de erro,
        # e isto é lido numa célula de tabela.
        row.last_test_message = (
            f"{_TEST_MARK}{result.code}|{result.detail or ''}" if result.code else result.message
        )[:500] or None
        db.commit()
    except Exception:  # noqa: BLE001 — defensivo
        logger.debug("enrich: falha ao gravar resultado do teste", exc_info=True)
        db.rollback()


def _probe_source(row: models.EnrichmentSource) -> SourceTestResult:
    """Sonda uma fonte JÁ GRAVADA, com a credencial que está no banco."""
    try:
        cfg = json.loads(row.config or "{}")
    except Exception as exc:  # noqa: BLE001
        return _test_result("config_invalid", ok=False, detail=exc)
    return _probe(
        enricher=str(row.enricher),
        cfg=cfg,
        secret_ref=row.secret_ref,
        organization_id=int(row.organization_id),
    )


def _probe(
    *,
    enricher: str,
    cfg: Dict[str, Any],
    secret_ref: Optional[str],
    organization_id: int,
) -> SourceTestResult:
    """A sondagem em si. Sem I/O de banco — só devolve o veredito.

    Recebe o ``secret_ref`` (ciphertext) em vez da linha porque o mesmo caminho
    serve à sonda de RASCUNHO, em que a credencial acabou de ser digitada e
    ainda não existe linha nenhuma. Cifrar o rascunho em memória, em vez de
    passar o texto claro adiante, mantém uma única forma de segredo circulando
    no servidor — o enricher recebe sempre um ciphertext e decifra do mesmo
    jeito, esteja ele salvo ou não.
    """
    import asyncio
    import time

    try:
        reg = enrich_registry.require(enricher)
    except Exception:  # noqa: BLE001
        return _test_result("unknown_enricher", ok=False)

    # Sondagem barata: 1 página curta. Sem isto, "testar" numa instância grande
    # baixaria a base inteira e o botão viraria um DoS contra o próprio cliente.
    probe_cfg = dict(cfg)
    probe_cfg.setdefault("page_size", 5)
    probe_cfg["max_pages"] = 1

    ctx = EnrichContext(
        organization_id=int(organization_id),
        config=probe_cfg,
        secret_ref=secret_ref,
    )
    started = time.monotonic()
    try:
        instance = reg.factory(probe_cfg)
    except Exception as exc:  # noqa: BLE001 — ValidationError do config_schema
        return _test_result("config_invalid", ok=False, detail=exc)

    try:
        if hasattr(instance, "load"):
            table = asyncio.run(instance.load(ctx))
            rows = getattr(table, "_rows", {}) or {}
            first = next(iter(rows.items()), None)
            return _test_result(
                "connected",
                ok=True,
                sample_count=len(rows),
                sample={first[0]: first[1]} if first else None,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
        # Enricher remoto: resolve uma chave sabidamente inexistente. O que
        # importa é a credencial ser aceita, não haver resultado.
        probe_key = "8.8.8.8"
        resolved = asyncio.run(instance.resolve([probe_key], ctx))
        return _test_result(
            "accepted",
            ok=True,
            sample_count=len(resolved or {}),
            sample={probe_key: (resolved or {}).get(probe_key)},
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
    except PermissionError as exc:
        return _test_result("rejected", ok=False, detail=exc)
    except FileNotFoundError as exc:
        return _test_result("local_base_missing", ok=False, detail=exc)
    except Exception as exc:  # noqa: BLE001 — o motivo real ajuda mais que 500
        return _test_result(
            _failure_code(exc),
            ok=False,
            detail=f"{type(exc).__name__}: {exc}",
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )


def _failure_code(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "timeout"
    if "connect" in name or "network" in name or isinstance(exc, ConnectionError):
        return "unreachable"
    return "failed"


class SourceTestDraftRequest(BaseModel):
    """Sonda uma fonte que AINDA NÃO EXISTE, com o que está no formulário.

    Sem isto, o único jeito de descobrir que a chave está errada era salvar,
    esperar o ciclo e ler a aba de Execução — ou seja, o operador só sabia que
    errou depois de a credencial já estar gravada e a política já publicada.
    """

    enricher: str = Field(..., min_length=1, max_length=120)
    organization_id: Optional[int] = None
    config: Dict[str, Any] = Field(default_factory=dict)
    #: Texto claro, usado UMA vez e nunca persistido. ``None`` com
    #: ``source_id`` preenchido reaproveita a credencial já gravada, para o
    #: operador testar sem redigitar.
    secret: Optional[str] = Field(None, max_length=8192)
    #: Quando informado, a credencial gravada nesta fonte é usada como fallback.
    source_id: Optional[str] = None


@router.post("/sources/test-draft", response_model=SourceTestResult)
def test_source_draft(
    payload: SourceTestDraftRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SourceTestResult:
    """Testa ANTES de salvar. Não grava nada — nem a fonte, nem o veredito.

    O veredito não é persistido de propósito: ``last_test_*`` descreve o estado
    de uma fonte que existe, e um rascunho não tem estado a descrever. Gravar
    aqui faria a lista mostrar "testada com sucesso" para uma configuração que
    o operador abandonou sem salvar.
    """
    org_id = _resolve_target_org(user, payload.organization_id)

    secret_ref: Optional[str] = None
    if payload.secret:
        # Cifra o rascunho em memória: o caminho de sondagem recebe sempre um
        # ciphertext, esteja a fonte salva ou não. Nada é gravado.
        secret_ref = _encrypt_secret(payload.secret)
    elif payload.source_id:
        row = _assert_visible(
            db.get(models.EnrichmentSource, payload.source_id), user, "source"
        )
        secret_ref = row.secret_ref
        if secret_ref:
            _require_secret_for_new_address(
                row, dict(payload.config or {}), enricher=payload.enricher
            )

    reg = enrich_registry.get(payload.enricher)
    if reg is not None and getattr(reg, "required_secrets", ()) and not secret_ref:
        return _test_result(
            "secret_missing", ok=False, detail=f"({', '.join(reg.required_secrets)})"
        )

    return _probe(
        enricher=payload.enricher,
        cfg=dict(payload.config or {}),
        secret_ref=secret_ref,
        organization_id=org_id,
    )


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source(
    source_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> None:
    row = _assert_visible(db.get(models.EnrichmentSource, source_id), user, "source")
    # Mesma disciplina do delete de tabela: apagar uma fonte em uso quebraria a
    # regra em silêncio a cada ciclo, e o operador só descobriria pelo evento sem
    # contexto no destino.
    users = _policies_referencing_source(db, row.organization_id, row.name)
    uses = usage.source_uses(db, row)
    elsewhere = [u for u in uses if u["organization_id"] != int(row.organization_id)]
    if elsewhere:
        # A fonte compartilhada some de TODAS as organizações de uma vez, e quem
        # apaga pode nem saber que a filha depende dela.
        raise _source_used_by_children(db, row, user, elsewhere)
    if users:
        raise _invalid(
            "enrichment.source_in_use",
            "A fonte {name} é usada por: {policies}. Tire-a das regras antes de apagar.",
            "Source {name} is used by: {policies}. Remove it from the rules before deleting.",
            "La fuente {name} la usan: {policies}. Quítala de las reglas antes de eliminarla.",
            name=str(row.name),
            policies=", ".join(users),
        )
    db.delete(row)
    db.commit()


def _source_used_by_children(
    db: Session, row: models.EnrichmentSource, user: models.AppUser, uses: List[Dict[str, Any]]
) -> ApiError:
    """409 com quem usa. Organização fora do alcance entra só como "outra"."""
    visible = _only_visible(uses, tenant.accessible_org_ids(user, db))
    names = {
        int(o.id): str(o.name)
        for o in db.query(models.Organization)
        .filter(models.Organization.id.in_([u["organization_id"] for u in visible] or [0]))
        .all()
    }
    listed = ", ".join(
        f"{names.get(u['organization_id'], u['organization_id'])} ({u['policy_name']})"
        for u in visible
    )
    hidden = len(visible) < len(uses)
    extra = {
        "pt": "uma organização fora do seu acesso",
        "en": "an organization outside your access",
        "es": "una organización fuera de tu acceso",
    }
    who = {
        loc: " + ".join(x for x in (listed, text if hidden else "") if x)
        for loc, text in extra.items()
    }
    return ApiError(
        "enrichment.source_in_use_by_children",
        status.HTTP_409_CONFLICT,
        messages={
            "pt": f"Não dá para apagar: a fonte compartilhada ainda é usada por {_braces(who['pt'])}.",
            "en": f"Cannot delete: the shared source is still used by {_braces(who['en'])}.",
            "es": f"No se puede eliminar: la fuente compartida todavía la usa {_braces(who['es'])}.",
        },
        params={"used_by": visible, "used_elsewhere": hidden},
    )


@router.get("/tables", response_model=List[TableRead])
def list_tables(
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> List[TableRead]:
    q = _visible_org_filter(db.query(models.EnrichmentTable), models.EnrichmentTable, user, db)
    rows = q.order_by(models.EnrichmentTable.name).all()
    if not rows:
        return []
    index = usage.usage_index(db, {int(r.organization_id) for r in rows})
    max_bytes = _max_table_bytes(db)
    return [_table_read(db, r, max_bytes=max_bytes, index=index) for r in rows]


@router.post("/tables", response_model=TableRead, status_code=status.HTTP_201_CREATED)
def create_table(
    payload: TableCreate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TableRead:
    org_id = _resolve_target_org(user, payload.organization_id)
    exists = (
        db.query(models.EnrichmentTable)
        .filter(
            models.EnrichmentTable.organization_id == org_id,
            models.EnrichmentTable.name == payload.name,
        )
        .first()
    )
    if exists is not None:
        raise _invalid(
            "enrichment.table_exists",
            "Nesta organização já existe uma tabela chamada {name}.",
            "A table called {name} already exists in this organization.",
            "Ya existe una tabla llamada {name} en esta organización.",
            field="name",
            name=payload.name,
        )
    row = models.EnrichmentTable(
        organization_id=org_id,
        name=payload.name,
        description=payload.description,
        match_mode=payload.match_mode,
        key_kind=payload.key_kind,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _table_read(db, row)


@router.get("/tables/{table_id}", response_model=TableRead)
def get_table(
    table_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TableRead:
    row = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    return _table_read(db, row)


@router.delete("/tables/{table_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_table(
    table_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> None:
    row = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    # Recusa deletar tabela EM USO: a política referencia por NOME, então apagar
    # transformaria a regra num erro de carga silencioso a cada ciclo.
    in_use = _policies_referencing_table(db, int(row.organization_id), str(row.name))
    if in_use:
        raise _invalid(
            "enrichment.table_in_use",
            "A tabela {name} é referenciada por: {policies}. Tire-a das regras antes de apagar.",
            "Table {name} is used by: {policies}. Remove it from the rules before deleting.",
            "La tabla {name} la usan: {policies}. Quítala de las reglas antes de eliminarla.",
            name=str(row.name),
            policies=", ".join(in_use),
        )
    db.delete(row)
    db.commit()


def _policies_referencing_source(db: Session, org_id: int, source_name: str) -> List[str]:
    """Nomes das políticas cuja versão VIGENTE cita a fonte configurada."""
    return _policies_referencing_field(db, org_id, "source", source_name)


def _policies_referencing_table(db: Session, org_id: int, table_name: str) -> List[str]:
    """Nomes das políticas cuja versão VIGENTE referencia a tabela."""
    return _policies_referencing_field(db, org_id, "table", table_name)


def _policies_referencing_field(
    db: Session, org_id: int, field: str, value: str
) -> List[str]:
    """Políticas da org cuja versão vigente tem alguma regra com ``field == value``.

    O filtro por ``organization_id`` não é otimização: uma política de OUTRA org
    que cite o mesmo nome não pode contar como "em uso" aqui, senão o delete
    passaria a vazar a existência de recurso alheio pela mensagem de erro.
    """
    names: List[str] = []
    policies = (
        db.query(models.EnrichmentPolicy)
        .filter(models.EnrichmentPolicy.organization_id == org_id)
        .all()
    )
    for p in policies:
        if not p.current_version_id:
            continue
        v = (
            db.query(models.EnrichmentPolicyVersion)
            .filter(models.EnrichmentPolicyVersion.id == p.current_version_id)
            .first()
        )
        if v is None:
            continue
        try:
            doc = json.loads(v.rules or "{}")
        except json.JSONDecodeError:
            continue
        rules = doc.get("enrichment", doc) if isinstance(doc, dict) else doc
        if isinstance(rules, list) and any(
            isinstance(r, dict) and r.get(field) == value for r in rules
        ):
            names.append(str(p.name))
    return names


@router.get("/tables/{table_id}/versions", response_model=List[TableVersionRead])
def list_table_versions(
    table_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
    limit: int = Query(50, ge=1, le=500),
) -> List[TableVersionRead]:
    table = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    rows = (
        db.query(models.EnrichmentTableVersion)
        .options(defer(models.EnrichmentTableVersion.rows))
        .filter(models.EnrichmentTableVersion.table_id == table.id)
        .order_by(models.EnrichmentTableVersion.version_number.desc())
        .limit(limit)
        .all()
    )
    authors = _author_names(db, [v.author_user_id for v in rows], user)
    return [
        TableVersionRead(
            id=str(v.id),
            version_number=int(v.version_number),
            entry_count=int(v.entry_count or 0),
            approx_bytes=int(v.approx_bytes or 0),
            commit_message=str(v.commit_message),
            author_user_id=v.author_user_id,
            author=authors.get(v.author_user_id),
            created_at=health.utc_iso(v.created_at),
            is_current=(str(v.id) == str(table.current_version_id)),
        )
        for v in rows
    ]


@router.post(
    "/tables/{table_id}/versions",
    response_model=TableVersionRead,
    status_code=status.HTTP_201_CREATED,
)
def commit_table_version(
    table_id: str,
    payload: TableVersionCommit,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TableVersionRead:
    """Publica uma versão e aponta ``current_version_id`` para ela.

    Quatro gates ANTES de gravar — a alternativa é o worker recusar a tabela num
    log que ninguém lê, horas depois do upload:

    1. teto de linhas;
    2. teto de bytes (``ENRICH_MAX_TABLE_BYTES``) — o mesmo que o runtime aplica;
    3. valor de linha tem de ser objeto (``{campo: valor}``);
    4. em ``match_mode="cidr"``, as chaves são validadas e as inválidas CONTADAS.
       Não recusa o arquivo: 3 erros de digitação não podem derrubar 49.997 linhas.
    """
    table = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")

    rows = payload.rows
    if len(rows) > MAX_TABLE_ROWS:
        raise _invalid(
            "enrichment.table_too_many_rows",
            "O arquivo tem {count} linhas e o limite é {limit}.",
            "The file has {count} rows and the limit is {limit}.",
            "El archivo tiene {count} filas y el límite es {limit}.",
            field="rows",
            count=len(rows),
            limit=MAX_TABLE_ROWS,
        )
    bad_value = next(
        (k for k, v in rows.items() if not isinstance(v, dict)), None
    )
    if bad_value is not None:
        raise _invalid(
            "enrichment.table_row_not_object",
            "A linha {key} não tem campos: o valor precisa ser um objeto.",
            "Row {key} has no fields: its value must be an object.",
            "La fila {key} no tiene campos: su valor debe ser un objeto.",
            field="rows",
            key=str(bad_value),
        )

    invalid = 0
    if str(table.match_mode) == "cidr":
        invalid = sum(1 for k in rows if parse_network(str(k)) is None)
        if invalid and invalid == len(rows):
            raise _invalid(
                "enrichment.table_no_valid_cidr",
                "Nenhuma chave é um endereço de rede (CIDR) válido. Confira o arquivo.",
                "No key is a valid network address (CIDR). Check the file.",
                "Ninguna clave es una dirección de red (CIDR) válida. Revisa el archivo.",
                field="rows",
            )

    approx = _measure_table_bytes(rows, str(table.match_mode), str(table.key_kind))
    max_bytes = _max_table_bytes(db)
    if approx > max_bytes:
        raise _invalid(
            "enrichment.table_too_big",
            "A tabela ocuparia {size} MB na memória e o limite desta instalação é {limit} MB. "
            "Reduza o arquivo ou peça ao administrador para aumentar o limite.",
            "The table would take {size} MB of memory and the limit of this installation is {limit} MB. "
            "Reduce the file or ask the administrator to raise the limit.",
            "La tabla ocuparía {size} MB en memoria y el límite de esta instalación es {limit} MB. "
            "Reduce el archivo o pide al administrador que aumente el límite.",
            field="rows",
            size=round(approx / 1_048_576, 1),
            limit=round(max_bytes / 1_048_576, 1),
            approx_bytes=approx,
            max_bytes=max_bytes,
        )

    table = _lock(db, models.EnrichmentTable, str(table.id))
    if _base_changed(payload, table.current_version_id):
        raise _table_conflict(db, user, table)
    last = (
        db.query(models.EnrichmentTableVersion.version_number)
        .filter(models.EnrichmentTableVersion.table_id == table.id)
        .order_by(models.EnrichmentTableVersion.version_number.desc())
        .first()
    )
    version = models.EnrichmentTableVersion(
        table_id=table.id,
        version_number=(int(last.version_number) + 1) if last else 1,
        rows=json.dumps(rows, sort_keys=True, separators=(",", ":")),
        entry_count=len(rows) - invalid,
        approx_bytes=approx,
        # NUNCA o id cru: service account tem id NEGATIVO inexistente em app_users
        # (FK violation + auditoria perdida).
        author_user_id=app_auth.persistable_user_id(user),
        commit_message=payload.commit_message,
    )
    db.add(version)
    try:
        db.flush()
        table.current_version_id = version.id
        db.commit()
    except IntegrityError:
        # Outra publicação ficou com o mesmo número de versão no meio do caminho.
        db.rollback()
        raise _table_conflict(db, user, db.get(models.EnrichmentTable, table_id)) from None
    db.refresh(version)
    return TableVersionRead(
        id=str(version.id),
        version_number=int(version.version_number),
        entry_count=int(version.entry_count),
        approx_bytes=int(version.approx_bytes),
        commit_message=str(version.commit_message),
        author_user_id=version.author_user_id,
        author=_author_names(db, [version.author_user_id], user).get(version.author_user_id),
        created_at=health.utc_iso(version.created_at),
        is_current=True,
        invalid_rows=invalid,
    )


def _table_conflict(
    db: Session, user: models.AppUser, table: models.EnrichmentTable
) -> ApiError:
    versions = models.EnrichmentTableVersion
    return _conflict(
        db,
        user,
        code="enrichment.stale_base",
        versions=versions,
        owner_filter=versions.table_id == table.id,
        current_version_id=table.current_version_id,
        pt="Outra pessoa publicou esta tabela enquanto você editava. Nada foi gravado.",
        en="Someone else published this table while you were editing. Nothing was saved.",
        es="Otra persona publicó esta tabla mientras editabas. No se guardó nada.",
    )


@router.get("/tables/{table_id}/fields", response_model=TableFieldsRead)
def get_table_fields(
    table_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TableFieldsRead:
    """Campos das linhas publicadas, para o editor sugerir em vez de adivinhar.

    Campo digitado errado publica sem erro e grava nada no evento. A lista sai
    de todas as linhas porque inventário exportado costuma ter coluna só em
    parte delas.
    """
    table = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    version = (
        db.get(models.EnrichmentTableVersion, table.current_version_id)
        if table.current_version_id
        else None
    )
    fields: Dict[str, None] = {}
    for value in _json_object(version.rows if version is not None else None).values():
        if isinstance(value, dict):
            fields.update(dict.fromkeys(str(k) for k in value))
    return TableFieldsRead(
        table_id=str(table.id),
        entry_count=int(version.entry_count or 0) if version is not None else 0,
        fields=list(fields),
    )


@router.get("/tables/{table_id}/versions/{version_id}")
def get_table_version(
    table_id: str,
    version_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> Dict[str, Any]:
    """Conteúdo CRU de uma versão de tabela.

    Irmão de ``get_policy_version`` e existe pela mesma razão: a listagem de
    versões devolve metadado (contagem, bytes, autor), não o corpo. Sem o corpo,
    a importação não consegue diferenciar o arquivo novo contra o que está
    valendo — e publicar SUBSTITUI a versão inteira, então o operador não teria
    como perceber que exportou o arquivo errado antes de as chaves sumirem.

    O filtro por ``table_id`` além do id da versão não é redundante: sem ele o
    id da versão viraria IDOR entre tabelas, e portanto entre organizações, já
    que a visibilidade foi checada na TABELA.
    """
    table = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    version = (
        db.query(models.EnrichmentTableVersion)
        .filter(
            models.EnrichmentTableVersion.id == version_id,
            models.EnrichmentTableVersion.table_id == table.id,
        )
        .first()
    )
    if version is None:
        raise ApiError(
            "enrichment.version_not_found",
            status.HTTP_404_NOT_FOUND,
            messages={
                "pt": "Versão não encontrada nesta tabela.",
                "en": "Version not found in this table.",
                "es": "Versión no encontrada en esta tabla.",
            },
        )
    try:
        rows = json.loads(version.rows or "{}")
    except Exception:  # noqa: BLE001 — corpo corrompido não derruba a tela
        rows = {}
    return {
        "id": version.id,
        "version_number": version.version_number,
        "entry_count": version.entry_count,
        "approx_bytes": version.approx_bytes,
        "rows": rows,
    }


@router.post("/tables/{table_id}/rollback", response_model=TableRead)
def rollback_table(
    table_id: str,
    payload: RollbackRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TableRead:
    """Re-aponta ``current_version_id`` para uma versão anterior.

    Não cria versão nova nem reescreve nada: o histórico é append-only, e é isso
    que faz o ponto-no-tempo do backfill continuar correto depois de um rollback.
    """
    table = _assert_visible(db.get(models.EnrichmentTable, table_id), user, "table")
    target = (
        db.query(models.EnrichmentTableVersion)
        .filter(
            models.EnrichmentTableVersion.id == payload.version_id,
            models.EnrichmentTableVersion.table_id == table.id,
        )
        .first()
    )
    if target is None:
        raise _version_not_found()
    table = _lock(db, models.EnrichmentTable, str(table.id))
    if _base_changed(payload, table.current_version_id):
        raise _table_conflict(db, user, table)
    table.current_version_id = target.id
    db.commit()
    db.refresh(table)
    return _table_read(db, table)


def _version_not_found() -> ApiError:
    return _invalid(
        "enrichment.version_not_found",
        "Esta versão não existe mais.",
        "This version no longer exists.",
        "Esta versión ya no existe.",
        field="version_id",
    )


# ── políticas ───────────────────────────────────────────────────────────────

def _active_policy_id(db: Session, org_id: int) -> Optional[str]:
    """A política que ``load_policy_for_org`` escolhe: a habilitada mais antiga.
    Mesma ordenação do runtime — divergir aqui faria a UI mentir."""
    row = (
        db.query(models.EnrichmentPolicy.id)
        .filter(
            models.EnrichmentPolicy.organization_id == org_id,
            models.EnrichmentPolicy.enabled.is_(True),
        )
        .order_by(models.EnrichmentPolicy.created_at.asc(), models.EnrichmentPolicy.id.asc())
        .first()
    )
    return str(row[0]) if row else None


def _policy_read(db: Session, row: models.EnrichmentPolicy) -> PolicyRead:
    rule_count = 0
    derived_from: Optional[str] = None
    if row.current_version_id:
        v = (
            db.query(models.EnrichmentPolicyVersion)
            .filter(models.EnrichmentPolicyVersion.id == row.current_version_id)
            .first()
        )
        if v is not None:
            derived_from = getattr(v, "derived_from_version_id", None)
            try:
                doc = json.loads(v.rules or "{}")
                rules = doc.get("enrichment", doc) if isinstance(doc, dict) else doc
                rule_count = len(rules) if isinstance(rules, list) else 0
            except json.JSONDecodeError:
                rule_count = 0
    return PolicyRead(
        id=str(row.id),
        organization_id=int(row.organization_id),
        name=str(row.name),
        description=row.description,
        enabled=bool(row.enabled),
        current_version_id=row.current_version_id,
        rule_count=rule_count,
        is_template=bool(getattr(row, "is_template", False)),
        template_sync=bool(getattr(row, "template_sync", False)),
        template_enable_children=bool(getattr(row, "template_enable_children", False)),
        derived_from_version_id=derived_from,
        is_active=bool(row.enabled) and _active_policy_id(db, int(row.organization_id)) == str(row.id),
    )


@router.get("/policies", response_model=List[PolicyRead])
def list_policies(
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> List[PolicyRead]:
    q = _visible_org_filter(
        db.query(models.EnrichmentPolicy), models.EnrichmentPolicy, user, db
    )
    return [_policy_read(db, r) for r in q.order_by(models.EnrichmentPolicy.name).all()]


@router.post("/policies", response_model=PolicyRead, status_code=status.HTTP_201_CREATED)
def create_policy(
    payload: PolicyCreate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyRead:
    org_id = _resolve_target_org(user, payload.organization_id)
    if (
        db.query(models.EnrichmentPolicy)
        .filter(
            models.EnrichmentPolicy.organization_id == org_id,
            models.EnrichmentPolicy.name == payload.name,
        )
        .first()
        is not None
    ):
        raise _policy_exists(payload.name)
    row = models.EnrichmentPolicy(
        organization_id=org_id,
        name=payload.name,
        description=payload.description,
        enabled=False,  # criar não liga: publicar uma versão e habilitar são passos distintos
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _policy_read(db, row)


def _policy_exists(name: str) -> ApiError:
    return _invalid(
        "enrichment.policy_exists",
        "Nesta organização já existe uma política chamada {name}.",
        "A policy called {name} already exists in this organization.",
        "Ya existe una política llamada {name} en esta organización.",
        field="name",
        name=name,
    )


@router.post("/policies/{policy_id}/enable", response_model=PolicyRead)
def set_policy_enabled(
    policy_id: str,
    enabled: bool = Query(...),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyRead:
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    if enabled and not row.current_version_id:
        # Habilitar sem versão vigente é o caso nº1 de suporte ("liguei e não faz
        # nada"): o worker loga e segue, mas ninguém lê o log do worker.
        raise _policy_without_version()
    if enabled and not row.enabled:
        # W4.6 — UMA política em vigor por org. O runtime sempre aplicou só a
        # habilitada mais antiga e ignorava as demais em silêncio ("editei e não
        # mudou nada"). Recusar a segunda torna a regra visível no ato.
        other = _other_enabled_policy(db, row)
        if other is not None:
            raise _policy_already_active(other.name)
    row.enabled = bool(enabled)
    try:
        db.commit()
    except IntegrityError:
        # O SELECT acima e o commit não são atômicos: outra requisição pode ter
        # ligado uma política da mesma org entre os dois. O índice único parcial
        # (``uq_enrich_policy_one_enabled``) recusa, e a resposta é a mesma do
        # caminho sequencial — nunca um 500.
        db.rollback()
        other = _other_enabled_policy(db, row)
        raise _policy_already_active(other.name if other else "?")
    db.refresh(row)
    return _policy_read(db, row)


def _other_enabled_policy(
    db: Session, row: models.EnrichmentPolicy
) -> Optional[models.EnrichmentPolicy]:
    """A OUTRA política habilitada da org de ``row``, na ordem do runtime."""
    return (
        db.query(models.EnrichmentPolicy)
        .filter(
            models.EnrichmentPolicy.organization_id == row.organization_id,
            models.EnrichmentPolicy.enabled.is_(True),
            models.EnrichmentPolicy.id != row.id,
        )
        .order_by(models.EnrichmentPolicy.created_at.asc(), models.EnrichmentPolicy.id.asc())
        .first()
    )


def _policy_without_version() -> ApiError:
    return _invalid(
        "enrichment.policy_without_version",
        "Esta política ainda não está em vigor: publique uma versão antes.",
        "This policy has no published version yet. Publish one first.",
        "Esta política todavía no tiene una versión publicada. Publica una antes.",
    )


def _policy_already_active(name: str) -> ApiError:
    return ApiError(
        "enrichment.policy_already_active",
        status.HTTP_409_CONFLICT,
        messages={
            "pt": "A política {name} já está em vigor nesta organização. Desabilite-a antes de habilitar outra: só uma política é aplicada por organização.",
            "en": "Policy {name} is already active for this organization. Disable it before enabling another: only one policy is applied per organization.",
            "es": "La política {name} ya está vigente en esta organización. Desactívala antes de activar otra: solo se aplica una política por organización.",
        },
        params={"name": name},
    )


@router.post(
    "/policies/{policy_id}/versions",
    response_model=PolicyVersionRead,
    status_code=status.HTTP_201_CREATED,
)
def commit_policy_version(
    policy_id: str,
    payload: PolicyVersionCommit,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyVersionRead:
    """Compila a política e publica. **422 em regra inválida.**

    A validação acontece AQUI, na escrita, e não no worker: o compilador rejeita
    chave desconhecida, target fora de ``_centralops.enrichment``, enricher que não
    existe e kind que o enricher não resolve. É o oposto do fail-open silencioso de
    ``normalize/engine._compile_single_rule``, que ignora campo desconhecido sem erro.
    """
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    compiled, problems = policy_check.compile_or_problems(payload.rules)
    # Tabela e fonte citadas precisam EXISTIR na org, e a fonte ser do provedor
    # que a regra consulta. Sem isto a política publica e a regra falha a cada
    # ciclo, num log que quem escreveu a regra não lê.
    if compiled is not None:
        problems = policy_check.organization_problems(db, int(row.organization_id), compiled)
    if problems:
        raise _policy_problems_error(problems)

    row = _lock(db, models.EnrichmentPolicy, str(row.id))
    if _base_changed(payload, row.current_version_id):
        raise _policy_conflict(db, user, row)
    last = (
        db.query(models.EnrichmentPolicyVersion.version_number)
        .filter(models.EnrichmentPolicyVersion.policy_id == row.id)
        .order_by(models.EnrichmentPolicyVersion.version_number.desc())
        .first()
    )
    version = models.EnrichmentPolicyVersion(
        policy_id=row.id,
        version_number=(int(last.version_number) + 1) if last else 1,
        rules=json.dumps(payload.rules, sort_keys=True, separators=(",", ":")),
        author_user_id=app_auth.persistable_user_id(user),
        commit_message=payload.commit_message,
    )
    db.add(version)
    try:
        db.flush()
        row.current_version_id = version.id
        db.commit()
    except IntegrityError:
        # Outra publicação ficou com o mesmo número de versão no meio do caminho.
        db.rollback()
        raise _policy_conflict(db, user, db.get(models.EnrichmentPolicy, policy_id)) from None
    db.refresh(version)
    synced, not_synced = _sync_template_after_change(db, row, user)
    return PolicyVersionRead(
        id=str(version.id),
        version_number=int(version.version_number),
        commit_message=str(version.commit_message),
        author_user_id=version.author_user_id,
        author=_author_names(db, [version.author_user_id], user).get(version.author_user_id),
        created_at=health.utc_iso(version.created_at),
        is_current=True,
        summary=describe_policy(compiled),
        template_sync_applied=synced,
        template_sync_skipped=not_synced,
    )


def _policy_conflict(
    db: Session, user: models.AppUser, policy: models.EnrichmentPolicy
) -> ApiError:
    versions = models.EnrichmentPolicyVersion
    return _conflict(
        db,
        user,
        code="enrichment.stale_base",
        versions=versions,
        owner_filter=versions.policy_id == policy.id,
        current_version_id=policy.current_version_id,
        pt="Outra pessoa publicou esta política enquanto você editava. Nada foi gravado.",
        en="Someone else published this policy while you were editing. Nothing was saved.",
        es="Otra persona publicó esta política mientras editabas. No se guardó nada.",
    )


def _sync_template_after_change(
    db: Session, row: models.EnrichmentPolicy, user: models.AppUser
) -> Tuple[List[int], List[int]]:
    """Reaplica um modelo SINCRONIZADO depois que a versão vigente mudou.

    Roda DEPOIS do commit da matriz: a versão da matriz é o que o operador
    pediu e fica gravada mesmo que alguma filha falhe. Conflito de concorrência
    numa filha (outra política ligada no mesmo instante) desfaz só a
    propagação, e a próxima publicação — ou o "aplicar" manual — tenta de novo.
    """
    try:
        applied, skipped = inheritance.sync_template(
            db, row, author_user_id=app_auth.persistable_user_id(user)
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.warning(
            "enrichment: sincronização do modelo %s conflitou com outra escrita; "
            "nada foi propagado",
            row.name,
            extra={"event": "enrich.template_sync_conflict"},
        )
        return [], []
    if applied or skipped:
        logger.info(
            "enrichment: modelo %s sincronizado — %d aplicada(s), %d pulada(s)",
            row.name, len(applied), len(skipped),
            extra={"event": "enrich.template_synced"},
        )
    return (
        [a.organization_id for a in applied],
        [s_.organization_id for s_ in skipped],
    )


# Pré-requisitos por NOME: moram em ``services.enrichment_inheritance`` porque
# o gancho de criação de org (fora de requisição) usa a mesma régua.
_missing_sources = inheritance.missing_sources
_missing_tables = inheritance.missing_tables


@router.get("/policies/{policy_id}/versions", response_model=List[PolicyVersionRead])
def list_policy_versions(
    policy_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
    limit: int = Query(50, ge=1, le=500),
) -> List[PolicyVersionRead]:
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    versions = (
        db.query(models.EnrichmentPolicyVersion)
        .filter(models.EnrichmentPolicyVersion.policy_id == row.id)
        .order_by(models.EnrichmentPolicyVersion.version_number.desc())
        .limit(limit)
        .all()
    )
    authors = _author_names(db, [v.author_user_id for v in versions], user)
    return [
        PolicyVersionRead(
            id=str(v.id),
            version_number=int(v.version_number),
            commit_message=str(v.commit_message),
            author_user_id=v.author_user_id,
            author=authors.get(v.author_user_id),
            created_at=health.utc_iso(v.created_at),
            is_current=(str(v.id) == str(row.current_version_id)),
            summary=_safe_summary(v.rules),
        )
        for v in versions
    ]


def _safe_summary(raw: Any) -> Optional[Dict[str, Any]]:
    """Resumo de uma versão, ou ``None`` se ela não compilar mais.

    Fail-open **só aqui**. Uma versão antiga pode citar um enricher que saiu do
    catálogo, ou um vocabulário que mudou entre releases; recompilá-la para
    montar o histórico faria uma release nova apagar a lista de versões de quem
    tem política velha. O commit continua fail-closed: lá, regra que não compila
    é 422 e não entra.
    """
    try:
        doc = json.loads(raw or "{}")
        return describe_policy(compile_policy(doc))
    except Exception:  # noqa: BLE001
        return None


@router.get("/policies/{policy_id}/versions/{version_id}")
def get_policy_version(
    policy_id: str,
    version_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> Dict[str, Any]:
    """Regras CRUAS de uma versão, para carregar no editor.

    Existe porque o ``summary`` NÃO serve para editar: ele achata cada output em
    ``targets`` (perde o ``from``) e nem sequer carrega o ``when``. Editar a
    partir dele publicaria uma versão sem a condição que estava lá.

    Devolve o documento como foi gravado, sem recompilar, para que o editor
    receba exatamente o que o autor escreveu.
    """
    policy = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    version = (
        db.query(models.EnrichmentPolicyVersion)
        .filter(
            models.EnrichmentPolicyVersion.id == version_id,
            # Filtro duplo: sem o `policy_id` o id da versão viraria IDOR entre
            # políticas (e entre orgs, já que a visibilidade foi checada na política).
            models.EnrichmentPolicyVersion.policy_id == policy.id,
        )
        .first()
    )
    if version is None:
        raise ApiError(
            "enrichment.version_not_found",
            status.HTTP_404_NOT_FOUND,
            messages={
                "pt": "Versão não encontrada nesta política.",
                "en": "Version not found in this policy.",
                "es": "Versión no encontrada en esta política.",
            },
        )
    try:
        doc = json.loads(version.rules or "{}")
    except json.JSONDecodeError as exc:
        raise _invalid(
            "enrichment.version_corrupt",
            "Esta versão não pode ser lida.",
            "This version cannot be read.",
            "Esta versión no se puede leer.",
        ) from exc
    rules = doc.get("enrichment", doc) if isinstance(doc, dict) else doc
    return {
        "id": str(version.id),
        "version_number": int(version.version_number),
        "rules": rules if isinstance(rules, list) else [],
    }


@router.post("/policies/{policy_id}/rollback", response_model=PolicyRead)
def rollback_policy(
    policy_id: str,
    payload: RollbackRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyRead:
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    target = (
        db.query(models.EnrichmentPolicyVersion)
        .filter(
            models.EnrichmentPolicyVersion.id == payload.version_id,
            models.EnrichmentPolicyVersion.policy_id == row.id,
        )
        .first()
    )
    if target is None:
        raise _version_not_found()
    row = _lock(db, models.EnrichmentPolicy, str(row.id))
    if _base_changed(payload, row.current_version_id):
        raise _policy_conflict(db, user, row)
    row.current_version_id = target.id
    db.commit()
    # Rollback do MODELO sincronizado volta as filhas junto: a versão antiga
    # vira uma versão NOVA derivada em cada uma (o histórico delas é
    # append-only, como o da matriz).
    _sync_template_after_change(db, row, user)
    db.refresh(row)
    return _policy_read(db, row)


# ── dry-run ─────────────────────────────────────────────────────────────────

@router.post("/dry-run", response_model=DryRunResponse)
def dry_run(
    payload: DryRunRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> DryRunResponse:
    """Aplica a política a um evento de exemplo, SEM publicar nada.

    Com ``policy_id`` (ou ``organization_id``), as tabelas PUBLICADAS daquela
    organização entram no teste, pela mesma carga do motor e com a mesma
    checagem de acesso de qualquer outro endpoint. ``tables`` continua valendo e
    vence para a regra que citar: permite testar antes de existir tabela.

    Consulta externa não é feita: gastaria cota de terceiro e mandaria o
    indicador para fora a cada clique. Ela volta como ``not_tested``.
    """
    org_id: Optional[int] = None
    if payload.policy_id:
        row = _assert_visible(
            db.get(models.EnrichmentPolicy, payload.policy_id), user, "policy"
        )
        org_id = int(row.organization_id)
    elif payload.organization_id is not None:
        org_id = _resolve_target_org(user, payload.organization_id)

    compiled, problems = policy_check.compile_or_problems(payload.rules)
    if compiled is None:
        raise _policy_problems_error(problems)

    envelope = json.loads(json.dumps(payload.sample))  # cópia profunda barata
    before = len(json.dumps(envelope, separators=(",", ":")))
    stats, report = dry_run_service.run(
        compiled,
        envelope,
        manual_tables=payload.tables or {},
        db=db,
        organization_id=org_id,
    )
    after = len(json.dumps(envelope, separators=(",", ":")))

    return DryRunResponse(
        ok=True,
        summary=describe_policy(compiled),
        enriched=envelope,
        hits=dict(stats.hits),
        misses=dict(stats.misses),
        skipped=dict(stats.skipped),
        errors=dict(stats.errors),
        bytes_added=max(after - before, 0),
        rules=[DryRunRule(**row, message=_dry_run_text(row)) for row in report],
        organization_id=org_id,
    )


_DRY_RUN_TEXTS: Dict[str, Tuple[str, str, str]] = {
    "condition_false": (
        "Não se aplica: a condição da regra não vale para este evento.",
        "Does not apply: the rule condition is not true for this event.",
        "No se aplica: la condición de la regla no se cumple en este evento.",
    ),
    "key_missing": (
        "Não se aplica: o evento não tem o campo {key_path}.",
        "Does not apply: the event has no {key_path} field.",
        "No se aplica: el evento no tiene el campo {key_path}.",
    ),
    "external": (
        "Não testada: a consulta é externa e não é feita aqui. Use Testar na fonte para conferir a conexão.",
        "Not tested: this is an external lookup and is not made here. Use Test on the source to check the connection.",
        "No probada: la consulta es externa y no se hace aquí. Usa Probar en la fuente para comprobar la conexión.",
    ),
    "table_not_chosen": (
        "Não testada: a regra não tem tabela escolhida.",
        "Not tested: the rule has no table chosen.",
        "No probada: la regla no tiene tabla elegida.",
    ),
    "table_missing": (
        "Não testada: a tabela {table} não existe nesta organização.",
        "Not tested: table {table} does not exist in this organization.",
        "No probada: la tabla {table} no existe en esta organización.",
    ),
    "table_unpublished": (
        "Não testada: a tabela {table} ainda não tem versão publicada.",
        "Not tested: table {table} has no published version yet.",
        "No probada: la tabla {table} todavía no tiene una versión publicada.",
    ),
    "local_base_missing": (
        "Não testada: o arquivo da base não está neste servidor. O coletor pode ter a própria cópia.",
        "Not tested: the database file is not on this server. The collector may have its own copy.",
        "No probada: el archivo de la base no está en este servidor. El recolector puede tener su propia copia.",
    ),
    "source_required": (
        "Não testada: escolha a fonte que esta regra usa.",
        "Not tested: choose the source this rule uses.",
        "No probada: elige la fuente que usa esta regla.",
    ),
    "no_table_content": (
        "Não testada: nenhuma tabela foi informada para esta regra.",
        "Not tested: no table was provided for this rule.",
        "No probada: no se indicó ninguna tabla para esta regla.",
    ),
    "load_failed": (
        "Não testada: a base desta regra não pôde ser carregada.",
        "Not tested: the data for this rule could not be loaded.",
        "No probada: no se pudo cargar la base de esta regla.",
    ),
    "no_match": (
        "Não achou: {key} não está na base consultada.",
        "Not found: {key} is not in the data that was looked up.",
        "Sin resultado: {key} no está en la base consultada.",
    ),
    "case_mismatch": (
        "Não achou {key} por causa das letras maiúsculas. Marque Ignorar maiúsculas e minúsculas na chave da regra.",
        "{key} was not found because of upper case letters. Turn on Ignore upper and lower case in the rule key.",
        "No se encontró {key} por las letras mayúsculas. Activa Ignorar mayúsculas y minúsculas en la clave de la regla.",
    ),
    "table_empty": (
        "Não achou: a tabela está vazia.",
        "Not found: the table is empty.",
        "Sin resultado: la tabla está vacía.",
    ),
    "field_missing": (
        "Achou {key}, mas a linha não tem: {missing}.",
        "Found {key}, but the row does not have: {missing}.",
        "Encontró {key}, pero la fila no tiene: {missing}.",
    ),
    "ambiguous": (
        "Erro: há mais de um resultado para {key}.",
        "Error: there is more than one result for {key}.",
        "Error: hay más de un resultado para {key}.",
    ),
    "lookup_error": (
        "Erro ao consultar {key}.",
        "Error looking up {key}.",
        "Error al consultar {key}.",
    ),
}


def _dry_run_text(row: Dict[str, Any]) -> str:
    texts = _DRY_RUN_TEXTS.get(row.get("reason") or "") or (
        "Achou {key}.", "Found {key}.", "Encontró {key}.",
    )
    return _tr(
        *texts,
        key=row.get("key") or "",
        key_path=row.get("key_path") or "",
        table=row.get("table") or "",
        missing=", ".join(row.get("missing_fields") or []),
    )


# ── evento real para o teste ────────────────────────────────────────────────


class SampleSource(BaseModel):
    vendor: str
    event_type: str
    sample_count: int = 0


class SampleSourcesResponse(BaseModel):
    organization_id: int
    #: ``False`` = não deu para ler o reservatório; a contagem não vale.
    available: bool = True
    sources: List[SampleSource] = Field(default_factory=list)


class SampleEventResponse(BaseModel):
    organization_id: int
    vendor: str
    event_type: str
    #: Envelope como a coleta o montaria. ``None`` quando não deu, com o motivo.
    event: Optional[Dict[str, Any]] = None
    mapping_version_number: Optional[int] = None
    reason: Optional[str] = None
    message: Optional[str] = None


_SAMPLE_TEXTS: Dict[str, Tuple[str, str, str]] = {
    "unavailable": (
        "Não foi possível ler os eventos recentes. Tente de novo em instantes.",
        "Could not read recent events. Try again shortly.",
        "No se pudieron leer los eventos recientes. Inténtalo de nuevo en breve.",
    ),
    "no_samples": (
        "Ainda não há evento guardado deste tipo nesta organização. Ele aparece depois da próxima coleta.",
        "There is no stored event of this type in this organization yet. It shows up after the next collection.",
        "Todavía no hay un evento guardado de este tipo en esta organización. Aparece después de la próxima recolección.",
    ),
    "no_mapping": (
        "Este tipo de evento não tem mapeamento em vigor, então os campos normalizados não existem.",
        "This event type has no mapping in effect, so the normalized fields do not exist.",
        "Este tipo de evento no tiene un mapeo vigente, así que los campos normalizados no existen.",
    ),
    "mapping_invalid": (
        "O mapeamento em vigor deste tipo de evento não pôde ser lido.",
        "The mapping in effect for this event type could not be read.",
        "No se pudo leer el mapeo vigente de este tipo de evento.",
    ),
    "mapping_rejected": (
        "O mapeamento em vigor recusou os eventos guardados. Confira o mapeamento deste tipo de evento.",
        "The mapping in effect rejected the stored events. Check the mapping for this event type.",
        "El mapeo vigente rechazó los eventos guardados. Revisa el mapeo de este tipo de evento.",
    ),
}


@router.get("/sample-sources", response_model=SampleSourcesResponse)
async def list_sample_sources(
    organization_id: Optional[int] = Query(default=None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SampleSourcesResponse:
    """De que tipos de evento desta organização há amostra para testar."""
    org_id = _resolve_target_org(user, organization_id)
    pairs = sample_service.event_types(db, org_id)
    counts = await sample_service.count_samples(org_id, pairs) if pairs else {}
    return SampleSourcesResponse(
        organization_id=org_id,
        available=counts is not None,
        sources=sorted(
            (
                SampleSource(vendor=v, event_type=t, sample_count=(counts or {}).get((v, t), 0))
                for v, t in pairs
            ),
            key=lambda x: (x.sample_count == 0, x.vendor, x.event_type),
        ),
    )


@router.get("/sample-event", response_model=SampleEventResponse)
async def get_sample_event(
    vendor: str = Query(..., min_length=1),
    event_type: str = Query(..., min_length=1),
    organization_id: Optional[int] = Query(default=None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> SampleEventResponse:
    """Um evento real da organização, já normalizado pelo mapeamento em vigor.

    O par precisa ser de uma integração ativa DESTA organização; um par de fora
    responde "sem amostra", igual a um que não existe.
    """
    org_id = _resolve_target_org(user, organization_id)
    event: Optional[Dict[str, Any]] = None
    number: Optional[int] = None
    reason: Optional[str] = "no_samples"
    if (vendor, event_type) in sample_service.event_types(db, org_id):
        samples = await sample_service.read_raw(org_id, vendor, event_type)
        if samples is None:
            reason = "unavailable"
        elif samples:
            event, reason, number = sample_service.normalize(
                db, org_id, vendor, event_type, samples
            )
    return SampleEventResponse(
        organization_id=org_id,
        vendor=vendor,
        event_type=event_type,
        event=event,
        mapping_version_number=number,
        reason=reason,
        message=_tr(*_SAMPLE_TEXTS[reason]) if reason else None,
    )


# ── observabilidade: "esse enriquecimento está funcionando?" ────────────────
#
# Duas superfícies, com origens e cardinalidades diferentes de propósito:
#
# - ``/metrics``  = contadores agregados POR REGRA (hit/miss/skipped/degraded/error),
#   escritos 1×/ciclo por ``runtime.emit_apply_stats``. Responde "a regra ainda
#   casa?" — regra que passa de 90% de hit para 0% mudou de schema na origem.
# - ``/activity`` = ring das últimas TENTATIVAS DE CONSULTA, escrito por
#   ``enrich.activity``. Responde "por que parou?" — traz o 401, o DNS, a
#   coleção TAXII vazia. Um registro por ciclo (tabela) ou por lote (remoto),
#   nunca por evento.
#
# Separar as duas é o que evita a leitura errada mais comum: hit em queda com
# consulta OK é problema de dado; consulta falhando é problema de credencial ou
# de rede, e a ação do operador é outra.


class RuleMetrics(BaseModel):
    rule_id: str
    enricher: Optional[str] = None
    source: Optional[str] = None
    hit: float = 0.0
    miss: float = 0.0
    #: A chave não se aplica à fonte. Não é falha.
    skipped: float = 0.0
    #: A consulta devia ter respondido e não respondeu.
    degraded: float = 0.0
    error: float = 0.0
    table: Optional[str] = None
    #: "hit" | "no_hit" | "mostly_no_answer" | "no_answer" | "not_applicable" | "idle".
    state: str = "idle"
    #: Causa VERIFICADA de não acertar. Nunca traz valor consultado: a amostra
    #: de uma chave é dado do cliente.
    diagnosis: Optional[str] = None
    diagnosis_code: Optional[str] = None


class EnrichmentMetricsResponse(BaseModel):
    organization_id: int
    range_minutes: int
    #: ``False`` = não foi possível ler os contadores; os zeros não valem.
    available: bool = True
    #: Política em vigor, para abrir a regra no editor.
    policy_id: Optional[str] = None
    #: Política efetivamente aplicada. ``None`` = nenhuma habilitada com versão.
    policy_name: Optional[str] = None
    rules: List[RuleMetrics]


class ActivityEntry(BaseModel):
    ts: float
    kind: str
    ok: bool
    rule_id: Optional[str] = None
    enricher: Optional[str] = None
    source: Optional[str] = None
    reason: Optional[str] = None
    #: ``reason`` em linguagem de operador, no idioma da requisição.
    message: Optional[str] = None
    #: O que o provedor ou a biblioteca disse, sem tradução.
    detail: Optional[str] = None
    keys: Optional[int] = None
    entries: Optional[int] = None
    latency_ms: Optional[float] = None


class EnrichmentActivityResponse(BaseModel):
    organization_id: int
    entries: List[ActivityEntry]
    #: ``False`` = não foi possível ler as tentativas; a lista vazia não vale.
    available: bool = True


def _rules_of_org(db: Session, org_id: int) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Regras da política que o worker DE FATO aplica nesta org.

    Espelha ``runtime.load_policy_for_org`` (``runtime.py:718``), que pega a
    PRIMEIRA política habilitada por ordem de criação e ignora as demais. Listar
    todas as políticas aqui produziria duas mentiras de uma vez: regras que nunca
    rodam apareceriam com números, e o ``rule_id`` só é único DENTRO de uma
    versão (``dsl.py:307``), então duas políticas com ``regra-1`` leriam o mesmo
    contador e mostrariam o resultado uma da outra.

    Devolve ``(nome da política, regras)``. O nome vai para a UI porque "só a
    primeira política habilitada vale" é a regra menos óbvia desta feature.
    """
    policy = (
        db.query(models.EnrichmentPolicy)
        .filter(
            models.EnrichmentPolicy.organization_id == org_id,
            models.EnrichmentPolicy.enabled.is_(True),
        )
        .order_by(models.EnrichmentPolicy.created_at.asc(), models.EnrichmentPolicy.id.asc())
        .first()
    )
    if policy is None or not policy.current_version_id:
        return None, []

    ver = (
        db.query(models.EnrichmentPolicyVersion)
        .filter(models.EnrichmentPolicyVersion.id == policy.current_version_id)
        .first()
    )
    if ver is None:
        return policy.name, []

    try:
        compiled = compile_policy(json.loads(ver.rules or "{}"))
    except Exception:  # noqa: BLE001 — versão que não compila mais não derruba o painel
        return policy.name, []

    return policy.name, [
        {
            "rule_id": rule.rule_id,
            "enricher": rule.enricher,
            "source": getattr(rule, "source", None),
            # ``table`` entra porque a prontidão precisa saber QUAIS tabelas as
            # regras vigentes citam: tabela citada e sem versão publicada faz a
            # carga falhar a cada ciclo, sem erro visível na tela.
            "table": getattr(rule, "table", None),
            "key_source": rule.key_source_str,
            "key_kind": rule.key_kind,
            "normalizers": rule.key_normalizers,
        }
        for rule in compiled.rules
    ]


@router.get("/metrics", response_model=EnrichmentMetricsResponse)
async def enrichment_metrics(
    organization_id: Optional[int] = Query(default=None),
    range_minutes: int = Query(default=60, ge=5, le=180),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> EnrichmentMetricsResponse:
    """Contadores por regra na janela. Escopado à org, como todo o resto aqui.

    O teto de 180 minutos não é arbitrário: o ``observability_store`` guarda as
    séries por 3 horas (``_TTL_SECONDS``). Aceitar uma janela maior devolveria
    zero para a parte já expirada, indistinguível de "a regra não disparou".
    """
    org_id = _resolve_target_org(user, organization_id)
    policy_name, rules = _rules_of_org(db, org_id)
    response = EnrichmentMetricsResponse(
        organization_id=org_id,
        range_minutes=range_minutes,
        policy_name=policy_name,
        policy_id=_active_policy_id(db, org_id) if policy_name else None,
        rules=[],
    )
    if not rules:
        return response

    # O cliente do store é síncrono e são 4 leituras por regra; numa org com
    # dezenas de regras isso seguraria o event loop por vários round-trips.
    totals = await asyncio.to_thread(
        health.read_rule_totals, org_id, [m["rule_id"] for m in rules], range_minutes
    )
    response.available = totals is not None
    mapped = _mapped_normalized_paths(db, org_id) if totals is not None else {}
    for meta in rules:
        counts = (totals or {}).get(meta["rule_id"]) or {}
        row = RuleMetrics(
            rule_id=meta["rule_id"],
            enricher=meta["enricher"],
            source=meta["source"],
            table=meta["table"],
            **{outcome: counts.get(outcome, 0.0) for outcome in health.OUTCOMES},
        )
        row.state = _rule_state(row)
        if totals is not None and row.state in ("no_hit", "idle"):
            code, params = _diagnose_rule(db, org_id, meta, row.state, mapped)
            if code:
                row.diagnosis_code = code
                row.diagnosis = _tr(*_DIAGNOSIS_TEXTS[code], **params)
        response.rules.append(row)
    return response


def _rule_state(row: RuleMetrics) -> str:
    answered = row.hit + row.miss
    if answered and row.degraded + row.error > answered:
        return "mostly_no_answer"
    if row.hit:
        return "hit"
    if row.miss:
        return "no_hit"
    if row.degraded or row.error:
        return "no_answer"
    if row.skipped:
        return "not_applicable"
    return "idle"


#: Por que uma consulta não respondeu. Vocabulário fechado do motor.
_REASON_TEXTS: Dict[str, Tuple[str, str, str]] = {
    "auth": (
        "O provedor recusou a credencial.",
        "The provider rejected the credential.",
        "El proveedor rechazó la credencial.",
    ),
    "rate_limit": (
        "O provedor recusou por excesso de consultas: o limite do plano foi atingido.",
        "The provider refused because of too many lookups: the plan limit was reached.",
        "El proveedor rechazó por exceso de consultas: se alcanzó el límite del plan.",
    ),
    "http": (
        "Não foi possível falar com o provedor, ou ele respondeu com erro.",
        "The provider could not be reached, or it answered with an error.",
        "No se pudo contactar con el proveedor, o respondió con un error.",
    ),
    "timeout": (
        "O provedor não respondeu dentro do prazo.",
        "The provider did not answer in time.",
        "El proveedor no respondió a tiempo.",
    ),
    "deadline": (
        "O prazo do lote acabou antes da resposta. O que chegar depois vale para os próximos eventos.",
        "The batch ran out of time before the answer. What arrives later is used for the next events.",
        "El plazo del lote terminó antes de la respuesta. Lo que llegue después sirve para los próximos eventos.",
    ),
    "budget_exhausted": (
        "O tempo reservado para consultas externas neste ciclo acabou. O próximo ciclo tenta de novo.",
        "The time set aside for external lookups in this cycle ran out. The next cycle tries again.",
        "El tiempo reservado para consultas externas en este ciclo se agotó. El próximo ciclo lo intenta de nuevo.",
    ),
    "busy": (
        "Há consultas externas demais em andamento. O próximo lote tenta de novo.",
        "Too many external lookups are in progress. The next batch tries again.",
        "Hay demasiadas consultas externas en curso. El próximo lote lo intenta de nuevo.",
    ),
    "breaker_open": (
        "As consultas a esta fonte estão em pausa depois de falhas seguidas. Elas voltam sozinhas.",
        "Lookups to this source are paused after repeated failures. They resume on their own.",
        "Las consultas a esta fuente están en pausa tras fallos seguidos. Se reanudan solas.",
    ),
    "no_l2_cache": (
        "Falta o cache dedicado (Redis). Sem ele, nenhuma consulta externa roda.",
        "The dedicated cache (Redis) is missing. Without it, no external lookup runs.",
        "Falta la caché dedicada (Redis). Sin ella, no se ejecuta ninguna consulta externa.",
    ),
    "loading": (
        "A tabela ainda está sendo carregada. Os próximos ciclos já devem usá-la.",
        "The table is still loading. The next cycles should already use it.",
        "La tabla todavía se está cargando. Los próximos ciclos ya deberían usarla.",
    ),
    "table_too_big": (
        "A tabela passa do limite de memória por tabela e não foi carregada.",
        "The table is over the memory limit per table and was not loaded.",
        "La tabla supera el límite de memoria por tabla y no se cargó.",
    ),
    "config": (
        "O cadastro da fonte está incompleto ou aponta para algo que não existe.",
        "The source is incomplete or points to something that does not exist.",
        "La fuente está incompleta o apunta a algo que no existe.",
    ),
    "parse": (
        "A resposta veio em um formato inesperado.",
        "The answer came in an unexpected format.",
        "La respuesta llegó en un formato inesperado.",
    ),
}
_REASON_UNKNOWN = (
    "A consulta não foi concluída.",
    "The lookup did not complete.",
    "La consulta no se completó.",
)


def _reason_text(reason: Optional[str]) -> str:
    return _tr(*_REASON_TEXTS.get(str(reason or ""), _REASON_UNKNOWN))


def _private_sources(
    db: Session, org_id: int, names: Iterable[Optional[str]], user: models.AppUser
) -> Set[str]:
    """Fontes citadas que são de uma organização que quem pede não administra.

    Da fonte herdada saem o nome e o resultado. A resposta crua do provedor traz o
    endereço dela, que é da matriz. Nome que não se resolve mais conta como alheio.
    """
    wanted = {str(n) for n in names if n}
    visible = tenant.accessible_org_ids(user, db)
    if visible is None or not wanted:
        return set()
    found = inheritance.resolve_sources(db, org_id, wanted)
    return {
        n for n in wanted if n not in found or found[n].organization_id not in visible
    }


def _why(state: health.LookupState, *, private: bool = False) -> str:
    """Causa em linguagem de operador e, junto, o que o provedor disse."""
    text = _reason_text(state.last_reason).rstrip(".")
    detail = "" if private else (state.last_detail or "")[:160].rstrip(". ")
    return f"{text}: {detail}" if detail else text


_DIAGNOSIS_TEXTS: Dict[str, Tuple[str, str, str]] = {
    "field_not_mapped": (
        "Nenhum mapeamento em vigor das integrações ativas grava o campo {path}, então a regra não tem o que consultar.",
        "No mapping in effect for the active integrations writes the field {path}, so the rule has nothing to look up.",
        "Ningún mapeo vigente de las integraciones activas guarda el campo {path}, así que la regla no tiene qué consultar.",
    ),
    "table_empty": (
        "A tabela {table} está vazia.",
        "Table {table} is empty.",
        "La tabla {table} está vacía.",
    ),
    "match_mode_mismatch": (
        "A tabela {table} guarda redes (CIDR) e a regra compara o valor exato. Troque a consulta da regra para a de redes.",
        "Table {table} stores networks (CIDR) and the rule compares the exact value. Switch the rule to the network lookup.",
        "La tabla {table} guarda redes (CIDR) y la regla compara el valor exacto. Cambia la consulta de la regla a la de redes.",
    ),
    "key_kind_mismatch": (
        "A regra consulta por {rule_kind} e a tabela {table} é de {table_kind}.",
        "The rule looks up by {rule_kind} and table {table} holds {table_kind}.",
        "La regla consulta por {rule_kind} y la tabla {table} es de {table_kind}.",
    ),
    "case_sensitive": (
        "A tabela {table} é comparada em minúsculas e a regra não ignora maiúsculas, então um valor com letra maiúscula nunca é encontrado.",
        "Table {table} is compared in lower case and the rule does not ignore upper case, so a value with upper case letters is never found.",
        "La tabla {table} se compara en minúsculas y la regla no ignora las mayúsculas, así que un valor con mayúsculas nunca se encuentra.",
    ),
    "upper_normalizer": (
        "A regra converte a chave para maiúsculas, e a tabela é comparada em minúsculas.",
        "The rule converts the key to upper case, and the table is compared in lower case.",
        "La regla convierte la clave a mayúsculas y la tabla se compara en minúsculas.",
    ),
}


def _diagnose_rule(
    db: Session,
    org_id: int,
    meta: Dict[str, Any],
    state: str,
    mapped: Dict[str, Any],
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Causa que dá para PROVAR pela configuração. Sem prova, nada é dito.

    Zero acerto numa lista de reputação costuma ser normal, e um palpite aqui
    mandaria o operador mexer numa regra que está certa.
    """
    path = str(meta["key_source"])
    if state == "idle":
        # Só caminho simples: uma expressão pode resolver por outro lado. E só
        # com mapeamento conhecido, porque lista vazia quer dizer "não sei".
        plain = path.startswith("normalized.") and path.replace(".", "").replace("_", "").isalnum()
        if mapped and plain and not any(
            known == path or path.startswith(f"{known}.") or known.startswith(f"{path}.")
            for known in mapped
        ):
            return "field_not_mapped", {"path": path}
        return None, {}

    if not meta["table"]:
        return None, {}
    table = (
        db.query(models.EnrichmentTable)
        .filter(
            models.EnrichmentTable.organization_id == org_id,
            models.EnrichmentTable.name == meta["table"],
        )
        .first()
    )
    if table is None:
        return None, {}
    params = {"table": str(table.name)}
    entries = (
        db.query(models.EnrichmentTableVersion.entry_count)
        .filter(models.EnrichmentTableVersion.id == table.current_version_id)
        .scalar()
    )
    if entries is not None and int(entries) == 0:
        return "table_empty", params
    if meta["enricher"] == "table_exact" and str(table.match_mode) == "cidr":
        return "match_mode_mismatch", params
    if str(table.key_kind) != str(meta["key_kind"]):
        return "key_kind_mismatch", {
            **params, "rule_kind": meta["key_kind"], "table_kind": str(table.key_kind),
        }
    if meta["enricher"] == "table_exact":
        folded = normalize_key("aB", meta["normalizers"])
        if folded == "AB":
            return "upper_normalizer", params
        if folded != "ab" and str(meta["key_kind"]) != "ip":
            return "case_sensitive", params
    return None, {}


@router.get("/activity", response_model=EnrichmentActivityResponse)
async def enrichment_activity(
    organization_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    kind: Optional[str] = Query(default=None),
    only_failures: bool = Query(default=False),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> EnrichmentActivityResponse:
    """Últimas tentativas de consulta, mais recente primeiro.

    Filtra em memória, não no Redis: o ring tem 200 posições e uma lista dessas
    não justifica índice. Filtrar na leitura também mantém ``only_failures``
    honesto — ele nunca esconde uma falha que ficou fora de um índice parcial.
    """
    org_id = _resolve_target_org(user, organization_id)

    read = await asyncio.to_thread(health.read_attempts, org_id, limit)
    available = read is not None
    entries = read or []
    if kind:
        entries = [e for e in entries if e.get("kind") == kind]
    if only_failures:
        entries = [e for e in entries if not e.get("ok")]

    # Uma entrada por vez: schema do ring pode evoluir, e uma linha antiga sem
    # campo obrigatório não pode derrubar a aba inteira. Mesma filosofia do
    # resto do módulo: observabilidade nunca derruba o que observa.
    private = _private_sources(db, org_id, (e.get("source") for e in entries), user)
    parsed: List[ActivityEntry] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        try:
            entry = ActivityEntry(**e)
            if entry.source in private:
                entry.detail = None
            if not entry.ok:
                entry.message = _reason_text(entry.reason)
            parsed.append(entry)
        except Exception:  # noqa: BLE001
            logger.debug("enrichment.activity: entrada ilegível descartada", exc_info=True)

    return EnrichmentActivityResponse(
        organization_id=org_id, entries=parsed, available=available
    )


# ── caminhos sugeridos para `key.source` ─────────────────────────────────────
#
# Errar o caminho da chave é o erro MAIS CARO desta feature, e o mais silencioso:
# `normalized.src_endpoint.ipp` compila, publica com 201, e simplesmente nunca
# casa. Não há 422, não há erro no log, e nos painéis a regra aparece com zero
# em tudo — indistinguível de "nenhum evento tinha o campo".
#
# A defesa é oferecer os caminhos que de fato EXISTEM. A fonte autoritativa é o
# que os mappings da organização escrevem: se nenhuma regra de normalização
# popula `normalized.file.hash.sha256`, nenhum evento desta org terá esse campo,
# e uma regra de enriquecimento apontando para lá está morta desde o commit.


class KeySourceSuggestion(BaseModel):
    path: str
    #: Quantas regras de mapping escrevem neste caminho. Ordena por relevância:
    #: um campo que 8 vendors populam é mais provável de ser o certo.
    rule_count: int = 0
    #: Vendors que escrevem aqui. Ajuda a decidir quando dois caminhos parecem
    #: equivalentes ("qual desses meu Sophos preenche?").
    vendors: List[str] = Field(default_factory=list)


class KeySourceSuggestionsResponse(BaseModel):
    organization_id: int
    #: `true` quando as sugestões vieram dos mappings ATIVOS da org. `false` =
    #: a org ainda não tem integração ativa e a lista é o catálogo OCSF comum.
    #: A UI usa isto para dizer de onde a sugestão veio, em vez de fingir que
    #: um fallback estático é o inventário real do cliente.
    from_active_mappings: bool
    suggestions: List[KeySourceSuggestion]


# Inventário de caminhos: vive em ``services.key_sources`` porque a correlação
# consome a mesma lista (``GET /mappings/key-sources``). Os nomes privados
# continuam existindo aqui por compatibilidade com quem os importa.
from ..services.key_sources import (  # noqa: E402
    COMMON_OCSF_KEY_PATHS as _COMMON_OCSF_KEY_PATHS,
    key_relevance as _key_relevance,
    mapped_normalized_paths as _mapped_normalized_paths,
    rule_can_be_key as _rule_can_be_key,
)


@router.get("/key-sources", response_model=KeySourceSuggestionsResponse)
def list_key_sources(
    organization_id: Optional[int] = Query(default=None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> KeySourceSuggestionsResponse:
    """Caminhos que a organização de fato produz, para o campo ``key.source``.

    Escopado como todo o resto deste router: a org vem de
    ``_resolve_target_org``, então um admin escopado não descobre o inventário
    de campos de outra organização por este endpoint.
    """
    org_id = _resolve_target_org(user, organization_id)

    mapped = _mapped_normalized_paths(db, org_id)
    if mapped:
        return KeySourceSuggestionsResponse(
            organization_id=org_id,
            from_active_mappings=True,
            suggestions=[
                KeySourceSuggestion(
                    path=path,
                    rule_count=int(meta["rule_count"]),
                    vendors=sorted(meta["vendors"]),
                )
                # Primeiro o que PARECE chave, depois o mais popular dentro
                # dessa faixa, e alfabético no empate para a lista ser estável.
                for path, meta in sorted(
                    mapped.items(),
                    key=lambda kv: (_key_relevance(kv[0]), -kv[1]["rule_count"], kv[0]),
                )
            ],
        )

    return KeySourceSuggestionsResponse(
        organization_id=org_id,
        from_active_mappings=False,
        suggestions=[KeySourceSuggestion(path=p) for p in _COMMON_OCSF_KEY_PATHS],
    )


# ── prontidão ───────────────────────────────────────────────────────────────


def _tr(pt: str, en: str, es: str, **params: Any) -> str:
    """Texto no idioma DA REQUISIÇÃO.

    A prontidão devolve frases prontas, não códigos: elas descrevem estado
    computado no servidor (quais fontes falharam, com que mensagem do provedor)
    e montar isso no cliente exigiria replicar a lógica em TypeScript, onde ela
    sairia de sincronia na primeira mudança.

    Devolver português fixo, porém, é o defeito que este helper corrige: a
    interface tem três idiomas e um operador em inglês via metade da tela em
    português. ``get_locale`` já é populado por ``Accept-Language`` em toda
    requisição, e é o mesmo mecanismo que ``ApiError`` usa.
    """
    texto = {"pt": pt, "en": en, "es": es}.get(get_locale(), pt)
    if not params:
        return texto
    try:
        return texto.format(**params)
    except (KeyError, IndexError, ValueError):
        # Um `{}` a mais numa das três traduções derrubaria a tela INTEIRA com
        # 500, e por um defeito de texto. Devolver o template cru é feio e
        # legível; virar erro não é nem uma coisa nem outra.
        logger.warning(
            "enrich: texto de prontidão com placeholder inconsistente: %r", texto
        )
        return texto


class ReadinessAction(BaseModel):
    """Para onde a UI manda quem quer resolver o passo.

    ``scope="global"`` marca o que um admin DE ORG não consegue resolver
    sozinho. Sem isso a tela mandaria o operador a uma página que ele não pode
    abrir, que é pior que não sugerir nada.
    """

    label: str
    route: str
    scope: str = "org"  # "org" | "global"


class ReadinessStep(BaseModel):
    key: str
    #: "ok" | "warning" | "blocked" | "not_applicable" | "no_data" | "unknown"
    #: ``no_data`` = configurado e ainda sem consulta para confirmar;
    #: ``unknown`` = não foi possível ler os sinais. Nenhum dos dois é "ok".
    status: str
    title: str
    detail: str
    blocking: bool = False
    action: Optional[ReadinessAction] = None


class ReadinessResponse(BaseModel):
    organization_id: int
    #: ``True`` quando nenhum passo bloqueia. Mantido para quem já lê; quem
    #: quer saber se está FUNCIONANDO lê ``state``.
    ready: bool
    #: "ready"     = tudo configurado e as consultas recentes respondem;
    #: "attention" = roda, mas há falha, aviso ou ainda nenhum dado;
    #: "blocked"   = não roda.
    state: str = "attention"
    steps: List[ReadinessStep]
    #: Nome da política que o worker DE FATO aplica, ou ``None``.
    active_policy_name: Optional[str] = None
    active_policy_id: Optional[str] = None


_Text = Tuple[str, str, str]


def _trn(count: int, one: _Text, many: _Text, **params: Any) -> str:
    """:func:`_tr` com a forma do número: "1 regra", "4 regras"."""
    return _tr(*(one if count == 1 else many), **params)


def _grouped(value: int) -> str:
    """Milhar separado como se escreve no idioma da requisição."""
    text = f"{value:,}"
    return text if get_locale() == "en" else text.replace(",", ".")


def _sentence(parts: List[str]) -> str:
    """Junta os problemas de um passo numa frase com maiúscula e ponto final."""
    text = "; ".join(parts)
    return f"{text[:1].upper()}{text[1:]}."


def _overall_state(steps: List[ReadinessStep]) -> str:
    """Verde exige prova: um passo sem dado ou ilegível já impede ``ready``."""
    if any(s.blocking for s in steps):
        return "blocked"
    return "attention" if any(
        s.status not in ("ok", "not_applicable") for s in steps
    ) else "ready"


def _readiness_uses_remote(db: Session, org_id: int) -> Tuple[bool, List[str]]:
    """``(usa enricher remoto?, nomes dos enrichers remotos citados)``.

    Olha as REGRAS da política vigente, não o catálogo. É a diferença entre
    dizer a verdade e alarmar sem motivo: uma organização que só usa tabelas do
    cliente não é afetada pelo cache L2 estar ausente, e avisá-la disso
    ensinaria o operador a ignorar o aviso — que é como um alerta útil morre.
    """
    _name, rules = _rules_of_org(db, org_id)
    remotes: List[str] = []
    for meta in rules:
        try:
            reg = enrich_registry.get(meta["enricher"])
        except Exception:  # noqa: BLE001 — defensivo
            reg = None
        if reg is not None and getattr(getattr(reg, "caps", None), "mode", "") == "remote":
            remotes.append(meta["enricher"])
    return bool(remotes), sorted(set(remotes))


@router.get("/readiness", response_model=ReadinessResponse)
def enrichment_readiness(
    organization_id: Optional[int] = Query(default=None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> ReadinessResponse:
    """"Está funcionando aqui, e o que falta?", em passos com ação.

    É a resposta ao chamado nº 1 de suporte desta feature ("liguei e não faz
    nada"), que hoje exige percorrer três abas e cruzar informação de duas
    delas. Cada passo devolve o VEREDITO, o motivo em texto e para onde ir.

    Nenhum passo aqui é um alerta genérico: um problema só aparece quando ele
    de fato afeta ESTA organização. O cache L2 ausente, por exemplo, é silêncio
    para quem só usa tabelas do cliente.
    """
    org_id = _resolve_target_org(user, organization_id)
    steps: List[ReadinessStep] = []

    # ── 1. Política em vigor ────────────────────────────────────────────────
    #
    # Primeiro passo de propósito: sem política habilitada COM versão, nada mais
    # importa, e os outros passos seriam ruído.
    active_name, active_rules = _rules_of_org(db, org_id)
    active_id = _active_policy_id(db, org_id) if active_name else None
    editor_route = f"/enrichment/policies/{active_id}" if active_id else "/enrichment/policies"
    policies = (
        db.query(models.EnrichmentPolicy)
        .filter(models.EnrichmentPolicy.organization_id == org_id)
        .order_by(models.EnrichmentPolicy.created_at.asc())
        .all()
    )
    enabled_policies = [p for p in policies if p.enabled]

    if not policies:
        steps.append(
            ReadinessStep(
                key="policy",
                status="blocked",
                title=_tr("Política de enriquecimento", "Enrichment policy", "Política de enriquecimiento"),
                detail=_tr(
                    "Nenhuma política criada. A política é o que diz quais regras "
                    "rodam e onde o resultado é escrito.",
                    "No policy created. The policy is what says which rules run "
                    "and where the result is written.",
                    "Ninguna política creada. La política dice qué reglas se "
                    "ejecutan y dónde se escribe el resultado.",
                ),
                blocking=True,
                action=ReadinessAction(label=_tr("Criar política", "Create policy", "Crear política"), route="/enrichment/policies"),
            )
        )
    elif not enabled_policies:
        steps.append(
            ReadinessStep(
                key="policy",
                status="blocked",
                title=_tr("Política de enriquecimento", "Enrichment policy", "Política de enriquecimiento"),
                detail=_tr(
                    "Nenhuma política habilitada (criadas: {n}). Criar não "
                    "habilita: publicar uma versão e habilitar são passos distintos.",
                    "No policy enabled (created: {n}). Creating does not "
                    "enable: publishing a version and enabling are separate steps.",
                    "Ninguna política habilitada (creadas: {n}). Crear no "
                    "habilita: publicar una versión y habilitar son pasos distintos.",
                    n=len(policies),
                ),
                blocking=True,
                action=ReadinessAction(label=_tr("Abrir políticas", "Open policies", "Abrir políticas"), route="/enrichment/policies"),
            )
        )
    elif not active_rules:
        steps.append(
            ReadinessStep(
                key="policy",
                status="blocked",
                title=_tr("Política de enriquecimento", "Enrichment policy", "Política de enriquecimiento"),
                detail=_tr(
                    "A política {name} está habilitada mas não tem versão "
                    "publicada com regras. Habilitada sem versão, a coleta segue "
                    "adiante em silêncio.",
                    "Policy {name} is enabled but has no published version with "
                    "rules. Enabled without a version, collection carries on in "
                    "silence.",
                    "La política {name} está habilitada pero no tiene versión "
                    "publicada con reglas. Habilitada sin versión, la recolección "
                    "sigue en silencio.",
                    name=enabled_policies[0].name,
                ),
                blocking=True,
                action=ReadinessAction(label=_tr("Publicar versão", "Publish a version", "Publicar versión"), route=f"/enrichment/policies/{enabled_policies[0].id}"),
            )
        )
    else:
        extra = ""
        if len(enabled_policies) > 1:
            # Só a mais antiga vale. É a regra menos óbvia da feature e a causa
            # clássica do "editei e não mudou nada".
            outras = ", ".join(p.name for p in enabled_policies[1:])
            extra = _trn(
                len(enabled_policies) - 1,
                (
                    " Atenção: {outras} também está habilitada e NÃO é aplicada. "
                    "Vale uma por organização, a mais antiga.",
                    " Note: {outras} is also enabled and is NOT applied. One "
                    "policy per organization applies, the oldest one.",
                    " Atención: {outras} también está habilitada y NO se aplica. "
                    "Vale una por organización, la más antigua.",
                ),
                (
                    " Atenção: {outras} também estão habilitadas e NÃO são "
                    "aplicadas. Vale uma por organização, a mais antiga.",
                    " Note: {outras} are also enabled and are NOT applied. One "
                    "policy per organization applies, the oldest one.",
                    " Atención: {outras} también están habilitadas y NO se "
                    "aplican. Vale una por organización, la más antigua.",
                ),
                outras=outras,
            )
        steps.append(
            ReadinessStep(
                key="policy",
                status="warning" if extra else "ok",
                title=_tr("Política em vigor", "Policy in effect", "Política vigente"),
                detail=_trn(
                    len(active_rules),
                    ("{name} · 1 regra.", "{name} · 1 rule.", "{name} · 1 regla."),
                    ("{name} · {n} regras.", "{name} · {n} rules.", "{name} · {n} reglas."),
                    name=active_name, n=len(active_rules),
                )
                + extra,
                action=ReadinessAction(label=_tr("Abrir editor", "Open editor", "Abrir editor"), route=editor_route),
            )
        )

    # ── 2. Cache L2 ─────────────────────────────────────────────────────────
    cfg = _load_enrich_config(db)
    uses_remote, remote_names = _readiness_uses_remote(db, org_id)
    if not cfg.enabled:
        steps.append(
            ReadinessStep(
                key="subsystem",
                status="blocked",
                title=_tr("Subsistema de enriquecimento", "Enrichment subsystem", "Subsistema de enriquecimiento"),
                detail=_tr(
                    "Desligado na instalação inteira. Nenhuma política roda, em "
                    "nenhuma organização.",
                    "Off for the whole installation. No policy runs, in any "
                    "organization.",
                    "Apagado en toda la instalación. Ninguna política se ejecuta, "
                    "en ninguna organización.",
                ),
                blocking=True,
                action=ReadinessAction(
                    label=_tr(
                        "Configuração › Enriquecimento",
                        "Settings › Enrichment",
                        "Configuración › Enriquecimiento",
                    ),
                    route="/config?tab=enrichment",
                    scope="global",
                ),
            )
        )
    if not cfg.redis_configured and uses_remote:
        steps.append(
            ReadinessStep(
                key="cache_l2",
                status="blocked",
                title=_tr("Cache dedicado (Redis)", "Dedicated cache (Redis)", "Caché dedicada (Redis)"),
                detail=_tr(
                    "Não configurado, e esta organização usa consulta por lote "
                    "({names}), que não roda sem ele. É ajuste de administrador "
                    "global.",
                    "Not configured, and this organization uses batch lookups "
                    "({names}), which do not run without it. This is a global "
                    "administrator setting.",
                    "No configurado, y esta organización usa consultas por lote "
                    "({names}), que no funcionan sin él. Es un ajuste de "
                    "administrador global.",
                    names=", ".join(remote_names),
                ),
                blocking=True,
                action=ReadinessAction(
                    label=_tr(
                        "Configuração › Enriquecimento",
                        "Settings › Enrichment",
                        "Configuración › Enriquecimiento",
                    ),
                    route="/config?tab=enrichment",
                    scope="global",
                ),
            )
        )
    elif not cfg.redis_configured:
        steps.append(
            ReadinessStep(
                key="cache_l2",
                status="not_applicable",
                title=_tr("Cache dedicado (Redis)", "Dedicated cache (Redis)", "Caché dedicada (Redis)"),
                detail=_tr(
                    "Não configurado, e nenhuma regra desta organização usa fonte "
                    "por lote. Nada aqui está parado por causa disso.",
                    "Not configured, and no rule in this organization uses a batch "
                    "source. Nothing here is stopped because of it.",
                    "No configurado, y ninguna regla de esta organización usa una "
                    "fuente por lote. Nada aquí está detenido por eso.",
                ),
            )
        )
    else:
        steps.append(
            ReadinessStep(
                key="cache_l2",
                status="ok",
                title=_tr("Cache dedicado (Redis)", "Dedicated cache (Redis)", "Caché dedicada (Redis)"),
                detail=_tr(
                    "Configurado em {url}.", "Configured at {url}.",
                    "Configurada en {url}.", url=cfg.redis_url_masked() or "",
                ),
            )
        )

    # ── 3. Fontes ───────────────────────────────────────────────────────────
    #
    # Só as fontes que as REGRAS citam. Uma fonte cadastrada e não usada não é
    # problema de ninguém.
    cited = {meta["source"] for meta in active_rules if meta.get("source")}
    source_count = (
        db.query(models.EnrichmentSource.id)
        .filter(models.EnrichmentSource.organization_id == org_id)
        .count()
    )
    # Pela resolução do motor: a fonte que a matriz compartilha também serve.
    by_name = inheritance.resolve_sources(db, org_id, cited)
    faltando = sorted(n for n in cited if n not in by_name)
    sem_credencial = sorted(
        n
        for n in cited
        if n in by_name
        and not by_name[n].secret_ref
        and getattr(enrich_registry.get(str(by_name[n].enricher)), "required_secrets", ())
    )
    outro_provedor = sorted(
        {
            meta["source"]
            for meta in active_rules
            if meta.get("source") in by_name
            and str(by_name[meta["source"]].enricher) != meta["enricher"]
        }
    )
    # Publicada antes de a API exigir a fonte, a regra falha em todo ciclo.
    regras_sem_fonte = [
        meta["rule_id"]
        for meta in active_rules
        if not meta.get("source") and policy_check.needs_source(meta["enricher"])
    ]
    # Consulta respondida agora há pouco prova mais do que um teste manual.
    attempts = health.read_attempts(org_id) if active_rules else []
    repaired_at = {
        name: health.timestamp_of(source.last_test_at)
        for name, source in by_name.items()
        if source.last_test_ok
    }
    lookups = health.lookup_states(attempts or [], active_rules, repaired_at=repaired_at)
    private = _private_sources(db, org_id, cited, user)
    nunca_testada = sorted(
        n
        for n in cited
        if n in by_name
        and by_name[n].last_test_at is None
        and not (n in lookups and lookups[n].answered)
    )
    falhando = sorted(
        n for n in cited if n in by_name and by_name[n].last_test_ok is False
    )
    desabilitada = sorted(
        n for n in cited if n in by_name and not by_name[n].enabled
    )

    if not cited and not regras_sem_fonte:
        steps.append(
            ReadinessStep(
                key="sources",
                status="not_applicable",
                title=_tr("Fontes configuradas", "Configured sources", "Fuentes configuradas"),
                detail=_tr(
                    "Nenhuma regra desta organização cita fonte com credencial. "
                    "Fontes cadastradas: {n}.",
                    "No rule in this organization references a source with "
                    "credentials. Registered sources: {n}.",
                    "Ninguna regla de esta organización cita una fuente con "
                    "credencial. Fuentes registradas: {n}.",
                    n=source_count,
                ),
            )
        )
    elif regras_sem_fonte or faltando or sem_credencial or desabilitada or outro_provedor:
        problemas = []
        if regras_sem_fonte:
            problemas.append(_trn(
                len(regras_sem_fonte),
                ("regra sem fonte escolhida: {n}", "rule with no source chosen: {n}",
                 "regla sin fuente elegida: {n}"),
                ("regras sem fonte escolhida: {n}", "rules with no source chosen: {n}",
                 "reglas sin fuente elegida: {n}"),
                n=", ".join(regras_sem_fonte),
            ))
        if faltando:
            problemas.append(_trn(
                len(faltando),
                ("não cadastrada: {n}", "not registered: {n}", "no registrada: {n}"),
                ("não cadastradas: {n}", "not registered: {n}", "no registradas: {n}"),
                n=", ".join(faltando),
            ))
        if sem_credencial:
            problemas.append(_tr("sem credencial: {n}", "no credential: {n}", "sin credencial: {n}", n=", ".join(sem_credencial)))
        if desabilitada:
            problemas.append(_trn(
                len(desabilitada),
                ("desabilitada: {n}", "disabled: {n}", "deshabilitada: {n}"),
                ("desabilitadas: {n}", "disabled: {n}", "deshabilitadas: {n}"),
                n=", ".join(desabilitada),
            ))
        if outro_provedor:
            problemas.append(_tr(
                "de outro provedor que não o da regra: {n}",
                "from a provider other than the rule's: {n}",
                "de un proveedor distinto al de la regla: {n}",
                n=", ".join(outro_provedor),
            ))
        steps.append(
            ReadinessStep(
                key="sources",
                status="blocked",
                title=_tr("Fontes configuradas", "Configured sources", "Fuentes configuradas"),
                detail=_sentence(problemas),
                blocking=True,
                action=(
                    ReadinessAction(label=_tr("Abrir editor", "Open editor", "Abrir editor"), route=editor_route)
                    if regras_sem_fonte
                    else ReadinessAction(label=_tr("Abrir fontes", "Open sources", "Abrir fuentes"), route="/enrichment/sources")
                ),
            )
        )
    elif falhando or nunca_testada:
        problemas = []
        if falhando:
            # A mensagem do provedor é o que permite agir sem abrir log.
            detalhes = "; ".join(
                f"{n}: {_last_test_text(by_name[n], private=n in private).rstrip('. ')[:160]}"
                for n in falhando
            )
            problemas.append(_tr("último teste falhou ({d})", "last test failed ({d})", "la última prueba falló ({d})", d=detalhes))
        if nunca_testada:
            problemas.append(_trn(
                len(nunca_testada),
                ("nunca testada: {n}", "never tested: {n}", "nunca probada: {n}"),
                ("nunca testadas: {n}", "never tested: {n}", "nunca probadas: {n}"),
                n=", ".join(nunca_testada),
            ))
        steps.append(
            ReadinessStep(
                key="sources",
                status="warning",
                title=_tr("Fontes configuradas", "Configured sources", "Fuentes configuradas"),
                detail=_sentence(problemas),
                action=ReadinessAction(label=_tr("Abrir fontes", "Open sources", "Abrir fuentes"), route="/enrichment/sources"),
            )
        )
    else:
        steps.append(
            ReadinessStep(
                key="sources",
                status="ok",
                title=_tr("Fontes configuradas", "Configured sources", "Fuentes configuradas"),
                detail=_trn(
                    len(cited),
                    (
                        "1 fonte em uso, testada com sucesso.",
                        "1 source in use, tested successfully.",
                        "1 fuente en uso, probada con éxito.",
                    ),
                    (
                        "{n} fontes em uso, todas testadas com sucesso.",
                        "{n} sources in use, all tested successfully.",
                        "{n} fuentes en uso, todas probadas con éxito.",
                    ),
                    n=len(cited),
                ),
            )
        )

    # ── 4. Tabelas ──────────────────────────────────────────────────────────
    #
    # Tabela citada por regra e SEM versão publicada é o caso de suporte nº 2: a
    # carga falha a cada ciclo e o evento sai sem contexto, sem erro visível.
    tabelas_citadas = {meta.get("table") for meta in active_rules if meta.get("table")}
    tables = (
        db.query(models.EnrichmentTable)
        .filter(models.EnrichmentTable.organization_id == org_id)
        .all()
    )
    tbl_by_name = {t.name: t for t in tables}
    regras_sem_tabela = [
        meta["rule_id"]
        for meta in active_rules
        if policy_check.uses_table(meta["enricher"]) and not meta.get("table")
    ]
    tbl_faltando = sorted(n for n in tabelas_citadas if n not in tbl_by_name)
    tbl_sem_versao = sorted(
        n
        for n in tabelas_citadas
        if n in tbl_by_name and not tbl_by_name[n].current_version_id
    )

    if not tabelas_citadas and not regras_sem_tabela:
        steps.append(
            ReadinessStep(
                key="tables",
                status="not_applicable",
                title=_tr("Tabelas do cliente", "Customer tables", "Tablas del cliente"),
                detail=_tr(
                    "Nenhuma regra desta organização usa tabela. Tabelas "
                    "cadastradas: {n}.",
                    "No rule in this organization uses a table. Registered "
                    "tables: {n}.",
                    "Ninguna regla de esta organización usa tabla. Tablas "
                    "registradas: {n}.",
                    n=len(tables),
                ),
            )
        )
    elif tbl_faltando or tbl_sem_versao or regras_sem_tabela:
        problemas = []
        if regras_sem_tabela:
            problemas.append(_trn(
                len(regras_sem_tabela),
                ("regra sem tabela escolhida: {n}", "rule with no table chosen: {n}",
                 "regla sin tabla elegida: {n}"),
                ("regras sem tabela escolhida: {n}", "rules with no table chosen: {n}",
                 "reglas sin tabla elegida: {n}"),
                n=", ".join(regras_sem_tabela),
            ))
        if tbl_faltando:
            problemas.append(_trn(
                len(tbl_faltando),
                ("não cadastrada: {n}", "not registered: {n}", "no registrada: {n}"),
                ("não cadastradas: {n}", "not registered: {n}", "no registradas: {n}"),
                n=", ".join(tbl_faltando),
            ))
        if tbl_sem_versao:
            problemas.append(_tr("sem versão publicada: {n}", "no published version: {n}", "sin versión publicada: {n}", n=", ".join(tbl_sem_versao)))
        steps.append(
            ReadinessStep(
                key="tables",
                status="blocked",
                title=_tr("Tabelas do cliente", "Customer tables", "Tablas del cliente"),
                detail=_sentence(problemas),
                blocking=True,
                action=(
                    ReadinessAction(label=_tr("Abrir editor", "Open editor", "Abrir editor"), route=editor_route)
                    if regras_sem_tabela
                    else ReadinessAction(label=_tr("Abrir tabelas", "Open tables", "Abrir tablas"), route="/enrichment/tables")
                ),
            )
        )
    else:
        total = sum(
            1 for n in tabelas_citadas if tbl_by_name[n].current_version_id
        )
        steps.append(
            ReadinessStep(
                key="tables",
                status="ok",
                title=_tr("Tabelas do cliente", "Customer tables", "Tablas del cliente"),
                detail=_trn(
                    total,
                    (
                        "1 tabela em uso, com versão publicada.",
                        "1 table in use, with a published version.",
                        "1 tabla en uso, con versión publicada.",
                    ),
                    (
                        "{n} tabelas em uso, todas com versão publicada.",
                        "{n} tables in use, all with a published version.",
                        "{n} tablas en uso, todas con versión publicada.",
                    ),
                    n=total,
                ),
            )
        )

    # ── 5. Consultas ────────────────────────────────────────────────────────
    #
    # Os passos acima dizem que está CONFIGURADO. Este diz se está respondendo:
    # uma credencial revogada passa em todos eles e falha em 100% das consultas.
    if active_rules:
        steps.append(
            _lookups_step(org_id, active_rules, repaired_at, attempts, lookups, private)
        )

    return ReadinessResponse(
        organization_id=org_id,
        ready=not any(s.blocking for s in steps),
        state=_overall_state(steps),
        steps=steps,
        active_policy_name=active_name,
        active_policy_id=active_id,
    )


def _mute(row: Mapping[str, float]) -> bool:
    return health.unanswered_of(row) > 0 and not health.answered_of(row)


def _mostly_mute(row: Mapping[str, float]) -> bool:
    return health.unanswered_of(row) > health.answered_of(row)


#: Janela dos contadores na prontidão. Uma hora: o padrão do painel de métricas.
_LOOKUPS_MINUTES = 60
#: Janela de "agora". Quinze minutos cobrem três ciclos da coleta mais lenta.
_LOOKUPS_RECENT_MINUTES = 15


def _lookups_step(
    org_id: int,
    rules: List[Dict[str, Any]],
    repaired_at: Mapping[str, float],
    attempts: Optional[List[Dict[str, Any]]],
    states: Dict[str, health.LookupState],
    private: Set[str],
) -> ReadinessStep:
    """As consultas recentes estão respondendo?

    Julga pelo que aconteceu por último. Um acerto de meia hora atrás não vale
    contra a credencial revogada agora, e um teste aprovado só encerra as falhas
    que vieram antes dele.
    """
    title = _tr("Consultas", "Lookups", "Consultas")
    action = ReadinessAction(
        label=_tr("Abrir execução", "Open execution", "Abrir ejecución"),
        route="/enrichment/execution",
    )
    rule_ids = [meta["rule_id"] for meta in rules]
    tested = {
        meta["rule_id"]: repaired_at[meta["source"]]
        for meta in rules
        if repaired_at.get(meta.get("source") or "")
    }
    totals = health.read_rule_totals(org_id, rule_ids, _LOOKUPS_MINUTES)
    hour = health.read_rule_totals(org_id, rule_ids, _LOOKUPS_MINUTES, since=tested)
    recent = health.read_rule_totals(
        org_id, rule_ids, _LOOKUPS_RECENT_MINUTES, since=tested
    )
    if attempts is None or totals is None or hour is None or recent is None:
        return ReadinessStep(
            key="lookups",
            status="unknown",
            title=title,
            detail=_tr(
                "Não foi possível ler os resultados das consultas recentes.",
                "Could not read the results of recent lookups.",
                "No se pudieron leer los resultados de las consultas recientes.",
            ),
            action=action,
        )

    failing = {name: st for name, st in states.items() if st.failing}
    silent: List[str] = []
    mostly: List[str] = []
    unproven: List[str] = []
    for meta in rules:
        rule_id = meta["rule_id"]
        if str(meta.get("source") or rule_id) in failing:
            continue  # a causa já aparece pela fonte; repetir a regra só alonga a frase
        if _mute(hour[rule_id]):
            silent.append(rule_id)
        elif _mostly_mute(recent[rule_id] if any(recent[rule_id].values()) else hour[rule_id]):
            mostly.append(rule_id)
        elif (
            not health.answered_of(hour[rule_id])
            and (_mute(totals[rule_id]) or _mostly_mute(totals[rule_id]))
            and not states[str(meta.get("source") or rule_id)].answered
        ):
            unproven.append(rule_id)
    if failing or silent or mostly:
        parts = [
            _tr(
                "{name}: todas as últimas {n} consultas falharam. {why}",
                "{name}: all of the last {n} lookups failed. {why}",
                "{name}: todas las últimas {n} consultas fallaron. {why}",
                name=name,
                n=state.streak,
                why=_why(state, private=name in private),
            )
            for name, state in sorted(failing.items())
        ]
        if silent:
            parts.append(_tr(
                "sem resposta nenhuma na última hora: {n}",
                "no answer at all in the last hour: {n}",
                "sin ninguna respuesta en la última hora: {n}",
                n=", ".join(sorted(silent)),
            ))
        if mostly:
            parts.append(_tr(
                "a maior parte das consultas recentes ficou sem resposta: {n}",
                "most recent lookups got no answer: {n}",
                "la mayor parte de las consultas recientes quedó sin respuesta: {n}",
                n=", ".join(sorted(mostly)),
            ))
        return ReadinessStep(
            key="lookups", status="warning", title=title,
            detail="; ".join(parts) + ".", action=action,
        )
    if unproven:
        return ReadinessStep(
            key="lookups",
            status="no_data",
            title=title,
            detail=_tr(
                "A fonte passou no teste depois das últimas falhas. Falta uma consulta "
                "nova para confirmar: {n}.",
                "The source passed the test after the latest failures. A new lookup is "
                "still needed to confirm: {n}.",
                "La fuente pasó la prueba después de los últimos fallos. Falta una "
                "consulta nueva para confirmar: {n}.",
                n=", ".join(sorted(unproven)),
            ),
            action=action,
        )

    total = int(sum(health.answered_of(row) for row in totals.values()))
    if not total and not any(st.answered for st in states.values()):
        loaded = any(st.attempts for st in states.values())
        return ReadinessStep(
            key="lookups",
            status="no_data",
            title=title,
            detail=(
                _tr(
                    "As bases carregam sem erro, mas nenhum evento disparou regra "
                    "na última hora.",
                    "The data loads without errors, but no event triggered a rule "
                    "in the last hour.",
                    "Las bases se cargan sin error, pero ningún evento activó una "
                    "regla en la última hora.",
                )
                if loaded
                else _tr(
                    "Ainda não há consulta recente para confirmar que funciona. "
                    "Elas aparecem quando chegar evento que dispare alguma regra.",
                    "There is no recent lookup yet to confirm it works. They show up "
                    "when an event that triggers a rule arrives.",
                    "Todavía no hay una consulta reciente que confirme que funciona. "
                    "Aparecen cuando llegue un evento que active alguna regla.",
                )
            ),
            action=action,
        )
    return ReadinessStep(
        key="lookups",
        status="ok",
        title=title,
        detail=(
            _tr(
                "Consultas respondidas na última hora: {n}.",
                "Lookups answered in the last hour: {n}.",
                "Consultas respondidas en la última hora: {n}.",
                n=_grouped(total),
            )
            if total
            else _tr(
                "As últimas consultas foram respondidas.",
                "The latest lookups were answered.",
                "Las últimas consultas fueron respondidas.",
            )
        ),
        action=action,
    )


# ── duplicar política para outra organização ────────────────────────────────


class PolicyDuplicateRequest(BaseModel):
    """Copia as regras de uma política para OUTRA organização.

    Não é "compartilhar": cada organização fica com a própria política, com
    versionamento e rollback próprios. É a versão manual — e disponível na
    edição Community — do mecanismo que a matriz usa para aplicar um modelo às
    filhas, e funciona pela mesma razão estrutural: a regra cita tabela e fonte
    **por nome**, nunca por id, então o mesmo documento vale em qualquer
    organização que tenha os nomes correspondentes.
    """

    target_organization_id: int
    #: Vazio ⇒ mesmo nome da origem. Único por organização, então duplicar para
    #: uma org que já tem uma política com esse nome exige outro.
    name: Optional[str] = Field(None, max_length=120)
    commit_message: str = Field("duplicada de outra organização", max_length=500)


class PolicyDuplicatePreflight(BaseModel):
    """O que falta na organização de destino para as regras funcionarem lá."""

    target_organization_id: int
    #: ``True`` quando nada impede a duplicação.
    ok: bool
    missing_tables: List[str] = Field(default_factory=list)
    missing_sources: List[str] = Field(default_factory=list)
    #: Tabelas que existem no destino mas ainda não têm versão publicada. Não
    #: bloqueia a cópia — bloqueia o funcionamento, e por isso vira aviso.
    tables_without_version: List[str] = Field(default_factory=list)
    name_conflict: bool = False


def _duplicate_preflight(
    db: Session, compiled, target_org: int, name: str
) -> PolicyDuplicatePreflight:
    """Checa os pré-requisitos POR NOME na organização de destino.

    Roda antes de copiar porque o modo de falha, se não rodasse, seria mudo: a
    política nasceria válida no destino e a carga da tabela falharia a cada
    ciclo, num log de worker que ninguém lê.
    """
    missing_tables = sorted(_missing_tables(db, target_org, compiled))
    # Uma fonte compartilhada PELA MATRIZ também atende a filha; ignorar isso
    # marcaria como faltante uma credencial que de fato está disponível lá.
    missing_sources = _missing_sources(db, target_org, compiled)

    referenced_tables = {r.table for r in compiled.rules if r.table}
    sem_versao = sorted(
        str(t.name)
        for t in db.query(models.EnrichmentTable)
        .filter(
            models.EnrichmentTable.organization_id == target_org,
            models.EnrichmentTable.name.in_(list(referenced_tables) or [""]),
        )
        .all()
        if not t.current_version_id
    )

    conflict = (
        db.query(models.EnrichmentPolicy)
        .filter(
            models.EnrichmentPolicy.organization_id == target_org,
            models.EnrichmentPolicy.name == name,
        )
        .first()
        is not None
    )

    return PolicyDuplicatePreflight(
        target_organization_id=target_org,
        ok=not (missing_tables or missing_sources or conflict),
        missing_tables=missing_tables,
        missing_sources=missing_sources,
        tables_without_version=sem_versao,
        name_conflict=conflict,
    )


def _policy_current_rules(db: Session, policy: models.EnrichmentPolicy):
    """``(documento, compilado)`` da versão vigente. 422 se não houver."""
    version = (
        db.get(models.EnrichmentPolicyVersion, policy.current_version_id)
        if policy.current_version_id
        else None
    )
    if version is None:
        raise _policy_without_version()
    doc = json.loads(version.rules or "{}")
    return doc, compile_policy(doc)


@router.post(
    "/policies/{policy_id}/duplicate-preflight",
    response_model=PolicyDuplicatePreflight,
)
def duplicate_policy_preflight(
    policy_id: str,
    payload: PolicyDuplicateRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyDuplicatePreflight:
    """Diz o que falta ANTES de copiar. Não muda nada."""
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    # O destino também precisa ser visível: sem esta checagem, o preflight
    # responderia sobre a configuração de uma organização que o chamador não
    # enxerga — vazamento por mensagem de erro. ``_resolve_target_org`` é o
    # mesmo gate que a criação usa, e recusa org fora da subárvore.
    target_org = _resolve_target_org(user, int(payload.target_organization_id))
    _, compiled = _policy_current_rules(db, row)
    return _duplicate_preflight(db, compiled, target_org, (payload.name or row.name))


def _duplicate_blocked(name: str, pre: PolicyDuplicatePreflight) -> ApiError:
    parts: List[Tuple[str, str, str]] = []
    if pre.name_conflict:
        parts.append((
            f"já existe uma política chamada {name}",
            f"a policy called {name} already exists",
            f"ya existe una política llamada {name}",
        ))
    for missing, pt, en, es in (
        (pre.missing_tables, "faltam as tabelas", "missing tables", "faltan las tablas"),
        (pre.missing_sources, "faltam as fontes", "missing sources", "faltan las fuentes"),
    ):
        if missing:
            listed = ", ".join(missing)
            parts.append((f"{pt} {listed}", f"{en} {listed}", f"{es} {listed}"))
    return _invalid(
        "enrichment.duplicate_blocked",
        "Não dá para copiar para esta organização: " + _braces("; ".join(p[0] for p in parts)) + ".",
        "Cannot copy to this organization: " + _braces("; ".join(p[1] for p in parts)) + ".",
        "No se puede copiar a esta organización: " + _braces("; ".join(p[2] for p in parts)) + ".",
        field="name" if pre.name_conflict else None,
        missing_tables=pre.missing_tables,
        missing_sources=pre.missing_sources,
    )


@router.post(
    "/policies/{policy_id}/duplicate",
    response_model=PolicyRead,
    status_code=status.HTTP_201_CREATED,
)
def duplicate_policy(
    policy_id: str,
    payload: PolicyDuplicateRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyRead:
    """Cria, na organização de destino, uma política DESABILITADA com as mesmas
    regras e a primeira versão já publicada.

    Desabilitada de propósito: copiar não pode colocar regra no caminho quente
    de outro tenant sem alguém decidir isso explicitamente. Vale uma política
    por organização, e habilitar a cópia enquanto outra já roda seria uma
    surpresa cara.
    """
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    target_org = _resolve_target_org(user, int(payload.target_organization_id))
    doc, compiled = _policy_current_rules(db, row)
    name = (payload.name or row.name).strip()

    pre = _duplicate_preflight(db, compiled, target_org, name)
    if not pre.ok:
        raise _duplicate_blocked(name, pre)

    novo = models.EnrichmentPolicy(
        organization_id=target_org,
        name=name,
        description=row.description,
        enabled=False,
    )
    db.add(novo)
    db.flush()

    version = models.EnrichmentPolicyVersion(
        policy_id=novo.id,
        version_number=1,
        rules=json.dumps(doc, sort_keys=True, separators=(",", ":")),
        author_user_id=app_auth.persistable_user_id(user),
        commit_message=payload.commit_message,
    )
    db.add(version)
    db.flush()
    novo.current_version_id = version.id
    db.commit()
    db.refresh(novo)
    logger.info(
        "enrichment: política %s duplicada de org=%s para org=%s",
        name,
        row.organization_id,
        target_org,
    )
    return _policy_read(db, novo)


# ── modelo da matriz: aplicar às organizações filhas (Enterprise) ───────────
#
# O runtime NÃO muda. ``load_policy_for_org`` continua lendo a política da
# própria organização pelo ponteiro ``current_version_id``; a herança acontece
# por MATERIALIZAÇÃO — cada filha ganha uma versão própria, com histórico e
# rollback próprios — e não por um segundo caminho de resolução.
#
# Isso não é detalhe de implementação: um caminho "se não achar na org, procure
# na matriz" faria a política da matriz valer em qualquer tenant cuja própria
# política falhasse ao carregar, que é exatamente o vazamento cross-tenant que
# esta feature inteira existe para não ter.


class TemplateApplyTarget(BaseModel):
    """Uma organização candidata a receber o modelo."""

    organization_id: int
    organization_name: Optional[str] = None
    #: "ready" | "applied" | "blocked" | "overridden" | "up_to_date"
    status: str
    #: Política da filha que receberia (ou já recebeu) o modelo.
    policy_id: Optional[str] = None
    policy_name: Optional[str] = None
    #: Versão do modelo que a filha já tem aplicada, se houver.
    applied_version_id: Optional[str] = None
    missing_tables: List[str] = Field(default_factory=list)
    missing_sources: List[str] = Field(default_factory=list)
    tables_without_version: List[str] = Field(default_factory=list)
    #: Nome da política PRÓPRIA que vence o modelo, quando ``overridden``.
    overriding_policy: Optional[str] = None
    #: A política herdada da filha está ligada? ``None`` = a filha ainda não
    #: tem política herdada.
    enabled: Optional[bool] = None


class TemplateApplyPreflight(BaseModel):
    template_policy_id: str
    template_version_id: Optional[str] = None
    targets: List[TemplateApplyTarget] = Field(default_factory=list)


class TemplateApplyRequest(BaseModel):
    """Aplica a versão vigente do modelo às organizações escolhidas."""

    organization_ids: List[int] = Field(default_factory=list)
    commit_message: str = Field("aplicado do modelo da matriz", max_length=500)
    #: Ligar a política herdada em cada filha aplicada. ``False`` preserva o
    #: comportamento original (a cópia nasce desligada; quem opera o cliente
    #: liga). Nunca liga por cima de política própria ligada.
    enable: bool = False


class TemplateApplyResult(BaseModel):
    applied: List[TemplateApplyTarget] = Field(default_factory=list)
    skipped: List[TemplateApplyTarget] = Field(default_factory=list)


def _require_multi_tenant() -> None:
    if not edition.feature_enabled("multi_tenant"):
        raise ApiError(
            "enrichment.template_requires_enterprise",
            status.HTTP_403_FORBIDDEN,
            messages={
                "pt": (
                    "Aplicar um modelo de política às organizações filhas exige a "
                    "edição Enterprise. Na Community, use 'copiar para outra "
                    "organização', que faz o mesmo uma de cada vez."
                ),
                "en": (
                    "Applying a policy template to child organizations requires the "
                    "Enterprise edition. In Community, use 'copy to another "
                    "organization', which does the same one at a time."
                ),
                "es": (
                    "Aplicar una plantilla de política a las organizaciones filiales "
                    "requiere la edición Enterprise. En Community, usa 'copiar a otra "
                    "organización', que hace lo mismo una por vez."
                ),
            },
        )


_child_org_ids = inheritance.descendant_org_ids
_inherited_policy = inheritance.inherited_policy


def _template_target(
    db: Session, template: models.EnrichmentPolicy, compiled, version_id: str, org_id: int
) -> TemplateApplyTarget:
    """Estado de UMA filha diante do modelo."""
    return TemplateApplyTarget(
        **asdict(inheritance.template_target(db, template, compiled, version_id, org_id))
    )


def _not_a_template() -> ApiError:
    return _invalid(
        "enrichment.not_a_template",
        "Esta política não está marcada como modelo da matriz.",
        "This policy is not marked as the parent organization's template.",
        "Esta política no está marcada como plantilla de la matriz.",
    )


def _template_apply_conflict() -> ApiError:
    return ApiError(
        "enrichment.template_apply_conflict",
        status.HTTP_409_CONFLICT,
        messages={
            "pt": "Outra alteração ligou uma política numa das organizações ao mesmo tempo. Nada foi aplicado; confira a verificação prévia e tente de novo.",
            "en": "Another change enabled a policy in one of the organizations at the same time. Nothing was applied; review the preflight and try again.",
            "es": "Otro cambio activó una política en una de las organizaciones al mismo tiempo. No se aplicó nada; revisa la verificación previa e inténtalo de nuevo.",
        },
    )


@router.post("/policies/{policy_id}/template", response_model=PolicyRead)
def set_policy_template(
    policy_id: str,
    is_template: bool = Query(...),
    sync: Optional[bool] = Query(
        None,
        description="Manter as filhas sincronizadas: publicar reaplica, filha nova recebe.",
    ),
    enable_children: Optional[bool] = Query(
        None, description="Na sincronização, ligar a política herdada da filha."
    ),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> PolicyRead:
    """Marca (ou desmarca) a política como modelo da matriz.

    Marcar não muda NADA no runtime: a política segue valendo só na org dela. O
    que a marca habilita é o "aplicar às filhas" — e é por isso que ela pode ser
    retirada a qualquer momento sem efeito sobre as versões já aplicadas, que
    são versões próprias de cada filha.

    Exige que a organização tenha filhas: marcar como modelo uma política de
    organização folha produziria um botão que nunca tem a quem aplicar.

    ``sync=true`` torna o modelo SINCRONIZADO e já aplica nas filhas agora;
    ``enable_children`` decide se a herdada é ligada. Desmarcar o modelo
    desliga os dois — sem apagar nada que as filhas já receberam.
    """
    _require_multi_tenant()
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")

    if is_template and not _child_org_ids(db, int(row.organization_id)):
        raise _invalid(
            "enrichment.template_without_children",
            "Esta organização não tem filiais para receber o modelo.",
            "This organization has no child organizations to receive the template.",
            "Esta organización no tiene filiales que reciban la plantilla.",
        )

    row.is_template = bool(is_template)
    if not row.is_template:
        row.template_sync = False
        row.template_enable_children = False
    else:
        if sync is not None:
            row.template_sync = bool(sync)
        if enable_children is not None:
            row.template_enable_children = bool(enable_children)
    db.commit()
    if row.is_template and row.template_sync:
        _sync_template_after_change(db, row, user)
    db.refresh(row)
    return _policy_read(db, row)


@router.post(
    "/policies/{policy_id}/template-preflight", response_model=TemplateApplyPreflight
)
def template_apply_preflight(
    policy_id: str,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TemplateApplyPreflight:
    """O que acontece em CADA filha se o modelo for aplicado. Não muda nada.

    Roda antes porque o pré-requisito ausente, sem isto, viraria carga de tabela
    falhando a cada ciclo em N organizações ao mesmo tempo — multiplicando por N
    o modo de falha mudo que esta feature inteira persegue.
    """
    _require_multi_tenant()
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    if not row.is_template:
        raise _not_a_template()
    _doc, compiled = _policy_current_rules(db, row)
    version_id = str(row.current_version_id)

    targets = [
        _template_target(db, row, compiled, version_id, org_id)
        for org_id in _child_org_ids(db, int(row.organization_id))
    ]
    return TemplateApplyPreflight(
        template_policy_id=str(row.id),
        template_version_id=version_id,
        targets=targets,
    )


@router.post("/policies/{policy_id}/apply-template", response_model=TemplateApplyResult)
def apply_template(
    policy_id: str,
    payload: TemplateApplyRequest,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(_db),
) -> TemplateApplyResult:
    """Publica uma versão DERIVADA em cada filha escolhida.

    Nunca aplica onde o preflight bloqueia — e a decisão é recalculada aqui, não
    herdada da chamada anterior: entre ver a tela e clicar, alguém pode ter
    apagado a tabela que a regra cita, e aplicar mesmo assim colocaria N
    organizações num estado que a tela acabara de dizer ser impossível.

    A cópia criada nasce DESABILITADA, como em ``duplicate``. A já existente
    mantém o estado que tinha: uma filha que já rodava o modelo continua
    rodando, com a versão nova; uma que estava desligada segue desligada, e
    quem opera aquele cliente decide quando ligar. ``enable=true`` inverte isso
    para o MSP que quer UMA política para todos — e ainda assim nunca liga por
    cima de política própria ligada (a filha fica ``overridden``).
    """
    _require_multi_tenant()
    row = _assert_visible(db.get(models.EnrichmentPolicy, policy_id), user, "policy")
    if not row.is_template:
        raise _not_a_template()
    doc, compiled = _policy_current_rules(db, row)
    version_id = str(row.current_version_id)

    filhas = set(_child_org_ids(db, int(row.organization_id)))
    pedidas = [int(i) for i in payload.organization_ids]
    fora = sorted(set(pedidas) - filhas)
    if fora:
        # Aplicar fora da subárvore seria escrever política na organização de
        # outra árvore de tenants — o furo cross-tenant que a feature evita.
        raise _invalid(
            "enrichment.template_target_outside_subtree",
            "Há organização que não é filial desta matriz: {ids}.",
            "Some organizations are not children of this parent: {ids}.",
            "Hay organizaciones que no son filiales de esta matriz: {ids}.",
            field="organization_ids",
            ids=", ".join(str(i) for i in fora),
        )

    applied, skipped = inheritance.apply_template(
        db,
        row,
        doc,
        compiled,
        version_id,
        pedidas,
        author_user_id=app_auth.persistable_user_id(user),
        commit_message=payload.commit_message,
        enable=payload.enable,
    )
    try:
        db.commit()
    except IntegrityError:
        # Outra requisição ligou uma política numa das filhas entre o preflight
        # recalculado e o commit. O índice único recusa; nada é aplicado.
        db.rollback()
        raise _template_apply_conflict()
    logger.info(
        "enrichment: modelo %s aplicado a %d organização(ões), %d pulada(s)",
        row.name,
        len(applied),
        len(skipped),
    )
    return TemplateApplyResult(
        applied=[TemplateApplyTarget(**asdict(a)) for a in applied],
        skipped=[TemplateApplyTarget(**asdict(x)) for x in skipped],
    )

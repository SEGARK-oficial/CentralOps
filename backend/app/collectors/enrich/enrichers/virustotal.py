"""Enricher **VirusTotal** — lookup remoto, resolvido em bulk (ADR-LOCAL-0002).

Ao contrário do OpenCTI, aqui não há como materializar tabela local: a base do
VirusTotal é o mundo inteiro. Então este é o caso REMOTO, e ele carrega todas as
restrições que vêm com isso.

**Os números que definem o desenho** (limites públicos da API v3):

- chave pública: **4 requisições/minuto**, 500/dia, ~15,5 mil/mês;
- chave premium: negociada, tipicamente ordens de grandeza acima;
- **não existe endpoint de lote** para IP/domínio/hash — cada chave é uma requisição.

A 4 req/min, uma chave pública resolve **240 indicadores por hora**. Um pipeline de
SOC vê isso em segundos. Portanto:

1. o enricher é ``mode="remote"`` e resolve só no flush do lote, nunca por evento;
2. as chaves do lote são deduplicadas antes (200 eventos do mesmo host = 1 chamada);
3. a política **precisa** de um ``when`` restritivo — o exemplo canônico é excluir
   RFC1918 e ativos já conhecidos. Sem isso o free tier queima em segundos, e essa
   é a razão de o campo existir na DSL;
4. ``egress="third_party"``: um IP do cliente indo para o VirusTotal é um evento de
   privacidade, não um detalhe de rede. A UI exibe isso com destaque e exige opt-in.

**Sobre a política de retentativa: não há.** Um 429 aqui significa que a cota
acabou; repetir dentro do mesmo lote só consome o que sobrou e atrasa o ciclo. Cota,
429, credencial recusada e IP interno seguem o esqueleto comum (``..remote``).
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

import aiohttp
from pydantic import Field, field_validator

from ..contract import EnrichContext, EnricherCapabilities, EnricherRegistration
from ..registry import register
from ..remote import (
    ProviderUnauthorized,
    RemoteBatchConfig,
    RemoteQuotaExceeded,
    read_json,
    resolve_api_key,
    resolve_bulk,
)

_API_BASE = "https://www.virustotal.com/api/v3"

#: ``key_kind`` → segmento de path da API v3. ``url`` fica de fora de propósito: o
#: endpoint de URL exige o id em base64-urlsafe SEM padding do próprio URL, uma
#: regra de codificação que erra silencioso (devolve 404 em vez de erro de formato)
#: e merece um enricher próprio, não um ramo escondido aqui.
_KIND_TO_PATH: Mapping[str, str] = {
    "ip": "ip_addresses",
    "domain": "domains",
    "file_hash": "files",
}


class VirusTotalConfig(RemoteBatchConfig):
    #: Tipo de chave que ESTA instância resolve. Uma instância por tipo mantém o
    #: contrato bulk simples (uma lista homogênea de chaves) e evita adivinhar o
    #: endpoint pelo formato da string — heurística que erra em hash vs domínio.
    key_kind: str = Field("ip", description="ip | domain | file_hash")
    #: Defaults = chave pública (4/min, 500/dia). Chave premium: suba os dois.
    requests_per_minute: int = Field(4, ge=1, le=100_000)
    requests_per_day: Optional[int] = Field(500, ge=1, le=10_000_000)

    @field_validator("key_kind")
    @classmethod
    def _validate_key_kind(cls, value: str) -> str:
        """Valida ``key_kind`` por VALIDATOR, não por ``model_post_init``.

        Não é estilo: sob Cython (a imagem de produção compila
        ``app/collectors`` inteiro em ``.so``) um ``model_post_init`` definido no
        corpo da classe vira ``cyfunction``, e o ``inspect_namespace`` do pydantic
        não o reconhece como método — trata como **campo sem anotação** e levanta
        ``PydanticUserError`` na criação da classe. O import do módulo falha, o
        ``try/except`` do pacote de enrichers o engole, e o VirusTotal
        simplesmente NÃO EXISTE na imagem, sem erro visível.

        Passou em toda a suíte local (Python puro) e só apareceu no gate compilado
        do build. O decorador sobrevive porque o pydantic detecta o
        ``PydanticDescriptorProxy`` pelo tipo, não pela natureza da função.
        """
        if value not in _KIND_TO_PATH:
            raise ValueError(
                f"key_kind inválido: {value!r}. Válidos: {sorted(_KIND_TO_PATH)}"
            )
        return value


#: O 429 do esqueleto comum. O nome próprio fica por compatibilidade.
VirusTotalQuotaExceeded = RemoteQuotaExceeded


_CAPS = EnricherCapabilities(
    key_kinds=frozenset({"ip", "domain", "file_hash"}),
    mode="remote",
    # Não há endpoint de lote — o "bulk" é concorrência limitada sobre chaves
    # distintas. Declarar False seria mentir para o runtime, que usa isso para
    # decidir se vale deduplicar.
    supports_bulk=True,
    p99_budget_ms=2_000.0,
    # TTL longo de propósito: o veredito do VT sobre um IP muda em dias, não em
    # minutos, e a cota é o recurso escasso.
    suggested_ttl_s=21_600,
    # Negative caching curto: um indicador desconhecido HOJE pode ser catalogado
    # amanhã, e cachear "não sei" por 6h desperdiçaria a janela de detecção.
    suggested_negative_ttl_s=900,
    emits_pii=False,
    license="VirusTotal Terms of Service",
    redistributable=False,
    egress="third_party",
)


class VirusTotalEnricher:
    caps = _CAPS

    def __init__(self, config: Mapping[str, Any]) -> None:
        self._cfg = VirusTotalConfig(**dict(config or {}))

    async def resolve(
        self, keys: Sequence[str], ctx: EnrichContext
    ) -> Mapping[str, Optional[Mapping[str, Any]]]:
        api_key = await _resolve_api_key(ctx)
        if not api_key:
            raise ProviderUnauthorized(
                "VirusTotal sem API key: cadastre a credencial na fonte configurada"
            )
        path = _KIND_TO_PATH[self._cfg.key_kind]

        async def fetch(
            session: aiohttp.ClientSession, key: str
        ) -> Optional[Mapping[str, Any]]:
            # ``:`` fica cru para o IPv6 seguir como a API o documenta.
            async with session.get(f"{_API_BASE}/{path}/{quote(key, safe=':')}") as resp:
                return flatten(await read_json(resp, name="virustotal"))

        return await resolve_bulk(
            name="virustotal", keys=keys, cfg=self._cfg, quota_identity=api_key,
            headers={"x-apikey": api_key, "Accept": "application/json"},
            fetch=fetch, only_public_ips=self._cfg.key_kind == "ip",
            on_result=ctx.on_result,
        )


def flatten(body: Any) -> Optional[Mapping[str, Any]]:
    """Resposta da API v3 em campos planos. ``None`` = desconhecido (404), MISS legítimo."""
    if body is None:
        return None
    attrs = (body.get("data") or {}).get("attributes") or {}
    stats = attrs.get("last_analysis_stats") or {}
    malicious = int(stats.get("malicious") or 0)
    suspicious = int(stats.get("suspicious") or 0)
    harmless = int(stats.get("harmless") or 0)
    undetected = int(stats.get("undetected") or 0)
    total = malicious + suspicious + harmless + undetected

    return {
        "malicious": malicious,
        "suspicious": suspicious,
        "harmless": harmless,
        "undetected": undetected,
        "total_engines": total,
        # Fração, não contagem: "5 engines" não é comparável entre indicadores
        # (o número de engines varia), enquanto a fração é.
        "malicious_ratio": round(malicious / total, 4) if total else 0.0,
        "reputation": attrs.get("reputation"),
        "last_analysis_date": attrs.get("last_analysis_date"),
        "tags": attrs.get("tags") or [],
        "source": "virustotal",
    }


async def _resolve_api_key(ctx: EnrichContext) -> Optional[str]:
    return await resolve_api_key(ctx)


register(
    EnricherRegistration(
        name="virustotal",
        factory=lambda cfg: VirusTotalEnricher(cfg),
        caps=_CAPS,
        config_schema=VirusTotalConfig,
        required_secrets=("api_key",),
        label="VirusTotal",
        category="Threat Intel",
        description=(
            "Reputação de IP, domínio ou hash pela API v3 do VirusTotal. Resolvido "
            "em lote no fim do ciclo, com deduplicação de chaves e teto por lote. "
            "ATENÇÃO: a chave pública permite 4 consultas por minuto, use um `when` "
            "restritivo. Indicadores do seu ambiente são enviados a um terceiro."
        ),
        icon_id="virustotal",
        docs_url="https://docs.virustotal.com/reference/overview",
        tier="beta",
        order=20,
        output_fields={
            "malicious": "Engines que classificaram como malicioso",
            "suspicious": "Engines que classificaram como suspeito",
            "harmless": "Engines que classificaram como inofensivo",
            "undetected": "Engines sem detecção",
            "total_engines": "Total de engines que responderam",
            "malicious_ratio": "malicious / total_engines (0.0-1.0)",
            "reputation": "Score de reputação da comunidade VirusTotal",
            "last_analysis_date": "Epoch da última análise",
            "tags": "Tags atribuídas pelo VirusTotal",
            "source": "Constante 'virustotal', proveniência",
        },
    )
)

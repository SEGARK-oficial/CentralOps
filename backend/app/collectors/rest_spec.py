"""Contrato do conector REST declarativo: o que o operador descreve em vez de codar.

Só ``GET`` com resposta JSON, que é a forma da imensa maioria das APIs de log. Tudo
é caminho RELATIVO à URL base da integração: a credencial nunca sai para um host que
quem cadastrou a integração não digitou.

``check_spec`` faz a validação cruzada. Módulo de funções de propósito: na imagem
compilada em Cython, método de instância em ``BaseModel`` quebra.
"""
from __future__ import annotations

import re
from typing import Annotated, Dict, List, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from .normalize.dotpath import compile_source

SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_STREAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_PARAM_RE = re.compile(r"^[A-Za-z0-9_.$\[\]-]{1,80}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,80}$")
#: Cabeçalhos que carregam credencial ou mudam o destino do pedido.
_FORBIDDEN_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "host", "content-length",
     "transfer-encoding", "connection"}
)
#: Nome de cabeçalho fixo com cara de credencial: a definição é global e legível.
_SECRET_HINT = re.compile(r"(token|secret|password|api-?key|auth)", re.I)


def _path(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or any(c in value for c in "?#\\ \r\n\t")
        or ".." in value.split("/")
    ):
        raise ValueError("use um caminho relativo que comece com '/', sem '?', '#' ou '..'")
    return value


def _expr(value: str) -> str:
    try:
        compile_source(value)
    except Exception as exc:  # noqa: BLE001 — vira 422 com o motivo
        raise ValueError(f"expressão JMESPath inválida: {exc}") from None
    return value


def _match(pattern: re.Pattern, message: str):
    def _check(value: str) -> str:
        if not pattern.match(value):
            raise ValueError(message)
        return value

    return _check


Path = Annotated[str, Field(max_length=500), AfterValidator(_path)]
Expr = Annotated[str, Field(min_length=1, max_length=300), AfterValidator(_expr)]
Param = Annotated[str, AfterValidator(_match(_PARAM_RE, "nome de parâmetro inválido"))]
StreamName = Annotated[
    str, AfterValidator(_match(_STREAM_RE, "use a-z, 0-9 e '_', começando por letra"))
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthSpec(_Strict):
    type: Literal["none", "bearer", "header", "query", "basic", "oauth2_client_credentials"]
    #: Nome do cabeçalho ou do parâmetro (``header`` e ``query``).
    name: Optional[Param] = None
    #: Texto antes do valor no cabeçalho (ex.: ``"SSWS "``).
    prefix: Annotated[str, Field(max_length=40, pattern=r"^[\x20-\x7e]*$")] = ""
    token_path: Optional[Path] = None
    scope: Optional[Annotated[str, Field(max_length=500)]] = None
    #: O servidor de token fica em outro host: a integração pede uma segunda URL.
    separate_host: bool = False


class PaginationSpec(_Strict):
    type: Literal["none", "page", "offset", "cursor", "link_header", "next_url"] = "none"
    param: Optional[Param] = None
    size_param: Optional[Param] = None
    page_size: Annotated[int, Field(ge=1, le=10_000)] = 100
    first_page: Annotated[int, Field(ge=0, le=1)] = 1
    #: Onde a resposta traz o próximo cursor ou a próxima URL.
    next_path: Optional[Expr] = None


class CursorSpec(_Strict):
    """Coleta incremental por tempo: ``param`` recebe o último instante visto."""

    param: Param
    #: Campo de tempo DENTRO do registro.
    field: Expr
    format: Literal["iso", "epoch_s", "epoch_ms"] = "iso"
    lookback_minutes: Annotated[int, Field(ge=1, le=43_200)] = 60
    #: Quanto reler a cada ciclo, para registro que a API indexa com atraso.
    overlap_minutes: Annotated[int, Field(ge=0, le=1_440)] = 5


class StreamSpec(_Strict):
    name: StreamName
    description: Annotated[str, Field(max_length=300)] = ""
    path: Path
    query: Annotated[Dict[Param, Annotated[str, Field(max_length=500)]], Field(max_length=30)] = {}
    #: Lista de registros na resposta. ``@`` = a própria raiz.
    records_path: Expr = "@"
    #: ID único do registro. Sem ele, o dedupe usa o conteúdo inteiro.
    id_path: Optional[Expr] = None
    pagination: PaginationSpec = PaginationSpec()
    cursor: Optional[CursorSpec] = None
    schedule_seconds: Annotated[int, Field(ge=60, le=86_400)] = 300
    ocsf_class_uid: int = 0


class ConnectorSpec(_Strict):
    auth: AuthSpec
    headers: Annotated[Dict[str, Annotated[str, Field(max_length=500)]], Field(max_length=20)] = {}
    #: Exemplo mostrado no formulário da integração; nunca é usado para conectar.
    base_url_example: Annotated[str, Field(max_length=300)] = ""
    streams: Annotated[List[StreamSpec], Field(min_length=1, max_length=30)]


def check_spec(spec: ConnectorSpec) -> None:
    """Regras entre campos. Levanta ``ValueError`` com o caminho do campo."""
    from .normalize.ocsf.classes import is_valid_class_uid

    auth = spec.auth
    if auth.type in ("header", "query") and not auth.name:
        raise ValueError("auth.name: informe o nome do cabeçalho ou do parâmetro")
    if auth.type == "header" and (
        not _HEADER_RE.match(auth.name or "")
        or (auth.name or "").lower() in _FORBIDDEN_HEADERS - {"authorization"}
    ):
        raise ValueError(f"auth.name: cabeçalho não permitido: {auth.name!r}")
    if auth.type == "oauth2_client_credentials" and not auth.token_path:
        raise ValueError("auth.token_path: informe o caminho do endpoint de token")
    for name, value in spec.headers.items():
        if (
            not _HEADER_RE.match(name)
            or name.lower() in _FORBIDDEN_HEADERS
            or _SECRET_HINT.search(name)
        ):
            raise ValueError(
                f"headers: {name!r} não é permitido aqui; credencial vai na autenticação"
            )
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError(f"headers: valor inválido em {name!r}")
    names = [s.name for s in spec.streams]
    if len(set(names)) != len(names):
        raise ValueError("streams: nomes repetidos")
    for stream in spec.streams:
        where = f"streams.{stream.name}"
        page = stream.pagination
        if page.type in ("page", "offset", "cursor") and not page.param:
            raise ValueError(f"{where}.pagination.param: obrigatório para {page.type!r}")
        if page.type in ("cursor", "next_url") and not page.next_path:
            raise ValueError(f"{where}.pagination.next_path: obrigatório para {page.type!r}")
        used = [page.param, page.size_param, stream.cursor.param if stream.cursor else None,
                auth.name if auth.type == "query" else None, *stream.query]
        used = [u for u in used if u]
        if len(set(used)) != len(used):
            raise ValueError(f"{where}: o mesmo parâmetro aparece em mais de um lugar")
        if not is_valid_class_uid(stream.ocsf_class_uid):
            raise ValueError(f"{where}.ocsf_class_uid: classe não suportada")

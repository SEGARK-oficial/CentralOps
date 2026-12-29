"""OpenAPI/Swagger → rascunho de conector REST.

Um documento OpenAPI descreve endpoints, não coleta: quase nunca diz qual parâmetro é
o cursor, qual campo é o ID ou se a API devolve em ordem. O importador preenche o que
dá para deduzir pelos NOMES e devolve em ``review`` o que o operador precisa conferir
com a prévia. Nada aqui é gravado e nenhuma URL do documento é aberta.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import yaml

from .rest_spec import AuthSpec, CursorSpec, PaginationSpec, StreamSpec

MAX_BYTES = 5 * 1024 * 1024
#: O parser YAML é bem mais lento que o de JSON: o teto é menor.
MAX_YAML_BYTES = 2 * 1024 * 1024
MAX_OPERATIONS = 500
_MAX_REF_HOPS = 20

_LOG_WORDS = re.compile(
    r"(audit|log|event|alert|incident|detection|activit|finding|threat|sign-?in|session|history)", re.I
)
_PAGE = {"page", "pagenumber", "page_number", "pageno", "pageindex"}
_OFFSET = {"offset", "skip", "start", "$skip", "startindex"}
_CURSOR = {"cursor", "after", "page_token", "pagetoken", "next_token", "nexttoken", "continuation",
           "continuationtoken", "next_cursor", "nextcursor", "starting_after", "marker"}
_SIZE = {"limit", "per_page", "perpage", "page_size", "pagesize", "size", "count", "$top", "top",
         "max_results", "maxresults", "first"}
_SINCE = {"since", "from", "start_time", "starttime", "start_date", "startdate", "from_date", "fromdate",
          "after_time", "created_after", "createdafter", "updated_since", "updatedsince", "begin",
          "start_at", "startat", "date_from", "datefrom", "timestamp_from", "occurred_after"}
_ID = ("id", "uuid", "uid", "guid", "event_id", "eventid", "_id", "log_id", "alert_id")
_TIME = ("timestamp", "time", "created_at", "createdat", "created", "date", "event_time", "eventtime",
         "occurred_at", "occurredat", "published", "created_time", "createdtime", "@timestamp",
         "createddatetime", "updated_at", "updatedat")
_NEXT_TOKEN = ("next_cursor", "nextcursor", "next_token", "nexttoken", "next_page_token",
               "nextpagetoken", "cursor", "continuationtoken", "after", "next")
_NEXT_URL = ("next", "next_url", "nexturl", "next_link", "nextlink", "@odata.nextlink")
_LISTS = ("items", "data", "results", "records", "events", "logs", "entries", "value", "alerts")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class OpenApiError(ValueError):
    """``code`` escolhe a mensagem traduzida na rota."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_document(text: str) -> Dict[str, Any]:
    raw = text.lstrip("\ufeff").strip()
    size = len(raw.encode("utf-8", "replace"))
    if size > MAX_BYTES:
        raise OpenApiError("too_large")
    try:
        if raw.startswith("{"):
            doc = json.loads(raw)
        elif size > MAX_YAML_BYTES:
            raise OpenApiError("yaml_too_large")
        else:
            doc = yaml.load(raw, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        if isinstance(exc, OpenApiError):
            raise
        raise OpenApiError("unreadable") from None
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("paths"), dict)
        or not (doc.get("openapi") or doc.get("swagger"))
    ):
        raise OpenApiError("not_openapi")
    return doc


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _deref(doc: Dict[str, Any], node: Any) -> Dict[str, Any]:
    """Segue ``$ref`` LOCAL. Referência externa ou circular vira vazio."""
    for _ in range(_MAX_REF_HOPS):
        if not isinstance(node, dict):
            return {}
        ref = node.get("$ref")
        if not isinstance(ref, str):
            return node
        if not ref.startswith("#/"):
            return {}
        node = doc
        for part in ref[2:].split("/"):
            node = _dict(node).get(part.replace("~1", "/").replace("~0", "~"))
    return {}


def _properties(doc: Dict[str, Any], schema: Any, depth: int = 0) -> Dict[str, Any]:
    schema = _deref(doc, schema)
    out = dict(_dict(schema.get("properties")))
    if depth < 4:
        for key in ("allOf", "oneOf", "anyOf"):
            for part in (schema.get(key) or [])[:10] if isinstance(schema.get(key), list) else []:
                for name, value in _properties(doc, part, depth + 1).items():
                    out.setdefault(name, value)
    return out


def _is_array(schema: Dict[str, Any]) -> bool:
    kind = schema.get("type")
    return kind == "array" or (isinstance(kind, list) and "array" in kind) or "items" in schema


def _quote(name: str) -> str:
    return name if _IDENT.match(name) else json.dumps(name)


def _pick(props: Dict[str, Any], names: Tuple[str, ...]) -> Optional[str]:
    lowered = {str(k).lower(): str(k) for k in props}
    return next((lowered[n] for n in names if n in lowered), None)


def _servers(doc: Dict[str, Any]) -> Tuple[str, str]:
    """``(origem, prefixo do caminho)``: a URL base da integração não leva caminho."""
    if doc.get("swagger"):
        host = str(doc.get("host") or "")
        base = str(doc.get("basePath") or "")
        return (f"https://{host}" if host else "", base.rstrip("/"))
    servers = doc.get("servers")
    first = _dict(servers[0]) if isinstance(servers, list) and servers else {}
    url = str(first.get("url") or "")
    for name, var in _dict(first.get("variables")).items():
        url = url.replace("{" + str(name) + "}", str(_dict(var).get("default") or ""))
    try:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}" if parts.netloc and parts.scheme else ""
    except ValueError:
        return "", ""
    return origin, parts.path.rstrip("/")


def _auth(doc: Dict[str, Any], origin: str) -> Tuple[AuthSpec, List[str]]:
    schemes = _dict(_dict(doc.get("components")).get("securitySchemes")) or _dict(
        doc.get("securityDefinitions")
    )
    wanted = [
        str(name)
        for item in (doc.get("security") if isinstance(doc.get("security"), list) else [])
        for name in _dict(item)
    ]
    ordered = [schemes[n] for n in wanted if n in schemes] or list(schemes.values())
    for raw in ordered:
        scheme = _deref(doc, raw)
        kind, where = str(scheme.get("type")), str(scheme.get("in"))
        http = str(scheme.get("scheme") or "").lower()
        name = str(scheme.get("name") or "")
        try:
            if kind == "basic" or (kind == "http" and http == "basic"):
                return AuthSpec(type="basic"), []
            if kind == "http" and http == "bearer":
                return AuthSpec(type="bearer"), []
            if kind == "apiKey" and where in ("header", "query"):
                # O documento não diz o prefixo ("Bearer ", "SSWS "): conferir.
                review = ["auth_prefix"] if name.lower() == "authorization" else []
                return AuthSpec(type=where, name=name), review  # type: ignore[arg-type]
            if kind == "oauth2":
                flow = _dict(_dict(scheme.get("flows")).get("clientCredentials"))
                if not flow and scheme.get("flow") == "application":
                    flow = scheme
                if not flow:
                    continue
                parts = urlsplit(str(flow.get("tokenUrl") or ""))
                separate = bool(parts.netloc) and f"{parts.scheme}://{parts.netloc}" != origin
                scope = " ".join(map(str, _dict(flow.get("scopes"))))[:500]
                return AuthSpec(
                    type="oauth2_client_credentials", token_path=parts.path or "/oauth/token",
                    scope=scope or None, separate_host=separate,
                ), ["auth_scope"]
        except ValueError:
            continue
    return AuthSpec(type="none"), ["auth"]


def _slug(value: str, fallback: str) -> str:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value).lower()
    value = re.sub(r"[^a-z0-9]+", "_", value).strip("_")
    value = re.sub(r"^[^a-z]+", "", value)[:40].strip("_")
    return value or fallback


def _response_schema(doc: Dict[str, Any], operation: Dict[str, Any]) -> Dict[str, Any]:
    responses = _dict(operation.get("responses"))
    response = _deref(doc, responses.get("200") or responses.get(200) or responses.get("default"))
    if "schema" in response:  # Swagger 2
        return _deref(doc, response["schema"])
    content = _dict(response.get("content"))
    media = next((v for k, v in content.items() if "json" in str(k).lower()), None)
    return _deref(doc, _dict(media).get("schema"))


def _param_names(doc: Dict[str, Any], item: Dict[str, Any], operation: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    found: Dict[str, Any] = {}
    required: List[str] = []
    for source in (item.get("parameters"), operation.get("parameters")):
        for raw in source if isinstance(source, list) else []:
            param = _deref(doc, raw)
            if param.get("in") == "query" and param.get("name"):
                found[str(param["name"])] = _deref(doc, param.get("schema")) or param
                if param.get("required"):
                    required.append(str(param["name"]))
    return found, required


def _stream(doc: Dict[str, Any], prefix: str, path: str, item: Dict[str, Any], operation: Dict[str, Any]) -> Tuple[StreamSpec, List[str], int]:
    params, required = _param_names(doc, item, operation)
    schema = _response_schema(doc, operation)
    review: List[str] = []

    records, record_schema = "@", schema
    root = _properties(doc, schema)
    if _is_array(schema):
        record_schema = _deref(doc, schema.get("items"))
    else:
        lists = {k: v for k, v in root.items() if _is_array(_deref(doc, v))}
        name = _pick(lists, _LISTS) or next(iter(lists), None)
        if name is not None:
            records, record_schema = _quote(str(name)), _deref(doc, _deref(doc, lists[name]).get("items"))
        else:
            review.append("records_path")
    props = _properties(doc, record_schema)

    id_name = _pick(props, _ID)
    if id_name is None:
        review.append("id_path")

    lowered = {p.lower(): p for p in params}
    size = next((lowered[p] for p in lowered if p in _SIZE), None)
    top = {}
    if size:
        maximum = _dict(params[size]).get("maximum")
        top = {"size_param": size,
               "page_size": min(1000, maximum) if isinstance(maximum, int) and maximum > 0 else 100}
    page = PaginationSpec()
    cursor_param = next((lowered[p] for p in lowered if p in _CURSOR), None)
    token = _pick(root, _NEXT_TOKEN)
    url = _pick(root, _NEXT_URL)
    if cursor_param and token:
        page = PaginationSpec(type="cursor", param=cursor_param, next_path=_quote(token), **top)
    elif any(p in _PAGE for p in lowered):
        page = PaginationSpec(type="page", param=next(lowered[p] for p in lowered if p in _PAGE), **top)
    elif any(p in _OFFSET for p in lowered):
        page = PaginationSpec(type="offset", param=next(lowered[p] for p in lowered if p in _OFFSET), **top)
    elif url:
        page = PaginationSpec(type="next_url", next_path=_quote(url), **top)
    elif top:
        page = PaginationSpec(**top)
    # A dedução é pelo nome; só a prévia confirma.
    review.append("pagination")

    cursor = None
    since = next((lowered[p] for p in lowered if p in _SINCE and lowered[p] != page.param), None)
    time_name = _pick(props, _TIME)
    if since and time_name:
        numeric = _dict(params[since]).get("type") in ("integer", "number")
        cursor = CursorSpec(param=since, field=_quote(time_name), format="epoch_s" if numeric else "iso")
    review.append("cursor")

    known = {page.param, page.size_param, cursor.param if cursor else None}
    query = {
        name: str(_dict(params[name]).get("default") or _dict(params[name]).get("example") or "")
        for name in required if name not in known
    }
    if any(not v for v in query.values()):
        review.append("query")

    name = _slug(str(operation.get("operationId") or ""), "") or _slug(path, "stream")
    spec = StreamSpec(
        name=name, description=str(operation.get("summary") or "")[:300], path=f"{prefix}{path}",
        query=query, records_path=records, id_path=_quote(id_name) if id_name else None,
        pagination=page, cursor=cursor,
    )
    text = f"{path} {operation.get('operationId') or ''} {operation.get('summary') or ''}"
    score = 4 * bool(_LOG_WORDS.search(text)) + 2 * bool(cursor) + bool(records != "@" or _is_array(schema)) + bool(id_name)
    return spec, review, score


def import_document(text: str) -> Dict[str, Any]:
    """Rascunho + candidatos a stream, do mais provável ao menos provável."""
    doc = parse_document(text)
    info = _dict(doc.get("info"))
    origin, prefix = _servers(doc)
    auth, auth_review = _auth(doc, origin)
    found: List[Tuple[int, Dict[str, Any]]] = []
    skipped = {"path_params": 0, "invalid": 0}
    names: Set[str] = set()
    seen = 0
    for path, raw in _dict(doc.get("paths")).items():
        item = _deref(doc, raw)
        operation = item.get("get")
        if not isinstance(operation, dict):
            continue
        if seen >= MAX_OPERATIONS:
            break
        seen += 1
        if "{" in str(path):
            # Precisa de um valor por chamada: não é uma lista que se coleta sozinha.
            skipped["path_params"] += 1
            continue
        try:
            stream, review, score = _stream(doc, prefix, str(path), item, operation)
        except (ValueError, TypeError):
            skipped["invalid"] += 1
            continue
        name, count = stream.name, 1
        while name in names:
            count += 1
            name = f"{stream.name[:36]}_{count}"
        names.add(name)
        stream = stream.model_copy(update={"name": name})
        found.append((score, {"stream": stream.model_dump(), "review": review, "suggested": score >= 5}))
    found.sort(key=lambda pair: -pair[0])
    title = str(info.get("title") or "API")[:120]
    return {
        "slug": _slug(title, "api"),
        "display_name": title,
        "description": str(info.get("description") or "")[:500],
        "base_url": origin,
        "auth": auth.model_dump(),
        "auth_review": auth_review,
        "candidates": [candidate for _, candidate in found],
        "skipped": skipped,
        "truncated": seen >= MAX_OPERATIONS,
    }

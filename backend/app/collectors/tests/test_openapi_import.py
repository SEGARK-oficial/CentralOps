"""Importador OpenAPI: o que deduz, o que manda conferir e o que recusa."""
from __future__ import annotations

import json

import pytest

from backend.app.collectors import openapi_import as oai
from backend.app.collectors.rest_spec import ConnectorSpec, check_spec

V3 = """
openapi: 3.0.3
info: {title: Acme Security API, description: Logs}
servers: [{url: "https://{region}.acme.example/api/v2/", variables: {region: {default: us}}}]
security: [{key: []}]
components:
  securitySchemes:
    key: {type: apiKey, in: header, name: Authorization}
  parameters:
    Limit: {name: limit, in: query, schema: {type: integer, maximum: 500}}
  schemas:
    Page:
      type: object
      properties:
        next_cursor: {type: string}
        events: {type: array, items: {$ref: "#/components/schemas/Event"}}
    Base: {type: object, properties: {id: {type: string}}}
    Event:
      allOf:
        - {$ref: "#/components/schemas/Base"}
        - {type: object, properties: {created_at: {type: string}, self: {$ref: "#/components/schemas/Event"}}}
paths:
  /users/{id}: {get: {responses: {"200": {description: ok}}}}
  /settings: {get: {operationId: getSettings, responses: {"200": {description: ok}}}}
  /audit-logs:
    get:
      operationId: listAuditLogs
      summary: Audit log events
      parameters:
        - {$ref: "#/components/parameters/Limit"}
        - {name: cursor, in: query, schema: {type: string}}
        - {name: since, in: query, schema: {type: string, format: date-time}}
        - {name: tenant, in: query, required: true, schema: {type: string}}
      responses:
        "200": {description: ok, content: {application/json: {schema: {$ref: "#/components/schemas/Page"}}}}
    post: {responses: {"200": {description: ok}}}
"""


def test_openapi3_draft_is_a_valid_connector():
    draft = oai.import_document(V3)
    assert draft["base_url"] == "https://us.acme.example"
    assert draft["slug"] == "acme_security_api"
    assert draft["auth"]["type"] == "header" and draft["auth_review"] == ["auth_prefix"]
    assert draft["skipped"]["path_params"] == 1

    best = draft["candidates"][0]
    stream = best["stream"]
    assert best["suggested"] and not draft["candidates"][1]["suggested"]
    assert (stream["name"], stream["path"]) == ("list_audit_logs", "/api/v2/audit-logs")
    assert (stream["records_path"], stream["id_path"]) == ("events", "id")  # id vem de allOf
    assert stream["pagination"] == {
        "type": "cursor", "param": "cursor", "size_param": "limit", "page_size": 500,
        "first_page": 1, "next_path": "next_cursor"}
    assert stream["cursor"]["param"] == "since" and stream["cursor"]["field"] == "created_at"
    # Parâmetro obrigatório sem valor: quem preenche é o operador.
    assert stream["query"] == {"tenant": ""} and "query" in best["review"]
    check_spec(ConnectorSpec.model_validate({"auth": draft["auth"], "streams": [stream]}))


def test_swagger2_with_oauth_on_another_host():
    doc = {
        "swagger": "2.0", "info": {"title": "Edge"}, "host": "api.acme.example", "basePath": "/v1",
        "securityDefinitions": {"o": {"type": "oauth2", "flow": "application",
                                      "tokenUrl": "https://login.acme.example/oauth/token", "scopes": {"read": ""}}},
        "paths": {"/alerts": {"get": {
            "parameters": [{"name": "page", "in": "query", "type": "integer"},
                           {"name": "start_time", "in": "query", "type": "integer"}],
            "responses": {"200": {"schema": {"type": "array", "items": {
                "properties": {"@timestamp": {}, "uuid": {}}}}}}}}},
    }
    draft = oai.import_document(json.dumps(doc))
    assert draft["auth"]["separate_host"] and draft["auth"]["token_path"] == "/oauth/token"
    stream = draft["candidates"][0]["stream"]
    assert stream["path"] == "/v1/alerts" and stream["records_path"] == "@"
    assert stream["cursor"]["field"] == '"@timestamp"' and stream["cursor"]["format"] == "epoch_s"
    check_spec(ConnectorSpec.model_validate({"auth": draft["auth"], "streams": [stream]}))


@pytest.mark.parametrize("text,code", [
    ("{", "unreadable"),
    ("a: [", "unreadable"),
    ("[1]", "not_openapi"),
    ('{"openapi": "3.0.0"}', "not_openapi"),
    ("!!python/object/apply:os.system ['true']", "unreadable"),
    ("x: " + "a" * (oai.MAX_YAML_BYTES + 1), "yaml_too_large"),
])
def test_refuses_what_is_not_openapi(text, code):
    with pytest.raises(oai.OpenApiError) as err:
        oai.import_document(text)
    assert err.value.code == code


def test_hostile_documents_do_not_hang_nor_crash():
    loop = {"openapi": "3.0.0", "paths": {
        "/a": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/x"}}}}}}},
        "/b": {"get": {"parameters": "nope", "responses": []}},
        "/c": {"$ref": "https://evil.example/spec.json#/paths/x"},
        "//evil.example/d": {"get": {}},
    }, "x": {"$ref": "#/x"}, "servers": [{"url": "http://[bad"}]}
    draft = oai.import_document(json.dumps(loop))
    assert {c["stream"]["path"] for c in draft["candidates"]} <= {"/a", "/b"}

    # "Billion laughs" em YAML: aliases aninhados.
    bomb = "openapi: 3.0.0\npaths: {}\na0: &a0 [x]\n" + "".join(
        f"a{i}: &a{i} [{', '.join([f'*a{i-1}'] * 9)}]\n" for i in range(1, 12))
    assert oai.import_document(bomb)["candidates"] == []


def test_stream_names_are_unique():
    doc = {"openapi": "3.0.0", "paths": {f"/{p}/logs": {"get": {"operationId": "list"}} for p in "abc"}}
    names = [c["stream"]["name"] for c in oai.import_document(json.dumps(doc))["candidates"]]
    assert len(set(names)) == 3


def test_stream_names_never_repeat():
    ops = {f"/v{i}/x": {"get": {"operationId": name, "responses": {"200": {"description": "ok"}}}}
           for i, name in enumerate(["logs", "logs_2", "logs", "logs"])}
    draft = oai.import_document(json.dumps(
        {"openapi": "3.0.0", "info": {"title": "A"}, "servers": [{"url": "https://a.example"}], "paths": ops}))
    names = [c["stream"]["name"] for c in draft["candidates"]]
    assert len(names) == 4 and len(set(names)) == 4

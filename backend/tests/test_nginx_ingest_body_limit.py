"""O teto de corpo na borda (nginx do frontend e Ingress do Helm) não pode ficar
abaixo do teto da aplicação: o 413 do proxy sai antes da API, e o Firehose o
trata como perda permanente.

São testes de árvore de fonte (leem ``frontend/`` e ``kubernetes/``).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict

import pytest

from backend.app.routers import agent_ingest
from backend.app.routers import ingest as ingest_router

pytestmark = pytest.mark.source_only

_REPO = Path(__file__).resolve().parents[2]
_CONFS = ("nginx.single.conf", "nginx.single.https.conf")


def _conf(name: str) -> str:
    path = _REPO / "frontend" / name
    if not path.is_file():
        pytest.skip(f"{path} não encontrado (rodando fora do repo)")
    return "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("#")
    )


def _locations(conf: str) -> Dict[str, str]:
    """``{seletor: corpo}`` — os location daqui não têm bloco aninhado."""
    return {
        m.group(1).strip(): m.group(2)
        for m in re.finditer(r"^    location (.+?) \{\n(.*?)^    \}", conf, re.M | re.S)
    }


def _bytes(size: str) -> int:
    m = re.fullmatch(r"(\d+)([kKmMgG]?)", size)
    assert m, size
    return int(m.group(1)) * 1024 ** " kmg".index(m.group(2).lower() or " ")


def _ingest_location(conf: str) -> tuple[str, str]:
    (found,) = [(s, b) for s, b in _locations(conf).items() if "/api/ingest/" in s]
    return found


@pytest.mark.parametrize("name", _CONFS)
def test_ingest_limit_covers_the_application_limit(name):
    _selector, body = _ingest_location(_conf(name))
    (size,) = re.findall(r"client_max_body_size\s+(\S+);", body)

    assert _bytes(size) >= ingest_router._MAX_BODY_BYTES


@pytest.mark.parametrize("name", _CONFS)
def test_only_the_ingest_location_raises_the_limit(name):
    assert len(re.findall(r"client_max_body_size", _conf(name))) == 1


@pytest.mark.parametrize("name", _CONFS)
def test_ingest_location_wins_for_data_routes_only(name):
    conf = _conf(name)
    selector, _body = _ingest_location(conf)
    assert selector.startswith("~ ")
    pattern = re.compile(selector[2:])
    # Entre location de regex o nginx usa o PRIMEIRO que casa.
    assert next(s for s in _locations(conf) if s.startswith("~")) == selector

    for route in [*ingest_router.router.routes, *agent_ingest.router.routes]:
        path = "/api" + re.sub(r"\{[^}]+\}", "x", route.path)
        is_data = not route.path.startswith("/ingest/integrations/")
        assert bool(pattern.search(path)) is is_data, route.path


@pytest.mark.parametrize("name", _CONFS)
def test_ingest_location_proxies_like_the_api_location(name):
    conf = _conf(name)

    def proxy(body: str) -> set[str]:
        return {ln.strip() for ln in body.splitlines() if ln.strip().startswith("proxy_")}

    api = proxy(_locations(conf)["/api/"])
    ingest = proxy(_ingest_location(conf)[1])

    assert api and ingest - api == {"proxy_request_buffering on;"}
    assert api <= ingest


def test_helm_ingress_annotation_covers_the_application_limit():
    yaml = pytest.importorskip("yaml")
    path = _REPO / "kubernetes" / "helm" / "centralops" / "values.yaml"
    if not path.is_file():
        pytest.skip(f"{path} não encontrado (rodando fora do repo)")
    values = yaml.safe_load(path.read_text(encoding="utf-8"))

    size = values["ingress"]["annotations"]["nginx.ingress.kubernetes.io/proxy-body-size"]

    assert _bytes(size) >= ingest_router._MAX_BODY_BYTES

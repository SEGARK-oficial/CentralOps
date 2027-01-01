"""Erros do enriquecimento: a causa, de cardinalidade fechada, e o texto para a tela."""

from __future__ import annotations

import re

import aiohttp

from ...core.logging_config import scrub_sensitive_text


class TableError(RuntimeError):
    """A tabela não está disponível. ``reason`` é de vocabulário fechado."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def error_reason(exc: BaseException) -> str:
    """Classifica a exceção numa causa de cardinalidade FECHADA.

    String livre virando label de métrica é explosão de cardinalidade no OTLP, que
    não tem TTL — o mesmo raciocínio de ``SAVING_REASONS``.
    """
    if isinstance(exc, TableError):
        return exc.reason
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "timeout"
    if isinstance(exc, PermissionError) or "auth" in name or "forbidden" in name:
        return "auth"
    if "ratelimit" in name or "toomany" in name or "quota" in name:
        return "rate_limit"
    # Tipo EXATO: ``KeyError``/``IndexError`` também são ``LookupError``, e ali o
    # problema é a resposta, não o cadastro.
    if type(exc) in (LookupError, FileNotFoundError):
        return "config"
    if any(t in name for t in ("json", "decode", "parse", "value", "database")):
        return "parse"
    if isinstance(exc, (aiohttp.ClientError, OSError)) or any(
        t in name for t in ("http", "connect", "network")
    ):
        return "http"
    return "unknown"


#: Query string e fragmento: cursor, chave de API e token costumam viajar ali.
_URL_TAIL_RE = re.compile(r"(\bhttps?://[^\s'\"<>?#]*)[?#][^\s'\"<>)]*", re.IGNORECASE)
#: Texto cifrado do cofre (Fernet, envelope de KMS, Vault Transit).
_CIPHERTEXT_RE = re.compile(r"\b(?:kmsenc::|enc::|vault:v\d+:)\S+|\bgAAAA[\w=-]{20,}")
#: O SQLAlchemy anexa o comando e os VALORES ao texto do erro.
_SQL_TAIL_RE = re.compile(r"\s*\[(?:SQL|parameters):.*", re.DOTALL)
_MAX_ERROR_CHARS = 500


def error_text(exc: BaseException) -> str:
    """Texto do erro para a tela e o log: diz o que houve, sem levar segredo junto.

    Um ponto só para todo erro de enricher, porque o texto vem de biblioteca e de
    servidor de terceiro, que não prometem nada sobre o que escrevem nele."""
    text = _SQL_TAIL_RE.sub("", str(exc))
    text = _URL_TAIL_RE.sub(r"\1", scrub_sensitive_text(text))
    text = _CIPHERTEXT_RE.sub("[REDACTED]", text)
    if len(text) > _MAX_ERROR_CHARS:
        text = text[:_MAX_ERROR_CHARS] + "…"
    name = type(exc).__name__
    return f"{name}: {text}" if text else name

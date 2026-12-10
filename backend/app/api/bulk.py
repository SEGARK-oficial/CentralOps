"""Contrato comum das ações em lote.

Modelo herdado da Quarentena (``routers/quarantine.py`` — ``/bulk/discard``):

- **teto por pedido** (:data:`BULK_MAX_IDS`): acima dele o corpo é recusado com
  422 pela validação, antes de qualquer escrita;
- ids **deduplicados** preservando a ordem do pedido;
- **resultado por item**: o que não pôde ser aplicado volta em ``errors`` com
  ``{id, code, message}`` — ``code`` estável para a UI decidir (manter
  selecionado, oferecer "tentar de novo"), ``message`` já localizada;
- id de **outro tenant** é indistinguível de id inexistente: ``not_found``;
- **uma transação**: as escritas válidas são gravadas num único commit.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Mapping, TypeVar

from pydantic import BaseModel

from ..core.errors import ApiError

#: Teto operacional de ids por pedido — o mesmo da Quarentena.
BULK_MAX_IDS = 500

T = TypeVar("T")


class BulkItemError(BaseModel):
    """Um item do lote que NÃO foi aplicado."""

    id: int
    #: Código estável (``not_found``, ``linked_to_schedule``, ``not_collectable`` …).
    code: str
    #: Mensagem no idioma do pedido (``Accept-Language``/``locale``).
    message: str


def dedupe(ids: Iterable[T]) -> List[T]:
    """Remove repetidos preservando a ordem do pedido."""
    return list(dict.fromkeys(ids))


def item_error(
    item_id: int,
    code: str,
    messages: Mapping[str, str],
    params: Mapping[str, Any] | None = None,
) -> BulkItemError:
    """Monta um erro de item com a mensagem renderizada no idioma do pedido.

    Reaproveita a renderização do :class:`ApiError` — mesmas regras de idioma e
    de interpolação ``{param}`` dos erros de rota."""
    text = ApiError(code, messages=messages, params=params).render()
    return BulkItemError(id=item_id, code=code, message=text)


#: Mensagem de ``not_found`` genérica (o recurso não existe OU é de outro tenant).
NOT_FOUND_MESSAGES: Mapping[str, str] = {
    "pt": "Item não encontrado.",
    "en": "Item not found.",
    "es": "Elemento no encontrado.",
}

"""Auto-cura de cursor opaco rejeitado pelo vendor.

**O modo de falha.** Vários coletores persistem no cursor um token opaco que o
próprio vendor emitiu para continuar a paginação — ``pageFromKey`` (Sophos
alerts), ``page_cursor`` (Sophos SIEM v1), ``run_id`` (Sophos XDR detections),
``after`` (CrowdStrike), ``@odata.nextLink`` (Entra), ``next_url`` (Okta). Esses
tokens **expiram ou são invalidados** do lado do vendor, e quando isso acontece a
resposta é um 4xx.

Sozinho, um 4xx transitório não seria problema. O que o torna permanente é o
caminho de erro do pipeline: quando o coletor levanta, ``run_collection_once``
regrava ``cursor_before`` — o cursor lido no INÍCIO do ciclo — byte a byte. O
token morto volta ao banco, o ciclo seguinte o reenvia, toma 4xx de novo, e o
feed fica travado **até alguém zerar o coletor à mão**. Foi exatamente esse o
sintoma observado em produção: "funciona e depois de um tempo só volta com
reset".

**A cura.** Em 4xx, não levantar: descartar o token e encerrar o ciclo por um
caminho NORMAL, para que a escrita final do coletor persista o cursor já saneado
(token nulo, janela temporal preservada). O próximo ciclo recomeça pela janela —
custa reler o que já foi lido, e o dedupe do pipeline absorve a duplicata.

Trocar dado repetido por feed travado é sempre o negócio certo aqui: a
re-leitura é barata e idempotente, a parada é silenciosa e indefinida.

**O que NÃO é coberto.** 401 fica de fora de propósito: é recuperação de token
de autenticação, tratada pelo pipeline (que renova a credencial e repete). 5xx
também fica fora — erro do servidor merece retry com o cursor intacto, porque o
token provavelmente continua válido. E três 4xx que NÃO dizem nada sobre o token
(dez/2026): 408 e 429 são "tente de novo mais tarde" — reler a janela inteira por
causa deles só gasta cota; 413 é "a resposta é grande demais", que se repete
igual em toda releitura. Tratá-los como token morto deixava o stream relendo a mesma janela
por semanas.

**A cura tem memória.** Toda cura passa por ``log_stale_cursor``, que a anota no
ciclo (``collectors/progress.py``). Cura repetida no mesmo ponto vira ERRO no
pipeline — com o cursor curado gravado, mas ``last_error`` e
``consecutive_failures`` contando. Sem isso, um 4xx determinístico é um loop
silencioso: o ciclo "dá certo" a cada 5 minutos e nunca sai do lugar. Por isso
toda auto-cura TEM de chamar ``log_stale_cursor`` (o teste de cobertura trava).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from ..progress import record_cursor_heal

logger = logging.getLogger(__name__)

#: 4xx que não são sobre o token: o mesmo pedido, relido, toma o mesmo status.
#: 408/429 pedem espera; 413 pede página menor.
_NOT_A_TOKEN_PROBLEM = frozenset({401, 408, 413, 429})


def is_stale_cursor_response(status: int, *, has_opaque_token: bool) -> bool:
    """``True`` se este 4xx deve ser lido como "o token de paginação morreu".

    Só vale quando havia um token opaco em jogo: um 4xx no PRIMEIRO request de um
    ciclo (sem token) é um erro real — parâmetro inválido, permissão, tenant
    errado — e precisa continuar subindo, senão o coletor engole uma falha de
    configuração e reporta sucesso sem coletar nada.

    401, 408, 413, 429 e 5xx ficam fora (ver o docstring do módulo): para eles o
    coletor deve esperar, diminuir a página ou levantar — nunca reler a janela.
    """
    if not has_opaque_token:
        return False
    return 400 <= status < 500 and status not in _NOT_A_TOKEN_PROBLEM


def log_stale_cursor(
    vendor_stream: str,
    *,
    status: int,
    integration_id: Optional[int],
    token_field: str,
    resume_from: Any,
    body_preview: str = "",
) -> None:
    """Registra o descarte de forma diagnosticável.

    Precisa dizer o que foi jogado fora e de onde o próximo ciclo vai retomar —
    sem isso, o operador vê "coletou zero" e não tem como distinguir de um tenant
    sem eventos.

    Também anota a cura no ciclo: é o que deixa o pipeline perceber a cura que se
    repete (ver ``collectors/progress.py``).
    """
    record_cursor_heal(status=status, token_field=token_field, resume_from=resume_from)
    logger.warning(
        "%s: HTTP %s com %s — token de paginação descartado, próximo ciclo "
        "retoma de %r (integration=%s)%s",
        vendor_stream,
        status,
        token_field,
        resume_from,
        integration_id,
        f" body={body_preview}" if body_preview else "",
    )

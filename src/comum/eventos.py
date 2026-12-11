"""Envelope padrão de eventos (contrato v1).

Todo evento carrega: id único (base da idempotência), tipo, versão do
contrato, instante em que ocorreu, correlation-id do fluxo e os dados
de negócio. Dinheiro sempre em centavos inteiros.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from . import correlacao

VERSAO_ATUAL = 1


def novo_evento(tipo: str, dados: dict) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "tipo": tipo,
        "versao": VERSAO_ATUAL,
        "ocorrido_em": datetime.now(timezone.utc).isoformat(),
        "correlation_id": correlacao.atual(),
        "dados": dados,
    }

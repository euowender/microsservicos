"""Correlation-id: um identificador por requisição/fluxo, propagado entre
serviços pelo header HTTP e carregado dentro dos eventos.

Permite reconstruir a história completa de um pedido nos logs de todos
os serviços filtrando por um único id.
"""

from __future__ import annotations

import contextvars
import uuid

HEADER = "X-Correlation-Id"

_atual: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default="-"
)


def novo_id() -> str:
    return uuid.uuid4().hex[:16]


def definir(valor: str | None) -> str:
    """Define o correlation-id do contexto atual; gera um se ausente."""
    cid = valor or novo_id()
    _atual.set(cid)
    return cid


def atual() -> str:
    return _atual.get()


def extrair(headers) -> str:
    """Lê o header de um objeto de headers HTTP (case-insensitive)."""
    try:
        valor = headers.get(HEADER)
    except AttributeError:
        valor = None
    return definir(valor)

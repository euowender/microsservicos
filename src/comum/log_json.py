"""Logs estruturados em JSON (uma linha por evento de log).

Formato estável para ser coletado por qualquer agregador (Loki, ELK,
CloudWatch). Sempre inclui serviço, nível, mensagem, correlation-id e
timestamp ISO-8601 em UTC.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from . import correlacao


class LogJson:
    def __init__(self, servico: str, saida=None):
        self.servico = servico
        self.saida = saida if saida is not None else sys.stdout

    def _emitir(self, nivel: str, mensagem: str, **campos) -> None:
        registro = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "nivel": nivel,
            "servico": self.servico,
            "msg": mensagem,
            "correlation_id": correlacao.atual(),
        }
        registro.update(campos)
        self.saida.write(json.dumps(registro, ensure_ascii=False) + "\n")
        self.saida.flush()

    def info(self, mensagem: str, **campos) -> None:
        self._emitir("INFO", mensagem, **campos)

    def aviso(self, mensagem: str, **campos) -> None:
        self._emitir("AVISO", mensagem, **campos)

    def erro(self, mensagem: str, **campos) -> None:
        self._emitir("ERRO", mensagem, **campos)

"""Métricas simples em memória, expostas em GET /metrics como JSON.

Contadores monotônicos por nome; thread-safe. Em produção isto seria
exportado em formato Prometheus, mas o contrato (nomes estáveis) é o
mesmo.
"""

from __future__ import annotations

import threading


class Metricas:
    def __init__(self, servico: str):
        self.servico = servico
        self._lock = threading.Lock()
        self._contadores: dict[str, int] = {}

    def incrementar(self, nome: str, valor: int = 1) -> None:
        with self._lock:
            self._contadores[nome] = self._contadores.get(nome, 0) + valor

    def definir(self, nome: str, valor: int) -> None:
        with self._lock:
            self._contadores[nome] = valor

    def obter(self, nome: str) -> int:
        with self._lock:
            return self._contadores.get(nome, 0)

    def retrato(self) -> dict:
        with self._lock:
            return {"servico": self.servico, "contadores": dict(self._contadores)}

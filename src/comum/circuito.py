"""Circuit breaker (disjuntor) com três estados.

- FECHADO: chamadas passam; falhas consecutivas são contadas.
- ABERTO: após `limiar_falhas` falhas seguidas, chamadas são recusadas
  imediatamente (fail-fast) por `tempo_recuperacao_s` segundos — o
  serviço dependente ganha fôlego e o chamador não fica pendurado.
- MEIO_ABERTO: passado o tempo de recuperação, uma chamada de prova é
  liberada. Se ela funciona, o circuito fecha; se falha, abre de novo.

O relógio é injetável para os testes provarem as transições sem
esperar tempo real.
"""

from __future__ import annotations

import threading
import time
from enum import Enum


class EstadoCircuito(Enum):
    FECHADO = "fechado"
    ABERTO = "aberto"
    MEIO_ABERTO = "meio_aberto"


class CircuitoAberto(Exception):
    """Levantada quando a chamada é recusada sem nem tentar."""


class CircuitBreaker:
    def __init__(
        self,
        nome: str,
        limiar_falhas: int = 3,
        tempo_recuperacao_s: float = 5.0,
        relogio=time.monotonic,
    ):
        self.nome = nome
        self.limiar_falhas = limiar_falhas
        self.tempo_recuperacao_s = tempo_recuperacao_s
        self._relogio = relogio
        self._lock = threading.Lock()
        self._estado = EstadoCircuito.FECHADO
        self._falhas_seguidas = 0
        self._aberto_em: float | None = None
        self._prova_em_andamento = False

    @property
    def estado(self) -> EstadoCircuito:
        with self._lock:
            self._talvez_meio_abrir()
            return self._estado

    def _talvez_meio_abrir(self) -> None:
        if (
            self._estado is EstadoCircuito.ABERTO
            and self._aberto_em is not None
            and self._relogio() - self._aberto_em >= self.tempo_recuperacao_s
        ):
            self._estado = EstadoCircuito.MEIO_ABERTO
            self._prova_em_andamento = False

    def executar(self, operacao):
        """Executa `operacao()` respeitando o estado do circuito."""
        with self._lock:
            self._talvez_meio_abrir()
            if self._estado is EstadoCircuito.ABERTO:
                raise CircuitoAberto(
                    f"circuito '{self.nome}' aberto: chamada recusada"
                )
            if self._estado is EstadoCircuito.MEIO_ABERTO:
                if self._prova_em_andamento:
                    raise CircuitoAberto(
                        f"circuito '{self.nome}' meio-aberto: prova em andamento"
                    )
                self._prova_em_andamento = True
        try:
            resultado = operacao()
        except Exception:
            self._registrar_falha()
            raise
        self._registrar_sucesso()
        return resultado

    def _registrar_sucesso(self) -> None:
        with self._lock:
            self._falhas_seguidas = 0
            self._prova_em_andamento = False
            self._estado = EstadoCircuito.FECHADO
            self._aberto_em = None

    def _registrar_falha(self) -> None:
        with self._lock:
            self._prova_em_andamento = False
            self._falhas_seguidas += 1
            if (
                self._estado is EstadoCircuito.MEIO_ABERTO
                or self._falhas_seguidas >= self.limiar_falhas
            ):
                self._estado = EstadoCircuito.ABERTO
                self._aberto_em = self._relogio()

    def retrato(self) -> dict:
        return {
            "nome": self.nome,
            "estado": self.estado.value,
            "falhas_seguidas": self._falhas_seguidas,
        }

"""Circuit breaker: os três estados e as transições, com relógio falso."""

import unittest

from apoio import *  # noqa: F401,F403  (ajusta sys.path)
from comum.circuito import CircuitBreaker, CircuitoAberto, EstadoCircuito


class RelogioFalso:
    def __init__(self):
        self.agora = 0.0

    def __call__(self):
        return self.agora

    def avancar(self, segundos):
        self.agora += segundos


def falhar():
    raise RuntimeError("dependência fora do ar")


class TestCircuitBreaker(unittest.TestCase):
    def setUp(self):
        self.relogio = RelogioFalso()
        self.cb = CircuitBreaker("teste", limiar_falhas=3, tempo_recuperacao_s=5.0, relogio=self.relogio)

    def test_comeca_fechado_e_deixa_passar(self):
        self.assertIs(self.cb.estado, EstadoCircuito.FECHADO)
        self.assertEqual(self.cb.executar(lambda: "ok"), "ok")

    def test_abre_apos_limiar_de_falhas_seguidas(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.assertIs(self.cb.estado, EstadoCircuito.ABERTO)

    def test_sucesso_zera_contagem_de_falhas(self):
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.cb.executar(lambda: "ok")
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.assertIs(self.cb.estado, EstadoCircuito.FECHADO)

    def test_aberto_recusa_sem_executar_a_operacao(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        chamadas = []
        with self.assertRaises(CircuitoAberto):
            self.cb.executar(lambda: chamadas.append(1))
        self.assertEqual(chamadas, [], "fail-fast: a operação nem deve ser tentada")

    def test_meio_aberto_apos_tempo_de_recuperacao(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.relogio.avancar(4.9)
        self.assertIs(self.cb.estado, EstadoCircuito.ABERTO)
        self.relogio.avancar(0.2)
        self.assertIs(self.cb.estado, EstadoCircuito.MEIO_ABERTO)

    def test_prova_com_sucesso_fecha_o_circuito(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.relogio.avancar(5.0)
        self.assertEqual(self.cb.executar(lambda: "recuperou"), "recuperou")
        self.assertIs(self.cb.estado, EstadoCircuito.FECHADO)

    def test_prova_com_falha_reabre_o_circuito(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.cb.executar(falhar)
        self.relogio.avancar(5.0)
        with self.assertRaises(RuntimeError):
            self.cb.executar(falhar)
        self.assertIs(self.cb.estado, EstadoCircuito.ABERTO)
        # E o novo período de recuperação recomeça do zero.
        self.relogio.avancar(4.0)
        self.assertIs(self.cb.estado, EstadoCircuito.ABERTO)


if __name__ == "__main__":
    unittest.main()

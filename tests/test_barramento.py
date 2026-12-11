"""Barramento: idempotência, retries com backoff, DLQ e isolamento
entre consumidores."""

import tempfile
import time
import unittest
from pathlib import Path

from apoio import *  # noqa: F401,F403
from comum import eventos
from comum.barramento import BarramentoEventos


class TestBarramento(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.barramento = BarramentoEventos(
            str(Path(self._tmp.name) / "bus.db"), max_tentativas=3, backoff_base_s=0.01
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _evento(self):
        return eventos.novo_evento(
            "ESTOQUE_RESERVADO", {"pedido_id": "ped-1", "reserva_id": "res-1"}
        )

    def test_entrega_para_consumidor_interessado(self):
        recebidos = []
        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], recebidos.append)
        self.assertEqual(self.barramento.publicar(self._evento()), 1)
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(resumo["entregues"], 1)
        self.assertEqual(len(recebidos), 1)

    def test_consumidor_sem_interesse_nao_recebe(self):
        recebidos = []
        self.barramento.assinar("consumidor-a", ["PEDIDO_CRIADO"], recebidos.append)
        self.assertEqual(self.barramento.publicar(self._evento()), 0)
        self.barramento.processar_disponiveis()
        self.assertEqual(recebidos, [])

    def test_idempotencia_reentrega_nao_duplica_efeito(self):
        """Broker at-least-once reentrega; o efeito acontece uma vez só."""
        efeitos = []
        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], efeitos.append)
        evento = self._evento()
        self.barramento.publicar(evento)
        self.barramento.processar_disponiveis()
        self.assertEqual(len(efeitos), 1)
        # Simula a duplicidade típica: a mesma entrega volta para a fila.
        self.barramento.reenfileirar(evento["id"], "consumidor-a")
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(len(efeitos), 1, "o tratador não pode rodar de novo")
        self.assertEqual(resumo["duplicados_ignorados"], 1)

    def test_publicacao_duplicada_do_mesmo_evento_gera_uma_entrega(self):
        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], lambda e: None)
        evento = self._evento()
        self.assertEqual(self.barramento.publicar(evento), 1)
        self.assertEqual(self.barramento.publicar(evento), 0)

    def test_retry_com_backoff_ate_sucesso(self):
        tentativas = {"n": 0}

        def instavel(evento):
            tentativas["n"] += 1
            if tentativas["n"] < 3:
                raise RuntimeError("falha transitória")

        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], instavel)
        self.barramento.publicar(self._evento())
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(resumo["retentativas"], 1)
        time.sleep(0.03)
        self.barramento.processar_disponiveis()
        time.sleep(0.05)
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(resumo["entregues"], 1)
        self.assertEqual(tentativas["n"], 3)
        self.assertEqual(self.barramento.listar_dlq(), [])

    def test_backoff_adia_a_proxima_tentativa(self):
        self.barramento.assinar(
            "consumidor-a", ["ESTOQUE_RESERVADO"], lambda e: (_ for _ in ()).throw(RuntimeError("x"))
        )
        self.barramento.publicar(self._evento())
        self.barramento.processar_disponiveis()
        # Imediatamente depois, a entrega está aguardando o backoff.
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(resumo["entregues"] + resumo["retentativas"] + resumo["dlq"], 0)
        self.assertEqual(self.barramento.pendentes(), 1)

    def test_evento_venenoso_vai_para_dlq_com_motivo(self):
        def sempre_falha(evento):
            raise ValueError("payload impossível de processar")

        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], sempre_falha)
        evento = self._evento()
        self.barramento.publicar(evento)
        for _ in range(3):
            self.barramento.processar_disponiveis()
            time.sleep(0.03)
        dlq = self.barramento.listar_dlq()
        self.assertEqual(len(dlq), 1)
        self.assertEqual(dlq[0]["evento_id"], evento["id"])
        self.assertEqual(dlq[0]["tentativas"], 3)
        self.assertIn("ValueError", dlq[0]["motivo"])
        self.assertIn("payload impossível", dlq[0]["motivo"])
        self.assertEqual(self.barramento.pendentes(), 0)

    def test_evento_venenoso_nao_trava_os_seguintes(self):
        recebidos = []

        def seletivo(evento):
            if evento["dados"]["pedido_id"] == "ped-veneno":
                raise RuntimeError("veneno")
            recebidos.append(evento["dados"]["pedido_id"])

        self.barramento.assinar("consumidor-a", ["ESTOQUE_RESERVADO"], seletivo)
        self.barramento.publicar(
            eventos.novo_evento("ESTOQUE_RESERVADO", {"pedido_id": "ped-veneno", "reserva_id": "r0"})
        )
        self.barramento.publicar(
            eventos.novo_evento("ESTOQUE_RESERVADO", {"pedido_id": "ped-bom", "reserva_id": "r1"})
        )
        self.barramento.processar_disponiveis()
        self.assertEqual(recebidos, ["ped-bom"])

    def test_falha_de_um_consumidor_nao_afeta_o_outro(self):
        recebidos_b = []
        self.barramento.assinar(
            "consumidor-a", ["ESTOQUE_RESERVADO"], lambda e: (_ for _ in ()).throw(RuntimeError("a caiu"))
        )
        self.barramento.assinar("consumidor-b", ["ESTOQUE_RESERVADO"], recebidos_b.append)
        self.barramento.publicar(self._evento())
        resumo = self.barramento.processar_disponiveis()
        self.assertEqual(len(recebidos_b), 1)
        self.assertEqual(resumo["entregues"], 1)
        self.assertEqual(resumo["retentativas"], 1)


if __name__ == "__main__":
    unittest.main()

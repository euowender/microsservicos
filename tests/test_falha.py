"""Testes de falha: o coração da proposta.

1. Estoque fora do ar (HTTP): o gateway degrada com elegância —
   responde parcial, marcando o que falta, em vez de quebrar inteiro.
2. Notificações fora do ar (consumidor): pedidos, pagamentos e
   estoque seguem e confirmam o pedido; as notificações atrasam na
   fila durável e são entregues quando o serviço volta.
3. Circuit breaker no gateway abre após falhas repetidas e passa a
   recusar rápido (fail-fast), visível em /metrics.
"""

import time
import unittest

from apoio import Sistema


class TestFalhaEstoqueHttp(unittest.TestCase):
    def setUp(self):
        self.s = Sistema()

    def tearDown(self):
        self.s.fechar()

    def test_gateway_responde_parcial_quando_estoque_cai(self):
        _, pedido, _ = self.s.criar_pedido_http()
        self.s.bombear()
        self.assertEqual(
            self.s.pedidos.obter_pedido(pedido["pedido_id"])["status"], "CONFIRMADO"
        )
        self.s.derrubar("estoque")

        status, agregado, _ = self.s.http(
            "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
        )
        self.assertEqual(status, 200, "degradação graciosa: não é erro total")
        self.assertTrue(agregado["parcial"])
        self.assertEqual(agregado["indisponiveis"], ["estoque"])
        self.assertEqual(agregado["pedido"]["status"], "CONFIRMADO")
        self.assertEqual(agregado["pagamento"]["status"], "APROVADO")
        self.assertNotIn("estoque", agregado)

    def test_health_do_gateway_marca_degradado(self):
        self.s.derrubar("pagamentos")
        status, saude, _ = self.s.http("GET", self.s.urls["gateway"] + "/health")
        self.assertEqual(status, 200)
        self.assertEqual(saude["status"], "degradado")
        self.assertEqual(saude["detalhes"]["pagamentos"], "indisponivel")
        self.assertEqual(saude["detalhes"]["pedidos"], "ok")

    def test_circuit_breaker_abre_apos_falhas_repetidas(self):
        _, pedido, _ = self.s.criar_pedido_http()
        self.s.bombear()
        self.s.derrubar("estoque")
        for _ in range(3):
            self.s.http(
                "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
            )
        _, metricas, _ = self.s.http("GET", self.s.urls["gateway"] + "/metrics")
        self.assertEqual(metricas["circuitos"]["estoque"]["estado"], "aberto")
        # Com o circuito aberto, a resposta parcial continua vindo (fail-fast).
        status, agregado, _ = self.s.http(
            "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
        )
        self.assertEqual(status, 200)
        self.assertTrue(agregado["parcial"])


class TestFalhaNotificacoes(unittest.TestCase):
    def test_pedido_confirma_mesmo_com_notificacoes_fora(self):
        s = Sistema(max_tentativas=10)
        try:
            # "Derruba" o consumidor de notificações: toda entrega falha.
            def fora_do_ar(evento):
                raise RuntimeError("serviço de notificações fora do ar (simulado)")

            s.barramento.assinar(
                "notificacoes",
                ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "PAGAMENTO_RECUSADO", "ESTOQUE_RESERVADO", "ESTOQUE_INSUFICIENTE"],
                fora_do_ar,
            )
            _, pedido, _ = s.criar_pedido_http()
            # Alguns ciclos bastam para o fluxo principal andar.
            for _ in range(4):
                s.worker.ciclo()
                time.sleep(0.02)

            # O núcleo do negócio não foi afetado:
            self.assertEqual(
                s.pedidos.obter_pedido(pedido["pedido_id"])["status"], "CONFIRMADO"
            )
            self.assertEqual(s.pagamentos.contar_pagamentos(), 1)
            self.assertEqual(s.notificacoes.listar_por_pedido(pedido["pedido_id"]), [])
            self.assertGreater(s.barramento.pendentes(), 0, "eventos aguardam na fila durável")

            # O serviço volta: as notificações atrasadas são entregues.
            s.barramento.assinar(
                "notificacoes",
                ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "PAGAMENTO_RECUSADO", "ESTOQUE_RESERVADO", "ESTOQUE_INSUFICIENTE"],
                s.notificacoes._ao_evento,
            )
            time.sleep(0.3)  # passa o backoff acumulado
            s.bombear()
            tipos = [
                n["tipo_evento"]
                for n in s.notificacoes.listar_por_pedido(pedido["pedido_id"])
            ]
            self.assertEqual(
                tipos, ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "ESTOQUE_RESERVADO"]
            )
            self.assertEqual(s.barramento.listar_dlq(), [])
        finally:
            s.fechar()


class TestFalhaPedidos(unittest.TestCase):
    def test_criar_pedido_com_pedidos_fora_retorna_503_claro(self):
        s = Sistema()
        try:
            s.derrubar("pedidos")
            status, corpo, _ = s.criar_pedido_http()
            self.assertEqual(status, 503)
            self.assertEqual(corpo["codigo"], "indisponivel")
            # Os outros serviços continuam de pé e saudáveis.
            for nome in ["pagamentos", "estoque", "notificacoes"]:
                status, saude, _ = s.http("GET", s.urls[nome] + "/health")
                self.assertEqual((status, saude["status"]), (200, "ok"), nome)
        finally:
            s.fechar()


if __name__ == "__main__":
    unittest.main()

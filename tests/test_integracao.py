"""Integração ponta a ponta via HTTP real através do gateway."""

import json
import unittest

from apoio import Sistema


class TestIntegracao(unittest.TestCase):
    def setUp(self):
        self.s = Sistema()

    def tearDown(self):
        self.s.fechar()

    def test_fluxo_completo_pedido_pagamento_estoque_notificacao(self):
        status, pedido, _ = self.s.criar_pedido_http()
        self.assertEqual(status, 201)
        self.s.bombear()

        status, agregado, _ = self.s.http(
            "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
        )
        self.assertEqual(status, 200)
        self.assertFalse(agregado["parcial"])
        self.assertEqual(agregado["pedido"]["status"], "CONFIRMADO")
        self.assertEqual(agregado["pagamento"]["status"], "APROVADO")
        self.assertIn("reserva_id", agregado["estoque"])

        status, notifs, _ = self.s.http(
            "GET", self.s.urls["gateway"] + f"/api/notificacoes/pedido/{pedido['pedido_id']}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [n["tipo_evento"] for n in notifs["notificacoes"]],
            ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "ESTOQUE_RESERVADO"],
        )

    def test_correlation_id_atravessa_todos_os_servicos(self):
        cid = "cid-integracao-42"
        status, pedido, headers = self.s.criar_pedido_http(
            headers_extra={"X-Correlation-Id": cid}
        )
        self.assertEqual(headers.get("X-Correlation-Id"), cid)
        self.s.bombear()
        notifs = self.s.notificacoes.listar_por_pedido(pedido["pedido_id"])
        self.assertTrue(notifs)
        self.assertTrue(all(n["correlation_id"] == cid for n in notifs))
        # E aparece nos logs estruturados de mais de um serviço.
        linhas = [json.loads(l) for l in self.s.log_saida.getvalue().splitlines() if l.strip()]
        servicos_com_cid = {l["servico"] for l in linhas if l["correlation_id"] == cid}
        self.assertTrue(
            {"pedidos", "pagamentos", "estoque", "notificacoes"} <= servicos_com_cid,
            servicos_com_cid,
        )

    def test_logs_sao_json_estruturado(self):
        self.s.criar_pedido_http()
        self.s.bombear()
        linhas = self.s.log_saida.getvalue().splitlines()
        self.assertTrue(linhas)
        for linha in linhas:
            registro = json.loads(linha)
            for campo in ["ts", "nivel", "servico", "msg", "correlation_id"]:
                self.assertIn(campo, registro)

    def test_health_e_metrics_de_todos_os_servicos(self):
        self.s.criar_pedido_http()
        self.s.bombear()
        for nome in ["pedidos", "pagamentos", "estoque", "notificacoes", "gateway"]:
            status, saude, _ = self.s.http("GET", self.s.urls[nome] + "/health")
            self.assertEqual((status, saude["status"]), (200, "ok"), nome)
            status, metricas, _ = self.s.http("GET", self.s.urls[nome] + "/metrics")
            self.assertEqual(status, 200, nome)
            self.assertIn("contadores", metricas)
        _, metricas_pedidos, _ = self.s.http("GET", self.s.urls["pedidos"] + "/metrics")
        self.assertEqual(metricas_pedidos["contadores"]["pedidos_confirmados_total"], 1)

    def test_erro_de_validacao_atravessa_o_gateway_com_422(self):
        status, corpo, _ = self.s.http(
            "POST", self.s.urls["gateway"] + "/api/pedidos", {"cliente_id": "c1", "itens": []}
        )
        self.assertEqual(status, 422)
        self.assertEqual(corpo["codigo"], "validacao")

    def test_pedido_inexistente_retorna_404_no_gateway(self):
        status, _, _ = self.s.http(
            "GET", self.s.urls["gateway"] + "/api/pedidos/ped-nao-existe/status"
        )
        self.assertEqual(status, 404)

    def test_consultas_antes_do_processamento_nao_abrem_o_circuito(self):
        """Regressão: 404 de 'ainda não processado' é resposta válida,
        não falha da dependência — não pode abrir o circuit breaker."""
        _, pedido, _ = self.s.criar_pedido_http()
        for _ in range(4):  # mais que o limiar do breaker (3)
            status, agregado, _ = self.s.http(
                "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
            )
            self.assertEqual(status, 200)
            self.assertFalse(agregado["parcial"])
        _, metricas, _ = self.s.http("GET", self.s.urls["gateway"] + "/metrics")
        self.assertEqual(metricas["circuitos"]["estoque"]["estado"], "fechado")
        self.assertEqual(metricas["circuitos"]["pagamentos"]["estado"], "fechado")
        self.s.bombear()
        _, agregado, _ = self.s.http(
            "GET", self.s.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
        )
        self.assertFalse(agregado["parcial"])
        self.assertIn("reserva_id", agregado["estoque"])

    def test_varios_pedidos_independentes(self):
        ids = []
        for i in range(3):
            _, pedido, _ = self.s.criar_pedido_http(cliente_id=f"cliente-{i}")
            ids.append(pedido["pedido_id"])
        self.s.bombear()
        for pedido_id in ids:
            self.assertEqual(self.s.pedidos.obter_pedido(pedido_id)["status"], "CONFIRMADO")
        self.assertEqual(self.s.pagamentos.contar_pagamentos(), 3)
        self.assertEqual(self.s.barramento.listar_dlq(), [])


if __name__ == "__main__":
    unittest.main()

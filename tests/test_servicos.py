"""Unitários por serviço: pedidos, pagamentos, estoque, notificações."""

import unittest

from apoio import Sistema
from comum import eventos
from comum.http_base import ErroDominio


class BaseServicos(unittest.TestCase):
    def setUp(self):
        self.s = Sistema()

    def tearDown(self):
        self.s.fechar()

    def criar_e_bombear(self, cliente_id="cliente-1", itens=None):
        pedido = self.s.pedidos.criar_pedido(
            cliente_id,
            itens or [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 4990}],
        )
        self.s.bombear()
        return self.s.pedidos.obter_pedido(pedido["pedido_id"])


class TestPedidos(BaseServicos):
    def test_cria_pedido_pendente_com_total_calculado(self):
        pedido = self.s.pedidos.criar_pedido(
            "cliente-1",
            [
                {"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 1000},
                {"produto_id": "caneca-ceramica", "quantidade": 3, "preco_unitario_centavos": 500},
            ],
        )
        self.assertEqual(pedido["status"], "PENDENTE")
        self.assertEqual(pedido["valor_total_centavos"], 3500)

    def test_rejeita_pedido_sem_itens(self):
        with self.assertRaises(ErroDominio) as ctx:
            self.s.pedidos.criar_pedido("cliente-1", [])
        self.assertEqual(ctx.exception.status, 422)

    def test_rejeita_quantidade_zero(self):
        with self.assertRaises(ErroDominio):
            self.s.pedidos.criar_pedido(
                "cliente-1",
                [{"produto_id": "camiseta-azul", "quantidade": 0, "preco_unitario_centavos": 100}],
            )

    def test_rejeita_valor_total_zero(self):
        with self.assertRaises(ErroDominio):
            self.s.pedidos.criar_pedido(
                "cliente-1",
                [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 0}],
            )

    def test_pedido_inexistente_retorna_404(self):
        with self.assertRaises(ErroDominio) as ctx:
            self.s.pedidos.obter_pedido("ped-nao-existe")
        self.assertEqual(ctx.exception.status, 404)

    def test_fluxo_feliz_confirma_o_pedido(self):
        pedido = self.criar_e_bombear()
        self.assertEqual(pedido["status"], "CONFIRMADO")

    def test_evento_repetido_apos_resolucao_nao_muda_status(self):
        pedido = self.criar_e_bombear()
        self.assertEqual(pedido["status"], "CONFIRMADO")
        # Um PAGAMENTO_RECUSADO tardio/duplicado não cancela pedido confirmado.
        evento = eventos.novo_evento(
            "PAGAMENTO_RECUSADO",
            {"pedido_id": pedido["pedido_id"], "pagamento_id": "pag-x", "motivo": "tarde demais"},
        )
        self.s.pedidos._ao_evento(evento)
        self.assertEqual(self.s.pedidos.obter_pedido(pedido["pedido_id"])["status"], "CONFIRMADO")


class TestPagamentos(BaseServicos):
    def test_aprova_pagamento_comum(self):
        pedido = self.criar_e_bombear()
        pagamento = self.s.pagamentos.obter_por_pedido(pedido["pedido_id"])
        self.assertEqual(pagamento["status"], "APROVADO")
        self.assertEqual(pagamento["valor_centavos"], 4990)

    def test_recusa_cliente_bloqueado_e_cancela_pedido(self):
        pedido = self.criar_e_bombear(cliente_id="cliente-bloqueado")
        self.assertEqual(pedido["status"], "CANCELADO")
        self.assertIn("pagamento recusado", pedido["motivo_cancelamento"])
        pagamento = self.s.pagamentos.obter_por_pedido(pedido["pedido_id"])
        self.assertEqual(pagamento["status"], "RECUSADO")

    def test_recusa_acima_do_limite_simulado(self):
        pedido = self.criar_e_bombear(
            itens=[{"produto_id": "teclado-mecanico", "quantidade": 1, "preco_unitario_centavos": 600_000}]
        )
        self.assertEqual(pedido["status"], "CANCELADO")
        pagamento = self.s.pagamentos.obter_por_pedido(pedido["pedido_id"])
        self.assertIn("limite", pagamento["motivo"])

    def test_reentrega_do_evento_nao_cobra_duas_vezes(self):
        pedido = self.s.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 4990}],
        )
        self.s.bombear()
        self.assertEqual(self.s.pagamentos.contar_pagamentos(), 1)
        # Reentrega forçada do PEDIDO_CRIADO para pagamentos.
        conn = self.s.pedidos._conectar()
        try:
            evento_id = conn.execute("SELECT evento_id FROM outbox").fetchone()[0]
        finally:
            conn.close()
        self.s.barramento.reenfileirar(evento_id, "pagamentos")
        self.s.barramento.processar_disponiveis()
        self.assertEqual(self.s.pagamentos.contar_pagamentos(), 1)
        self.assertEqual(
            self.s.pagamentos.metricas.obter("pagamentos_aprovados_total"), 1
        )

    def test_pagamento_inexistente_retorna_404(self):
        with self.assertRaises(ErroDominio) as ctx:
            self.s.pagamentos.obter_por_pedido("ped-x")
        self.assertEqual(ctx.exception.status, 404)


class TestEstoque(BaseServicos):
    def test_reserva_baixa_o_estoque(self):
        antes = self.s.estoque.obter_produto("camiseta-azul")["quantidade_disponivel"]
        self.criar_e_bombear(
            itens=[{"produto_id": "camiseta-azul", "quantidade": 3, "preco_unitario_centavos": 1000}]
        )
        depois = self.s.estoque.obter_produto("camiseta-azul")["quantidade_disponivel"]
        self.assertEqual(depois, antes - 3)

    def test_estoque_insuficiente_cancela_sem_baixar_nada(self):
        self.s.estoque.definir_estoque("teclado-mecanico", "Teclado mecânico (fictício)", 1)
        pedido = self.criar_e_bombear(
            itens=[
                {"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 1000},
                {"produto_id": "teclado-mecanico", "quantidade": 5, "preco_unitario_centavos": 1000},
            ]
        )
        self.assertEqual(pedido["status"], "CANCELADO")
        self.assertIn("estoque insuficiente", pedido["motivo_cancelamento"])
        # Tudo ou nada: a camiseta NÃO foi baixada.
        self.assertEqual(
            self.s.estoque.obter_produto("camiseta-azul")["quantidade_disponivel"], 50
        )

    def test_produto_desconhecido_conta_como_insuficiente(self):
        pedido = self.criar_e_bombear(
            itens=[{"produto_id": "produto-fantasma", "quantidade": 1, "preco_unitario_centavos": 1000}]
        )
        self.assertEqual(pedido["status"], "CANCELADO")

    def test_reentrega_nao_baixa_estoque_duas_vezes(self):
        pedido = self.criar_e_bombear(
            itens=[{"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 1000}]
        )
        self.assertEqual(
            self.s.estoque.obter_produto("camiseta-azul")["quantidade_disponivel"], 48
        )
        evento = eventos.novo_evento(
            "PAGAMENTO_APROVADO",
            {
                "pedido_id": pedido["pedido_id"],
                "pagamento_id": "pag-duplicado",
                "valor_centavos": 2000,
                "itens": [{"produto_id": "camiseta-azul", "quantidade": 2}],
            },
        )
        self.s.estoque._ao_pagamento_aprovado(evento)
        self.assertEqual(
            self.s.estoque.obter_produto("camiseta-azul")["quantidade_disponivel"], 48
        )

    def test_reserva_consultavel_por_pedido(self):
        pedido = self.criar_e_bombear()
        reserva = self.s.estoque.obter_reserva_por_pedido(pedido["pedido_id"])
        self.assertTrue(reserva["reserva_id"].startswith("res-"))


class TestNotificacoes(BaseServicos):
    def test_registra_a_sequencia_do_fluxo_feliz(self):
        pedido = self.criar_e_bombear()
        tipos = [n["tipo_evento"] for n in self.s.notificacoes.listar_por_pedido(pedido["pedido_id"])]
        self.assertEqual(tipos, ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "ESTOQUE_RESERVADO"])

    def test_registra_recusa(self):
        pedido = self.criar_e_bombear(cliente_id="cliente-bloqueado")
        tipos = [n["tipo_evento"] for n in self.s.notificacoes.listar_por_pedido(pedido["pedido_id"])]
        self.assertEqual(tipos, ["PEDIDO_CRIADO", "PAGAMENTO_RECUSADO"])

    def test_mesmo_evento_nao_gera_duas_notificacoes(self):
        pedido = self.criar_e_bombear()
        evento = eventos.novo_evento(
            "ESTOQUE_RESERVADO", {"pedido_id": pedido["pedido_id"], "reserva_id": "res-x"}
        )
        self.s.notificacoes._ao_evento(evento)
        self.s.notificacoes._ao_evento(evento)
        tipos = [n["tipo_evento"] for n in self.s.notificacoes.listar_por_pedido(pedido["pedido_id"])]
        self.assertEqual(tipos.count("ESTOQUE_RESERVADO"), 2)  # a original + esta (id novo)
        # Reprocessar o MESMO id não duplica:
        self.s.notificacoes._ao_evento(evento)
        tipos = [n["tipo_evento"] for n in self.s.notificacoes.listar_por_pedido(pedido["pedido_id"])]
        self.assertEqual(tipos.count("ESTOQUE_RESERVADO"), 2)


if __name__ == "__main__":
    unittest.main()

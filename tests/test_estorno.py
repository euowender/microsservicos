"""Compensação da saga: estoque insuficiente após pagamento aprovado
precisa estornar o pagamento, uma única vez, e avisar o cliente.

Antes desta etapa o fluxo cancelava o pedido e a notificação prometia
um estorno que nunca acontecia (limite declarado no README).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from apoio import Sistema
from comum import contratos, eventos
from comum.barramento import BarramentoEventos
from pagamentos.servico import ServicoPagamentos


class BaseEstorno(unittest.TestCase):
    def setUp(self):
        self.s = Sistema()

    def tearDown(self):
        self.s.fechar()

    def criar_sem_estoque_e_bombear(self):
        self.s.estoque.definir_estoque("teclado-mecanico", "Teclado mecânico (fictício)", 1)
        pedido = self.s.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "teclado-mecanico", "quantidade": 5, "preco_unitario_centavos": 1000}],
        )
        self.s.bombear()
        return pedido["pedido_id"]

    def eventos_de_estorno_na_outbox(self):
        conn = self.s.pagamentos._conectar()
        try:
            linhas = conn.execute(
                "SELECT payload FROM outbox WHERE tipo = 'PAGAMENTO_ESTORNADO'"
            ).fetchall()
        finally:
            conn.close()
        return [json.loads(l[0]) for l in linhas]


class TestEstorno(BaseEstorno):
    def test_estoque_insuficiente_estorna_pagamento_aprovado(self):
        pedido_id = self.criar_sem_estoque_e_bombear()
        pagamento = self.s.pagamentos.obter_por_pedido(pedido_id)
        self.assertEqual(pagamento["status"], "ESTORNADO")
        self.assertEqual(pagamento["valor_centavos"], 5000)
        self.assertIn("estornado_em", pagamento)
        self.assertEqual(self.s.pedidos.obter_pedido(pedido_id)["status"], "CANCELADO")

    def test_cliente_e_avisado_do_estorno(self):
        pedido_id = self.criar_sem_estoque_e_bombear()
        tipos = [n["tipo_evento"] for n in self.s.notificacoes.listar_por_pedido(pedido_id)]
        self.assertEqual(
            tipos,
            ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "ESTOQUE_INSUFICIENTE", "PAGAMENTO_ESTORNADO"],
        )

    def test_reentrega_nao_estorna_duas_vezes(self):
        pedido_id = self.criar_sem_estoque_e_bombear()
        repetido = eventos.novo_evento(
            "ESTOQUE_INSUFICIENTE", {"pedido_id": pedido_id, "produto_id": "teclado-mecanico"}
        )
        self.s.pagamentos._ao_estoque_insuficiente(repetido)
        self.assertEqual(len(self.eventos_de_estorno_na_outbox()), 1)
        self.assertEqual(
            self.s.pagamentos.obter_por_pedido(pedido_id)["status"], "ESTORNADO"
        )

    def test_pagamento_recusado_nao_e_estornado(self):
        pedido = self.s.pedidos.criar_pedido(
            "cliente-bloqueado",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        self.s.bombear()
        evento = eventos.novo_evento(
            "ESTOQUE_INSUFICIENTE",
            {"pedido_id": pedido["pedido_id"], "produto_id": "camiseta-azul"},
        )
        self.s.pagamentos._ao_estoque_insuficiente(evento)
        self.assertEqual(
            self.s.pagamentos.obter_por_pedido(pedido["pedido_id"])["status"], "RECUSADO"
        )
        self.assertEqual(self.eventos_de_estorno_na_outbox(), [])

    def test_pedido_sem_pagamento_nao_quebra_nem_cria_registro(self):
        evento = eventos.novo_evento(
            "ESTOQUE_INSUFICIENTE", {"pedido_id": "ped-inexistente", "produto_id": "x"}
        )
        self.s.pagamentos._ao_estoque_insuficiente(evento)
        self.assertEqual(self.s.pagamentos.contar_pagamentos(), 0)
        self.assertEqual(self.eventos_de_estorno_na_outbox(), [])

    def test_evento_de_estorno_respeita_o_contrato(self):
        self.criar_sem_estoque_e_bombear()
        produzidos = self.eventos_de_estorno_na_outbox()
        self.assertEqual(len(produzidos), 1)
        contratos.validar_evento(produzidos[0])
        self.assertEqual(produzidos[0]["dados"]["valor_centavos"], 5000)
        self.assertEqual(produzidos[0]["dados"]["motivo"], "estoque insuficiente: teclado-mecanico")


class TestMigracaoBancoAntigo(unittest.TestCase):
    def test_banco_sem_coluna_de_estorno_ganha_a_coluna_e_estorna(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = str(Path(tmp) / "pagamentos.db")
            conn = sqlite3.connect(caminho)
            conn.execute(
                """
                CREATE TABLE pagamentos (
                    id TEXT PRIMARY KEY,
                    pedido_id TEXT NOT NULL UNIQUE,
                    valor_centavos INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    motivo TEXT,
                    criado_em TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO pagamentos VALUES ('pag-antigo', 'ped-antigo', 7000, "
                "'APROVADO', NULL, '2026-12-10T00:00:00+00:00')"
            )
            conn.commit()
            conn.close()

            barramento = BarramentoEventos(str(Path(tmp) / "barramento.db"))
            pagamentos = ServicoPagamentos(caminho, barramento)
            evento = eventos.novo_evento(
                "ESTOQUE_INSUFICIENTE",
                {"pedido_id": "ped-antigo", "produto_id": "camiseta-azul"},
            )
            pagamentos._ao_estoque_insuficiente(evento)
            pagamento = pagamentos.obter_por_pedido("ped-antigo")
            self.assertEqual(pagamento["status"], "ESTORNADO")
            self.assertIn("estornado_em", pagamento)


if __name__ == "__main__":
    unittest.main()

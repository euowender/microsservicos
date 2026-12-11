"""Outbox transacional: o evento só existe se a transação commitar."""

import json
import unittest

from apoio import Sistema
from comum import eventos, outbox
from comum.http_base import ErroDominio


class TestOutbox(unittest.TestCase):
    def setUp(self):
        self.sistema = Sistema()

    def tearDown(self):
        self.sistema.fechar()

    def _contar(self, tabela, onde=""):
        conn = self.sistema.pedidos._conectar()
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {tabela} {onde}").fetchone()[0]
        finally:
            conn.close()

    def test_pedido_criado_grava_evento_na_outbox_na_mesma_transacao(self):
        self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        self.assertEqual(self._contar("pedidos"), 1)
        self.assertEqual(self._contar("outbox", "WHERE publicado = 0"), 1)

    def test_pedido_invalido_nao_grava_nem_pedido_nem_evento(self):
        with self.assertRaises(ErroDominio):
            self.sistema.pedidos.criar_pedido("cliente-1", [])
        self.assertEqual(self._contar("pedidos"), 0)
        self.assertEqual(self._contar("outbox"), 0)

    def test_evento_nao_commitado_e_invisivel_para_o_relay(self):
        """A prova central: sem commit, o relay não vê o evento."""
        conn = self.sistema.pedidos._conectar()
        try:
            conn.execute(
                "INSERT INTO pedidos (id, cliente_id, status, itens, valor_total_centavos, criado_em) "
                "VALUES ('ped-manual', 'c1', 'PENDENTE', '[]', 100, '2026-12-10T00:00:00+00:00')"
            )
            evento = eventos.novo_evento(
                "PEDIDO_CRIADO",
                {
                    "pedido_id": "ped-manual",
                    "cliente_id": "c1",
                    "itens": [
                        {"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 100}
                    ],
                    "valor_total_centavos": 100,
                },
            )
            outbox.registrar(conn, evento)
            # Sem commit: outra conexão (a do relay) não enxerga nada.
            self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 0)
            conn.commit()
        finally:
            conn.close()
        # Depois do commit, o evento aparece e é publicado uma vez.
        self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 1)
        self.assertEqual(self._contar("outbox", "WHERE publicado = 1"), 1)

    def test_rollback_descarta_pedido_e_evento_juntos(self):
        conn = self.sistema.pedidos._conectar()
        try:
            conn.execute(
                "INSERT INTO pedidos (id, cliente_id, status, itens, valor_total_centavos, criado_em) "
                "VALUES ('ped-rollback', 'c1', 'PENDENTE', '[]', 100, '2026-12-10T00:00:00+00:00')"
            )
            evento = eventos.novo_evento(
                "PEDIDO_CRIADO",
                {
                    "pedido_id": "ped-rollback",
                    "cliente_id": "c1",
                    "itens": [
                        {"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 100}
                    ],
                    "valor_total_centavos": 100,
                },
            )
            outbox.registrar(conn, evento)
            conn.rollback()
        finally:
            conn.close()
        self.assertEqual(self._contar("pedidos"), 0)
        self.assertEqual(self._contar("outbox"), 0)
        self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 0)

    def test_relay_publica_cada_evento_uma_unica_vez(self):
        self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 1)
        self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 0)
        # 1 evento PEDIDO_CRIADO → entregas para pagamentos e notificações.
        self.assertEqual(self.sistema.barramento.pendentes(), 2)

    def test_payload_da_outbox_e_o_evento_completo(self):
        pedido = self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 500}],
        )
        conn = self.sistema.pedidos._conectar()
        try:
            payload = json.loads(conn.execute("SELECT payload FROM outbox").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(payload["dados"]["pedido_id"], pedido["pedido_id"])
        self.assertEqual(payload["dados"]["valor_total_centavos"], 1000)


if __name__ == "__main__":
    unittest.main()

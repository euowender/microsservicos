"""Resiliência do relay da outbox: evento venenoso não trava a fila.

Antes desta proteção, um único registro impossível de publicar
(payload corrompido, evento sem campos obrigatórios, barramento
recusando sempre) abortava o lote inteiro: nenhum evento depois dele
saía, e cada ciclo do worker tentava o mesmo registro de novo, para
sempre. Estes testes provam o comportamento novo: isolamento por
evento, tentativas contadas com motivo, quarentena ao esgotar o
limite e absorção de falha transitória.
"""

import io
import sqlite3
import tempfile
import unittest
from pathlib import Path

from apoio import Sistema
from comum import eventos, outbox
from comum.log_json import LogJson
from comum.worker import Worker


def _inserir_veneno(sistema, evento_id="evt-veneno", payload="{json quebrado"):
    conn = sistema.pedidos._conectar()
    try:
        conn.execute(
            "INSERT INTO outbox (evento_id, tipo, payload, publicado, criado_em) "
            "VALUES (?, 'PEDIDO_CRIADO', ?, 0, '2026-12-11T00:00:00+00:00')",
            (evento_id, payload),
        )
        conn.commit()
    finally:
        conn.close()


def _linha_outbox(sistema, evento_id):
    conn = sistema.pedidos._conectar()
    try:
        return conn.execute(
            "SELECT publicado, tentativas, ultimo_erro FROM outbox WHERE evento_id = ?",
            (evento_id,),
        ).fetchone()
    finally:
        conn.close()


class TestEventoVenenoso(unittest.TestCase):
    def setUp(self):
        self.sistema = Sistema()

    def tearDown(self):
        self.sistema.fechar()

    def test_veneno_nao_bloqueia_evento_valido_seguinte(self):
        _inserir_veneno(self.sistema)  # entra antes do evento válido
        self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        publicados = self.sistema.pedidos.relay.publicar_pendentes()
        self.assertEqual(publicados, 1)  # o válido saiu apesar do veneno à frente
        publicado, tentativas, erro = _linha_outbox(self.sistema, "evt-veneno")
        self.assertEqual(publicado, outbox.PENDENTE)
        self.assertEqual(tentativas, 1)
        self.assertIn("JSONDecodeError", erro)

    def test_veneno_vai_para_quarentena_ao_esgotar_tentativas(self):
        _inserir_veneno(self.sistema)
        relay = self.sistema.pedidos.relay
        for _ in range(3):
            self.assertEqual(relay.publicar_pendentes(), 0)
        publicado, tentativas, _ = _linha_outbox(self.sistema, "evt-veneno")
        self.assertEqual(publicado, outbox.QUARENTENA)
        self.assertEqual(tentativas, 3)
        # Quarentena não é tentada de novo: o contador fica parado.
        self.assertEqual(relay.publicar_pendentes(), 0)
        self.assertEqual(_linha_outbox(self.sistema, "evt-veneno")[1], 3)
        quarentena = relay.em_quarentena()
        self.assertEqual(len(quarentena), 1)
        self.assertEqual(quarentena[0]["evento_id"], "evt-veneno")
        self.assertIn("JSONDecodeError", quarentena[0]["motivo"])

    def test_evento_sem_campo_obrigatorio_tambem_e_isolado(self):
        _inserir_veneno(
            self.sistema,
            evento_id="evt-sem-tipo",
            payload='{"id": "evt-sem-tipo", "dados": {}}',  # sem "tipo"
        )
        self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        self.assertEqual(self.sistema.pedidos.relay.publicar_pendentes(), 1)
        _, tentativas, erro = _linha_outbox(self.sistema, "evt-sem-tipo")
        self.assertEqual(tentativas, 1)
        self.assertIn("KeyError", erro)


class _BarramentoInstavel:
    """Falha nas primeiras N publicações e depois aceita."""

    def __init__(self, falhas_iniciais: int):
        self._falhas_restantes = falhas_iniciais
        self.publicados = []

    def publicar(self, evento):
        if self._falhas_restantes > 0:
            self._falhas_restantes -= 1
            raise ConnectionError("barramento indisponível")
        self.publicados.append(evento)
        return 1


class TestFalhaTransitoria(unittest.TestCase):
    def setUp(self):
        self.sistema = Sistema()

    def tearDown(self):
        self.sistema.fechar()

    def test_falha_transitoria_e_absorvida_na_tentativa_seguinte(self):
        self.sistema.pedidos.criar_pedido(
            "cliente-1",
            [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
        )
        barramento = _BarramentoInstavel(falhas_iniciais=1)
        relay = outbox.RelayOutbox(
            self.sistema.pedidos._conectar,
            barramento,
            LogJson("teste", io.StringIO()),
        )
        self.assertEqual(relay.publicar_pendentes(), 0)  # falhou, sem levantar
        self.assertEqual(relay.publicar_pendentes(), 1)  # segunda tentativa publica
        self.assertEqual(len(barramento.publicados), 1)
        publicado, _, _ = _linha_outbox(
            self.sistema, barramento.publicados[0]["id"]
        )
        self.assertEqual(publicado, outbox.PUBLICADO)


class _RelayQuebrado:
    def publicar_pendentes(self):
        raise RuntimeError("banco do serviço indisponível")


class _RelayBom:
    def publicar_pendentes(self):
        return 2


class _BarramentoMinimo:
    def processar_disponiveis(self):
        return {"entregues": 1, "duplicados_ignorados": 0, "retentativas": 0, "dlq": 0}


class TestWorkerIsolaRelayQuebrado(unittest.TestCase):
    def test_relay_quebrado_nao_bloqueia_outros_nem_o_barramento(self):
        worker = Worker([_RelayQuebrado(), _RelayBom()], _BarramentoMinimo())
        resumo = worker.ciclo()
        self.assertEqual(resumo["publicados"], 2)
        self.assertEqual(resumo["relays_com_falha"], 1)
        self.assertEqual(resumo["entregues"], 1)


class TestMigracaoTabelaAntiga(unittest.TestCase):
    def test_banco_com_esquema_antigo_ganha_colunas_sem_perder_registros(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = str(Path(tmp) / "antigo.db")
            conn = sqlite3.connect(caminho)
            conn.execute(
                "CREATE TABLE outbox ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "evento_id TEXT NOT NULL UNIQUE, tipo TEXT NOT NULL, "
                "payload TEXT NOT NULL, publicado INTEGER NOT NULL DEFAULT 0, "
                "criado_em TEXT NOT NULL)"
            )
            evento = eventos.novo_evento("PEDIDO_CRIADO", {"pedido_id": "ped-1"})
            conn.execute(
                "INSERT INTO outbox (evento_id, tipo, payload, publicado, criado_em) "
                "VALUES (?, ?, ?, 0, ?)",
                (evento["id"], evento["tipo"], "{}", evento["ocorrido_em"]),
            )
            conn.commit()
            outbox.garantir_tabela(conn)
            colunas = {linha[1] for linha in conn.execute("PRAGMA table_info(outbox)")}
            total = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            conn.close()
        self.assertIn("tentativas", colunas)
        self.assertIn("ultimo_erro", colunas)
        self.assertEqual(total, 1)


if __name__ == "__main__":
    unittest.main()

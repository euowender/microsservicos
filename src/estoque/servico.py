"""Serviço de estoque.

Consome PAGAMENTO_APROVADO e tenta reservar todos os itens de forma
atômica: ou reserva tudo (ESTOQUE_RESERVADO) ou não reserva nada
(ESTOQUE_INSUFICIENTE indicando o primeiro produto em falta). A
reserva e o evento saem na mesma transação (outbox).

Catálogo inicial é fictício e semeado na criação do serviço; a rota
POST /estoque/produtos existe para testes e demonstração ajustarem o
estoque.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from comum import correlacao, eventos, outbox
from comum.http_base import Aplicacao, ErroDominio
from comum.log_json import LogJson
from comum.metricas import Metricas

NOME = "estoque"

CATALOGO_SIMULADO = [
    ("camiseta-azul", "Camiseta azul (fictícia)", 50),
    ("caneca-ceramica", "Caneca de cerâmica (fictícia)", 30),
    ("livro-algoritmos", "Livro de algoritmos (fictício)", 12),
    ("teclado-mecanico", "Teclado mecânico (fictício)", 5),
]


class ServicoEstoque:
    def __init__(self, caminho_db: str, barramento, saida_log=None):
        self.caminho_db = caminho_db
        self.barramento = barramento
        self.log = LogJson(NOME, saida_log)
        self.metricas = Metricas(NOME)
        self._criar_tabelas()
        self.relay = outbox.RelayOutbox(self._conectar, barramento, self.log)
        barramento.assinar(NOME, ["PAGAMENTO_APROVADO"], self._ao_pagamento_aprovado)

    def _conectar(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.caminho_db, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _criar_tabelas(self) -> None:
        conn = self._conectar()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS produtos (
                    produto_id TEXT PRIMARY KEY,
                    nome TEXT NOT NULL,
                    quantidade INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reservas (
                    id TEXT PRIMARY KEY,
                    pedido_id TEXT NOT NULL UNIQUE,
                    itens TEXT NOT NULL,
                    criado_em TEXT NOT NULL
                );
                """
            )
            outbox.garantir_tabela(conn)
            for produto_id, nome, qtd in CATALOGO_SIMULADO:
                conn.execute(
                    "INSERT OR IGNORE INTO produtos (produto_id, nome, quantidade) VALUES (?, ?, ?)",
                    (produto_id, nome, qtd),
                )
            conn.commit()
        finally:
            conn.close()

    # ---------- domínio ----------

    def definir_estoque(self, produto_id: str, nome: str, quantidade: int) -> dict:
        if quantidade < 0:
            raise ErroDominio(422, "quantidade não pode ser negativa", "validacao")
        conn = self._conectar()
        try:
            conn.execute(
                "INSERT INTO produtos (produto_id, nome, quantidade) VALUES (?, ?, ?) "
                "ON CONFLICT(produto_id) DO UPDATE SET nome = excluded.nome, quantidade = excluded.quantidade",
                (produto_id, nome, quantidade),
            )
            conn.commit()
        finally:
            conn.close()
        return self.obter_produto(produto_id)

    def obter_produto(self, produto_id: str) -> dict:
        conn = self._conectar()
        try:
            linha = conn.execute(
                "SELECT produto_id, nome, quantidade FROM produtos WHERE produto_id = ?",
                (produto_id,),
            ).fetchone()
        finally:
            conn.close()
        if linha is None:
            raise ErroDominio(404, f"produto não encontrado: {produto_id}", "nao_encontrado")
        return {"produto_id": linha[0], "nome": linha[1], "quantidade_disponivel": linha[2]}

    def obter_reserva_por_pedido(self, pedido_id: str) -> dict:
        conn = self._conectar()
        try:
            linha = conn.execute(
                "SELECT id, pedido_id, itens, criado_em FROM reservas WHERE pedido_id = ?",
                (pedido_id,),
            ).fetchone()
        finally:
            conn.close()
        if linha is None:
            raise ErroDominio(404, f"reserva não encontrada para o pedido {pedido_id}", "nao_encontrado")
        return {
            "reserva_id": linha[0],
            "pedido_id": linha[1],
            "itens": json.loads(linha[2]),
            "criado_em": linha[3],
        }

    def _ao_pagamento_aprovado(self, evento: dict) -> None:
        correlacao.definir(evento.get("correlation_id"))
        dados = evento["dados"]
        pedido_id = dados["pedido_id"]
        itens = dados["itens"]
        conn = self._conectar()
        try:
            existente = conn.execute(
                "SELECT id FROM reservas WHERE pedido_id = ?", (pedido_id,)
            ).fetchone()
            if existente:
                self.metricas.incrementar("reservas_duplicadas_evitadas_total")
                return
            # Verifica tudo antes de baixar qualquer item (tudo ou nada).
            faltante = None
            for item in itens:
                linha = conn.execute(
                    "SELECT quantidade FROM produtos WHERE produto_id = ?",
                    (item["produto_id"],),
                ).fetchone()
                disponivel = linha[0] if linha else 0
                if disponivel < int(item["quantidade"]):
                    faltante = item["produto_id"]
                    break
            if faltante:
                saida = eventos.novo_evento(
                    "ESTOQUE_INSUFICIENTE",
                    {"pedido_id": pedido_id, "produto_id": faltante},
                )
                outbox.registrar(conn, saida)
                conn.commit()
                self.metricas.incrementar("estoque_insuficiente_total")
                self.log.aviso("estoque insuficiente", pedido_id=pedido_id, produto_id=faltante)
                return
            for item in itens:
                conn.execute(
                    "UPDATE produtos SET quantidade = quantidade - ? WHERE produto_id = ?",
                    (int(item["quantidade"]), item["produto_id"]),
                )
            reserva_id = "res-" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO reservas (id, pedido_id, itens, criado_em) VALUES (?, ?, ?, ?)",
                (reserva_id, pedido_id, json.dumps(itens), datetime.now(timezone.utc).isoformat()),
            )
            saida = eventos.novo_evento(
                "ESTOQUE_RESERVADO", {"pedido_id": pedido_id, "reserva_id": reserva_id}
            )
            outbox.registrar(conn, saida)
            conn.commit()
        finally:
            conn.close()
        self.metricas.incrementar("reservas_total")
        self.metricas.incrementar("eventos_processados_total")
        self.log.info("estoque reservado", pedido_id=pedido_id, reserva_id=reserva_id)

    # ---------- HTTP ----------

    def aplicacao(self) -> Aplicacao:
        app = Aplicacao(NOME, self.log, self.metricas)

        @app.rota("GET", "/estoque/produto/{produto_id}")
        def obter(req):
            return 200, self.obter_produto(req.params["produto_id"])

        @app.rota("POST", "/estoque/produtos")
        def definir(req):
            produto = self.definir_estoque(
                req.corpo.get("produto_id", ""),
                req.corpo.get("nome", ""),
                int(req.corpo.get("quantidade", 0)),
            )
            return 200, produto

        @app.rota("GET", "/estoque/reserva/pedido/{pedido_id}")
        def reserva(req):
            return 200, self.obter_reserva_por_pedido(req.params["pedido_id"])

        @app.rota("GET", "/health")
        def health(req):
            return 200, {"servico": NOME, "status": "ok"}

        @app.rota("GET", "/metrics")
        def metrics(req):
            return 200, self.metricas.retrato()

        return app

"""Serviço de pedidos.

Responsabilidades:
- Aceitar pedidos (validação + persistência + evento PEDIDO_CRIADO na
  mesma transação, via outbox).
- Reagir aos desfechos: PAGAMENTO_RECUSADO e ESTOQUE_INSUFICIENTE
  cancelam; ESTOQUE_RESERVADO confirma.
- Expor consulta de pedidos, /health e /metrics.

Não conhece pagamentos nem estoque por dentro: só os eventos do
contrato v1.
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

NOME = "pedidos"


class ServicoPedidos:
    def __init__(self, caminho_db: str, barramento, saida_log=None):
        self.caminho_db = caminho_db
        self.barramento = barramento
        self.log = LogJson(NOME, saida_log)
        self.metricas = Metricas(NOME)
        self._criar_tabelas()
        self.relay = outbox.RelayOutbox(self._conectar, barramento, self.log)
        barramento.assinar(NOME, ["PAGAMENTO_RECUSADO", "ESTOQUE_RESERVADO", "ESTOQUE_INSUFICIENTE"], self._ao_evento)

    def _conectar(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.caminho_db, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _criar_tabelas(self) -> None:
        conn = self._conectar()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pedidos (
                    id TEXT PRIMARY KEY,
                    cliente_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    itens TEXT NOT NULL,
                    valor_total_centavos INTEGER NOT NULL,
                    motivo_cancelamento TEXT,
                    criado_em TEXT NOT NULL
                )
                """
            )
            outbox.garantir_tabela(conn)
            conn.commit()
        finally:
            conn.close()

    # ---------- domínio ----------

    def criar_pedido(self, cliente_id: str, itens: list[dict]) -> dict:
        if not cliente_id:
            raise ErroDominio(422, "cliente_id é obrigatório", "validacao")
        if not itens:
            raise ErroDominio(422, "pedido precisa de ao menos um item", "validacao")
        for item in itens:
            if not item.get("produto_id"):
                raise ErroDominio(422, "item sem produto_id", "validacao")
            if int(item.get("quantidade", 0)) < 1:
                raise ErroDominio(422, "quantidade deve ser >= 1", "validacao")
            if int(item.get("preco_unitario_centavos", -1)) < 0:
                raise ErroDominio(422, "preço unitário não pode ser negativo", "validacao")
        valor_total = sum(
            int(i["quantidade"]) * int(i["preco_unitario_centavos"]) for i in itens
        )
        if valor_total <= 0:
            raise ErroDominio(422, "valor total do pedido deve ser positivo", "validacao")

        pedido_id = "ped-" + uuid.uuid4().hex[:12]
        criado_em = datetime.now(timezone.utc).isoformat()
        evento = eventos.novo_evento(
            "PEDIDO_CRIADO",
            {
                "pedido_id": pedido_id,
                "cliente_id": cliente_id,
                "itens": [
                    {
                        "produto_id": i["produto_id"],
                        "quantidade": int(i["quantidade"]),
                        "preco_unitario_centavos": int(i["preco_unitario_centavos"]),
                    }
                    for i in itens
                ],
                "valor_total_centavos": valor_total,
            },
        )
        conn = self._conectar()
        try:
            # Transação única: pedido + evento na outbox. Ou os dois, ou nenhum.
            conn.execute(
                "INSERT INTO pedidos (id, cliente_id, status, itens, valor_total_centavos, criado_em) "
                "VALUES (?, ?, 'PENDENTE', ?, ?, ?)",
                (pedido_id, cliente_id, json.dumps(evento["dados"]["itens"]), valor_total, criado_em),
            )
            outbox.registrar(conn, evento)
            conn.commit()
        finally:
            conn.close()
        self.metricas.incrementar("pedidos_criados_total")
        self.log.info("pedido criado", pedido_id=pedido_id, valor_total_centavos=valor_total)
        return self.obter_pedido(pedido_id)

    def obter_pedido(self, pedido_id: str) -> dict:
        conn = self._conectar()
        try:
            linha = conn.execute(
                "SELECT id, cliente_id, status, itens, valor_total_centavos, motivo_cancelamento, criado_em "
                "FROM pedidos WHERE id = ?",
                (pedido_id,),
            ).fetchone()
        finally:
            conn.close()
        if linha is None:
            raise ErroDominio(404, f"pedido não encontrado: {pedido_id}", "nao_encontrado")
        return self._para_api(linha)

    def listar_pedidos(self) -> list[dict]:
        conn = self._conectar()
        try:
            linhas = conn.execute(
                "SELECT id, cliente_id, status, itens, valor_total_centavos, motivo_cancelamento, criado_em "
                "FROM pedidos ORDER BY criado_em"
            ).fetchall()
        finally:
            conn.close()
        return [self._para_api(l) for l in linhas]

    @staticmethod
    def _para_api(linha) -> dict:
        pedido = {
            "pedido_id": linha[0],
            "cliente_id": linha[1],
            "status": linha[2],
            "itens": json.loads(linha[3]),
            "valor_total_centavos": linha[4],
            "criado_em": linha[6],
        }
        if linha[5]:
            pedido["motivo_cancelamento"] = linha[5]
        return pedido

    # ---------- consumo de eventos ----------

    def _ao_evento(self, evento: dict) -> None:
        correlacao.definir(evento.get("correlation_id"))
        dados = evento["dados"]
        pedido_id = dados["pedido_id"]
        conn = self._conectar()
        try:
            atual = conn.execute(
                "SELECT status FROM pedidos WHERE id = ?", (pedido_id,)
            ).fetchone()
            if atual is None:
                raise ValueError(f"evento para pedido desconhecido: {pedido_id}")
            if atual[0] != "PENDENTE":
                # Já resolvido (ex.: duplicidade ou corrida de eventos):
                # efeito idempotente — nada a fazer.
                self.metricas.incrementar("eventos_sem_efeito_total")
                return
            if evento["tipo"] == "ESTOQUE_RESERVADO":
                conn.execute(
                    "UPDATE pedidos SET status = 'CONFIRMADO' WHERE id = ?", (pedido_id,)
                )
                self.metricas.incrementar("pedidos_confirmados_total")
            elif evento["tipo"] == "PAGAMENTO_RECUSADO":
                conn.execute(
                    "UPDATE pedidos SET status = 'CANCELADO', motivo_cancelamento = ? WHERE id = ?",
                    (f"pagamento recusado: {dados.get('motivo', '')}", pedido_id),
                )
                self.metricas.incrementar("pedidos_cancelados_total")
            elif evento["tipo"] == "ESTOQUE_INSUFICIENTE":
                conn.execute(
                    "UPDATE pedidos SET status = 'CANCELADO', motivo_cancelamento = ? WHERE id = ?",
                    (f"estoque insuficiente: {dados.get('produto_id', '')}", pedido_id),
                )
                self.metricas.incrementar("pedidos_cancelados_total")
            conn.commit()
        finally:
            conn.close()
        self.metricas.incrementar("eventos_processados_total")
        self.log.info("evento aplicado ao pedido", pedido_id=pedido_id, tipo=evento["tipo"])

    # ---------- HTTP ----------

    def aplicacao(self) -> Aplicacao:
        app = Aplicacao(NOME, self.log, self.metricas)

        @app.rota("POST", "/pedidos")
        def criar(req):
            pedido = self.criar_pedido(req.corpo.get("cliente_id", ""), req.corpo.get("itens") or [])
            return 201, pedido

        @app.rota("GET", "/pedidos/{pedido_id}")
        def obter(req):
            return 200, self.obter_pedido(req.params["pedido_id"])

        @app.rota("GET", "/pedidos")
        def listar(req):
            return 200, {"pedidos": self.listar_pedidos()}

        @app.rota("GET", "/health")
        def health(req):
            return 200, {"servico": NOME, "status": "ok"}

        @app.rota("GET", "/metrics")
        def metrics(req):
            return 200, self.metricas.retrato()

        return app

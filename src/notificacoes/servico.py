"""Serviço de notificações (componente leve).

Assina todos os eventos do fluxo e registra a notificação que seria
enviada ao cliente (e-mail/WhatsApp reais estão fora do escopo: aqui
a notificação é persistida e consultável, o que basta para provar o
consumo). É o exemplo clássico do desenho: se este serviço cair,
pedidos, pagamentos e estoque continuam — as notificações apenas
atrasam, porque os eventos ficam na fila durável esperando.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

from comum import correlacao
from comum.http_base import Aplicacao
from comum.log_json import LogJson
from comum.metricas import Metricas

NOME = "notificacoes"

TIPOS_ASSINADOS = [
    "PEDIDO_CRIADO",
    "PAGAMENTO_APROVADO",
    "PAGAMENTO_RECUSADO",
    "ESTOQUE_RESERVADO",
    "ESTOQUE_INSUFICIENTE",
    "PAGAMENTO_ESTORNADO",
]

MENSAGENS = {
    "PEDIDO_CRIADO": "Recebemos seu pedido {pedido_id} e estamos processando o pagamento.",
    "PAGAMENTO_APROVADO": "Pagamento do pedido {pedido_id} aprovado. Separando seus itens.",
    "PAGAMENTO_RECUSADO": "Não conseguimos aprovar o pagamento do pedido {pedido_id}. Tente outro meio de pagamento.",
    "ESTOQUE_RESERVADO": "Pedido {pedido_id} confirmado! Seus itens foram reservados.",
    "ESTOQUE_INSUFICIENTE": "Um item do pedido {pedido_id} esgotou. O pedido foi cancelado e o valor será estornado.",
    "PAGAMENTO_ESTORNADO": "Estorno do pedido {pedido_id} concluído. O valor voltou para o meio de pagamento original.",
}


class ServicoNotificacoes:
    def __init__(self, caminho_db: str, barramento, saida_log=None):
        self.caminho_db = caminho_db
        self.barramento = barramento
        self.log = LogJson(NOME, saida_log)
        self.metricas = Metricas(NOME)
        self._criar_tabelas()
        barramento.assinar(NOME, TIPOS_ASSINADOS, self._ao_evento)

    def _conectar(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.caminho_db, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _criar_tabelas(self) -> None:
        conn = self._conectar()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notificacoes (
                    id TEXT PRIMARY KEY,
                    evento_id TEXT NOT NULL UNIQUE,
                    pedido_id TEXT NOT NULL,
                    tipo_evento TEXT NOT NULL,
                    mensagem TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    criado_em TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _ao_evento(self, evento: dict) -> None:
        correlacao.definir(evento.get("correlation_id"))
        pedido_id = evento["dados"]["pedido_id"]
        mensagem = MENSAGENS[evento["tipo"]].format(pedido_id=pedido_id)
        conn = self._conectar()
        try:
            # UNIQUE(evento_id): mesmo se o barramento reentregar, uma
            # única notificação existe por evento.
            cur = conn.execute(
                "INSERT OR IGNORE INTO notificacoes "
                "(id, evento_id, pedido_id, tipo_evento, mensagem, correlation_id, criado_em) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "not-" + uuid.uuid4().hex[:12],
                    evento["id"],
                    pedido_id,
                    evento["tipo"],
                    mensagem,
                    evento.get("correlation_id", "-"),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
            if cur.rowcount:
                self.metricas.incrementar("notificacoes_enviadas_total")
            else:
                self.metricas.incrementar("notificacoes_duplicadas_evitadas_total")
        finally:
            conn.close()
        self.metricas.incrementar("eventos_processados_total")
        self.log.info("notificação registrada", pedido_id=pedido_id, tipo=evento["tipo"])

    def listar_por_pedido(self, pedido_id: str) -> list[dict]:
        conn = self._conectar()
        try:
            linhas = conn.execute(
                "SELECT id, tipo_evento, mensagem, correlation_id, criado_em "
                "FROM notificacoes WHERE pedido_id = ? ORDER BY criado_em, rowid",
                (pedido_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "notificacao_id": l[0],
                "tipo_evento": l[1],
                "mensagem": l[2],
                "correlation_id": l[3],
                "criado_em": l[4],
            }
            for l in linhas
        ]

    def aplicacao(self) -> Aplicacao:
        app = Aplicacao(NOME, self.log, self.metricas)

        @app.rota("GET", "/notificacoes/pedido/{pedido_id}")
        def listar(req):
            return 200, {"pedido_id": req.params["pedido_id"], "notificacoes": self.listar_por_pedido(req.params["pedido_id"])}

        @app.rota("GET", "/health")
        def health(req):
            return 200, {"servico": NOME, "status": "ok"}

        @app.rota("GET", "/metrics")
        def metrics(req):
            return 200, self.metricas.retrato()

        return app

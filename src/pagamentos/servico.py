"""Serviço de pagamentos.

Consome PEDIDO_CRIADO, cobra num gateway **simulado** (regras
determinísticas, declaradas) e publica PAGAMENTO_APROVADO ou
PAGAMENTO_RECUSADO via outbox, na mesma transação em que grava o
pagamento.

Também é o dono da compensação da saga: ao consumir
ESTOQUE_INSUFICIENTE de um pedido já pago, estorna o pagamento
(status ESTORNADO, com o instante registrado) e publica
PAGAMENTO_ESTORNADO na mesma transação. O estorno é idempotente:
reentrega do evento não estorna duas vezes, e pagamento recusado
ou pedido desconhecido não geram estorno.

Regras da simulação (fictícias, só para exercitar o fluxo):
- cliente "cliente-bloqueado" → recusado (fraude simulada);
- valor acima de R$ 5.000,00 → recusado (limite simulado);
- demais casos → aprovado.

Idempotência de negócio: um pedido tem no máximo um pagamento
(UNIQUE em pedido_id); reprocessar o evento não cobra duas vezes.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

from comum import correlacao, eventos, outbox
from comum.http_base import Aplicacao, ErroDominio
from comum.log_json import LogJson
from comum.metricas import Metricas

NOME = "pagamentos"
LIMITE_SIMULADO_CENTAVOS = 500_000  # R$ 5.000,00


class ServicoPagamentos:
    def __init__(self, caminho_db: str, barramento, saida_log=None):
        self.caminho_db = caminho_db
        self.barramento = barramento
        self.log = LogJson(NOME, saida_log)
        self.metricas = Metricas(NOME)
        self._criar_tabelas()
        self.relay = outbox.RelayOutbox(self._conectar, barramento, self.log)
        barramento.assinar(NOME, ["PEDIDO_CRIADO", "ESTOQUE_INSUFICIENTE"], self._ao_evento)

    def _conectar(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.caminho_db, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _criar_tabelas(self) -> None:
        conn = self._conectar()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pagamentos (
                    id TEXT PRIMARY KEY,
                    pedido_id TEXT NOT NULL UNIQUE,
                    valor_centavos INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    motivo TEXT,
                    criado_em TEXT NOT NULL,
                    estornado_em TEXT
                )
                """
            )
            # Migração leve: bancos criados antes do estorno ganham a
            # coluna sem perder os pagamentos existentes.
            colunas = {linha[1] for linha in conn.execute("PRAGMA table_info(pagamentos)")}
            if "estornado_em" not in colunas:
                conn.execute("ALTER TABLE pagamentos ADD COLUMN estornado_em TEXT")
            outbox.garantir_tabela(conn)
            conn.commit()
        finally:
            conn.close()

    # ---------- domínio ----------

    @staticmethod
    def _cobrar_simulado(cliente_id: str, valor_centavos: int) -> tuple[bool, str | None]:
        if cliente_id == "cliente-bloqueado":
            return False, "cliente bloqueado (simulação de antifraude)"
        if valor_centavos > LIMITE_SIMULADO_CENTAVOS:
            return False, "valor acima do limite simulado de R$ 5.000,00"
        return True, None

    def _ao_pedido_criado(self, evento: dict) -> None:
        correlacao.definir(evento.get("correlation_id"))
        dados = evento["dados"]
        pedido_id = dados["pedido_id"]
        conn = self._conectar()
        try:
            existente = conn.execute(
                "SELECT id FROM pagamentos WHERE pedido_id = ?", (pedido_id,)
            ).fetchone()
            if existente:
                # Reentrega do mesmo evento: a cobrança já existe.
                self.metricas.incrementar("cobrancas_duplicadas_evitadas_total")
                self.log.aviso("cobrança duplicada evitada", pedido_id=pedido_id)
                return
            aprovado, motivo = self._cobrar_simulado(
                dados["cliente_id"], int(dados["valor_total_centavos"])
            )
            pagamento_id = "pag-" + uuid.uuid4().hex[:12]
            agora = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO pagamentos (id, pedido_id, valor_centavos, status, motivo, criado_em) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    pagamento_id,
                    pedido_id,
                    int(dados["valor_total_centavos"]),
                    "APROVADO" if aprovado else "RECUSADO",
                    motivo,
                    agora,
                ),
            )
            if aprovado:
                saida = eventos.novo_evento(
                    "PAGAMENTO_APROVADO",
                    {
                        "pedido_id": pedido_id,
                        "pagamento_id": pagamento_id,
                        "valor_centavos": int(dados["valor_total_centavos"]),
                        "itens": [
                            {"produto_id": i["produto_id"], "quantidade": int(i["quantidade"])}
                            for i in dados["itens"]
                        ],
                    },
                )
                self.metricas.incrementar("pagamentos_aprovados_total")
            else:
                saida = eventos.novo_evento(
                    "PAGAMENTO_RECUSADO",
                    {"pedido_id": pedido_id, "pagamento_id": pagamento_id, "motivo": motivo},
                )
                self.metricas.incrementar("pagamentos_recusados_total")
            outbox.registrar(conn, saida)
            conn.commit()
        finally:
            conn.close()
        self.metricas.incrementar("eventos_processados_total")
        self.log.info("pagamento processado", pedido_id=pedido_id, aprovado=aprovado)


    def _ao_evento(self, evento: dict) -> None:
        if evento["tipo"] == "PEDIDO_CRIADO":
            self._ao_pedido_criado(evento)
        elif evento["tipo"] == "ESTOQUE_INSUFICIENTE":
            self._ao_estoque_insuficiente(evento)

    def _ao_estoque_insuficiente(self, evento: dict) -> None:
        """Compensação: devolve o valor de um pedido pago sem estoque."""
        correlacao.definir(evento.get("correlation_id"))
        dados = evento["dados"]
        pedido_id = dados["pedido_id"]
        agora = datetime.now(timezone.utc).isoformat()
        conn = self._conectar()
        try:
            # UPDATE condicional: só um pagamento APROVADO vira ESTORNADO,
            # e só uma vez. Reentrega, recusa ou pedido desconhecido caem
            # no rowcount zero, sem efeito e sem evento duplicado.
            cur = conn.execute(
                "UPDATE pagamentos SET status = 'ESTORNADO', estornado_em = ? "
                "WHERE pedido_id = ? AND status = 'APROVADO'",
                (agora, pedido_id),
            )
            if cur.rowcount == 0:
                self.metricas.incrementar("estornos_sem_efeito_total")
                self.log.aviso(
                    "estorno sem efeito: sem pagamento aprovado para o pedido",
                    pedido_id=pedido_id,
                )
                conn.commit()
                return
            linha = conn.execute(
                "SELECT id, valor_centavos FROM pagamentos WHERE pedido_id = ?",
                (pedido_id,),
            ).fetchone()
            saida = eventos.novo_evento(
                "PAGAMENTO_ESTORNADO",
                {
                    "pedido_id": pedido_id,
                    "pagamento_id": linha[0],
                    "valor_centavos": linha[1],
                    "motivo": f"estoque insuficiente: {dados.get('produto_id', '')}",
                },
            )
            outbox.registrar(conn, saida)
            conn.commit()
        finally:
            conn.close()
        self.metricas.incrementar("pagamentos_estornados_total")
        self.metricas.incrementar("eventos_processados_total")
        self.log.info("pagamento estornado", pedido_id=pedido_id)

    def obter_por_pedido(self, pedido_id: str) -> dict:
        conn = self._conectar()
        try:
            linha = conn.execute(
                "SELECT id, pedido_id, valor_centavos, status, motivo, criado_em, estornado_em "
                "FROM pagamentos WHERE pedido_id = ?",
                (pedido_id,),
            ).fetchone()
        finally:
            conn.close()
        if linha is None:
            raise ErroDominio(404, f"pagamento não encontrado para o pedido {pedido_id}", "nao_encontrado")
        pagamento = {
            "pagamento_id": linha[0],
            "pedido_id": linha[1],
            "valor_centavos": linha[2],
            "status": linha[3],
            "criado_em": linha[5],
        }
        if linha[4]:
            pagamento["motivo"] = linha[4]
        if linha[6]:
            pagamento["estornado_em"] = linha[6]
        return pagamento

    def contar_pagamentos(self) -> int:
        conn = self._conectar()
        try:
            return conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0]
        finally:
            conn.close()

    # ---------- HTTP ----------

    def aplicacao(self) -> Aplicacao:
        app = Aplicacao(NOME, self.log, self.metricas)

        @app.rota("GET", "/pagamentos/pedido/{pedido_id}")
        def obter(req):
            return 200, self.obter_por_pedido(req.params["pedido_id"])

        @app.rota("GET", "/health")
        def health(req):
            return 200, {"servico": NOME, "status": "ok"}

        @app.rota("GET", "/metrics")
        def metrics(req):
            return 200, self.metricas.retrato()

        return app

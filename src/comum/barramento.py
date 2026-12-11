"""Barramento de eventos local com fila durável em SQLite.

Semântica de entrega: *at-least-once* (pelo menos uma vez), como nos
brokers reais (Kafka, SQS, RabbitMQ). Consequências assumidas e
tratadas no desenho:

- Um evento pode ser entregue mais de uma vez → consumidores são
  **idempotentes**: cada consumidor registra os ids já processados e
  ignora repetições.
- Um evento pode falhar no processamento → **retries com backoff**
  exponencial até `max_tentativas`.
- Um evento venenoso (sempre falha) não pode travar a fila →
  **dead-letter queue (DLQ)** com o motivo registrado, para inspeção
  humana posterior.

Cada (evento, consumidor) tem sua própria linha de entrega: um
consumidor lento ou quebrado não afeta os outros.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone


class BarramentoEventos:
    def __init__(
        self,
        caminho_db: str,
        max_tentativas: int = 3,
        backoff_base_s: float = 0.05,
        relogio=time.time,
    ):
        self.caminho_db = caminho_db
        self.max_tentativas = max_tentativas
        self.backoff_base_s = backoff_base_s
        self._relogio = relogio
        self._lock = threading.Lock()
        self._consumidores: dict[str, dict] = {}
        self._criar_tabelas()

    # ---------- infraestrutura ----------

    def _conectar(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.caminho_db, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _criar_tabelas(self) -> None:
        conn = self._conectar()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entregas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    evento_id TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    consumidor TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pendente',
                    tentativas INTEGER NOT NULL DEFAULT 0,
                    disponivel_em REAL NOT NULL,
                    ultimo_erro TEXT,
                    criado_em REAL NOT NULL,
                    UNIQUE(evento_id, consumidor)
                );
                CREATE TABLE IF NOT EXISTS processados (
                    evento_id TEXT NOT NULL,
                    consumidor TEXT NOT NULL,
                    processado_em TEXT NOT NULL,
                    PRIMARY KEY (evento_id, consumidor)
                );
                CREATE TABLE IF NOT EXISTS assinaturas (
                    consumidor TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    PRIMARY KEY (consumidor, tipo)
                );
                CREATE TABLE IF NOT EXISTS dlq (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    evento_id TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    consumidor TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    tentativas INTEGER NOT NULL,
                    motivo TEXT NOT NULL,
                    movido_em TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    # ---------- publicação e assinatura ----------

    def assinar(self, consumidor: str, tipos: list[str], tratador) -> None:
        """Registra um consumidor para os tipos de evento informados.

        `tratador(evento)` deve levantar exceção para sinalizar falha
        (dispara retry/DLQ) e retornar normalmente em caso de sucesso.
        """
        with self._lock:
            self._consumidores[consumidor] = {"tipos": set(tipos), "tratador": tratador}
        # A assinatura também é persistida: em execução com um processo
        # por serviço (Docker Compose), quem publica precisa enxergar
        # os consumidores que vivem em outros processos.
        conn = self._conectar()
        try:
            for tipo in tipos:
                conn.execute(
                    "INSERT OR IGNORE INTO assinaturas (consumidor, tipo) VALUES (?, ?)",
                    (consumidor, tipo),
                )
            conn.commit()
        finally:
            conn.close()

    def publicar(self, evento: dict) -> int:
        """Enfileira uma entrega por consumidor interessado. Retorna quantas."""
        conn = self._conectar()
        try:
            interessados = [
                linha[0]
                for linha in conn.execute(
                    "SELECT consumidor FROM assinaturas WHERE tipo = ?",
                    (evento["tipo"],),
                ).fetchall()
            ]
            agora = self._relogio()
            criadas = 0
            for consumidor in interessados:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO entregas "
                    "(evento_id, tipo, consumidor, payload, disponivel_em, criado_em) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        evento["id"],
                        evento["tipo"],
                        consumidor,
                        json.dumps(evento),
                        agora,
                        agora,
                    ),
                )
                criadas += cur.rowcount
            conn.commit()
            return criadas
        finally:
            conn.close()

    # ---------- consumo ----------

    def _ja_processado(self, conn, evento_id: str, consumidor: str) -> bool:
        linha = conn.execute(
            "SELECT 1 FROM processados WHERE evento_id = ? AND consumidor = ?",
            (evento_id, consumidor),
        ).fetchone()
        return linha is not None

    def processar_disponiveis(self) -> dict:
        """Processa todas as entregas vencidas. Retorna um resumo.

        Chamado em loop pelo worker de cada serviço em execução real e
        diretamente pelos testes (determinístico, sem threads dormindo).
        """
        resumo = {"entregues": 0, "duplicados_ignorados": 0, "retentativas": 0, "dlq": 0}
        conn = self._conectar()
        try:
            agora = self._relogio()
            linhas = conn.execute(
                "SELECT id, evento_id, tipo, consumidor, payload, tentativas "
                "FROM entregas WHERE status = 'pendente' AND disponivel_em <= ? "
                "ORDER BY id",
                (agora,),
            ).fetchall()
        finally:
            conn.close()

        for entrega_id, evento_id, tipo, consumidor, payload, tentativas in linhas:
            info = self._consumidores.get(consumidor)
            if info is None:
                continue
            evento = json.loads(payload)
            conn = self._conectar()
            try:
                if self._ja_processado(conn, evento_id, consumidor):
                    conn.execute(
                        "UPDATE entregas SET status = 'entregue' WHERE id = ?",
                        (entrega_id,),
                    )
                    conn.commit()
                    resumo["duplicados_ignorados"] += 1
                    continue
                try:
                    info["tratador"](evento)
                except Exception as e:  # falha do consumidor → retry ou DLQ
                    novas_tentativas = tentativas + 1
                    motivo = f"{type(e).__name__}: {e}"
                    if novas_tentativas >= self.max_tentativas:
                        conn.execute(
                            "INSERT INTO dlq (evento_id, tipo, consumidor, payload, "
                            "tentativas, motivo, movido_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                evento_id,
                                tipo,
                                consumidor,
                                payload,
                                novas_tentativas,
                                motivo,
                                datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                        conn.execute(
                            "UPDATE entregas SET status = 'dlq', tentativas = ?, "
                            "ultimo_erro = ? WHERE id = ?",
                            (novas_tentativas, motivo, entrega_id),
                        )
                        resumo["dlq"] += 1
                    else:
                        espera = self.backoff_base_s * (2 ** (novas_tentativas - 1))
                        conn.execute(
                            "UPDATE entregas SET tentativas = ?, ultimo_erro = ?, "
                            "disponivel_em = ? WHERE id = ?",
                            (novas_tentativas, motivo, self._relogio() + espera, entrega_id),
                        )
                        resumo["retentativas"] += 1
                    conn.commit()
                    continue
                # sucesso: marca processado e entregue na mesma transação
                conn.execute(
                    "INSERT OR IGNORE INTO processados (evento_id, consumidor, processado_em) "
                    "VALUES (?, ?, ?)",
                    (evento_id, consumidor, datetime.now(timezone.utc).isoformat()),
                )
                conn.execute(
                    "UPDATE entregas SET status = 'entregue' WHERE id = ?",
                    (entrega_id,),
                )
                conn.commit()
                resumo["entregues"] += 1
            finally:
                conn.close()
        return resumo

    def reenfileirar(self, evento_id: str, consumidor: str) -> None:
        """Força uma nova entrega de um evento já entregue (simula a
        duplicidade típica de brokers at-least-once). Usado nos testes
        de idempotência."""
        conn = self._conectar()
        try:
            conn.execute(
                "UPDATE entregas SET status = 'pendente', disponivel_em = ? "
                "WHERE evento_id = ? AND consumidor = ?",
                (self._relogio(), evento_id, consumidor),
            )
            conn.commit()
        finally:
            conn.close()

    # ---------- inspeção ----------

    def listar_dlq(self) -> list[dict]:
        conn = self._conectar()
        try:
            linhas = conn.execute(
                "SELECT evento_id, tipo, consumidor, tentativas, motivo, payload "
                "FROM dlq ORDER BY id"
            ).fetchall()
            return [
                {
                    "evento_id": e,
                    "tipo": t,
                    "consumidor": c,
                    "tentativas": n,
                    "motivo": m,
                    "payload": json.loads(p),
                }
                for e, t, c, n, m, p in linhas
            ]
        finally:
            conn.close()

    def pendentes(self) -> int:
        conn = self._conectar()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM entregas WHERE status = 'pendente'"
            ).fetchone()[0]
        finally:
            conn.close()

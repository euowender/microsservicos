"""Outbox transacional.

O problema que ele resolve: gravar o dado de negócio e publicar o
evento são duas operações em sistemas diferentes. Se o processo cai
entre uma e outra, o mundo fica inconsistente (pedido gravado sem
evento, ou evento sem pedido).

A solução: o evento é gravado numa tabela `outbox` **na mesma
transação SQLite** do dado de negócio. Ou os dois commitam, ou nenhum.
Um relay separado lê a outbox e publica no barramento, marcando o que
já saiu. Se o relay cair no meio, ele republica — e os consumidores
idempotentes absorvem a duplicidade.
"""

from __future__ import annotations

import json
import sqlite3

DDL = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    evento_id TEXT NOT NULL UNIQUE,
    tipo TEXT NOT NULL,
    payload TEXT NOT NULL,
    publicado INTEGER NOT NULL DEFAULT 0,
    criado_em TEXT NOT NULL
);
"""


def garantir_tabela(conn: sqlite3.Connection) -> None:
    conn.execute(DDL)


def registrar(conn: sqlite3.Connection, evento: dict) -> None:
    """Grava o evento na outbox usando a conexão/transação do chamador.

    Não faz commit: quem chama decide a transação. É exatamente isso
    que torna a escrita atômica com o dado de negócio.
    """
    conn.execute(
        "INSERT INTO outbox (evento_id, tipo, payload, publicado, criado_em) "
        "VALUES (?, ?, ?, 0, ?)",
        (evento["id"], evento["tipo"], json.dumps(evento), evento["ocorrido_em"]),
    )


class RelayOutbox:
    """Publica no barramento os eventos pendentes da outbox de um serviço."""

    def __init__(self, conexao_factory, barramento, log):
        self._conexao_factory = conexao_factory
        self._barramento = barramento
        self._log = log

    def publicar_pendentes(self) -> int:
        conn = self._conexao_factory()
        try:
            linhas = conn.execute(
                "SELECT id, payload FROM outbox WHERE publicado = 0 ORDER BY id"
            ).fetchall()
            publicados = 0
            for linha_id, payload in linhas:
                evento = json.loads(payload)
                self._barramento.publicar(evento)
                conn.execute(
                    "UPDATE outbox SET publicado = 1 WHERE id = ?", (linha_id,)
                )
                conn.commit()
                publicados += 1
                self._log.info(
                    "evento publicado via outbox",
                    evento_id=evento["id"],
                    tipo=evento["tipo"],
                )
            return publicados
        finally:
            conn.close()

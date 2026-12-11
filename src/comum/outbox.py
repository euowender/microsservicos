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

Proteção contra evento venenoso: um registro que nunca consegue ser
publicado (payload corrompido, evento sem campos obrigatórios,
barramento recusando sempre) não pode travar os eventos seguintes.
O relay isola a falha por evento: conta as tentativas, registra o
motivo em `ultimo_erro` e, ao atingir `max_tentativas`, coloca o
registro em quarentena (`publicado = -1`) para inspeção humana —
o mesmo papel da DLQ no lado do consumo. Falha transitória (o
barramento cai uma vez e volta) é absorvida na tentativa seguinte.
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
    criado_em TEXT NOT NULL,
    tentativas INTEGER NOT NULL DEFAULT 0,
    ultimo_erro TEXT
);
"""

# Estados da coluna `publicado`.
PENDENTE = 0
PUBLICADO = 1
QUARENTENA = -1  # esgotou as tentativas; aguarda inspeção humana


def garantir_tabela(conn: sqlite3.Connection) -> None:
    conn.execute(DDL)
    # Migração leve: bancos criados antes das colunas de tentativas
    # ganham as colunas sem perder os registros existentes.
    colunas = {linha[1] for linha in conn.execute("PRAGMA table_info(outbox)")}
    if "tentativas" not in colunas:
        conn.execute(
            "ALTER TABLE outbox ADD COLUMN tentativas INTEGER NOT NULL DEFAULT 0"
        )
    if "ultimo_erro" not in colunas:
        conn.execute("ALTER TABLE outbox ADD COLUMN ultimo_erro TEXT")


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

    def __init__(self, conexao_factory, barramento, log, max_tentativas: int = 3):
        self._conexao_factory = conexao_factory
        self._barramento = barramento
        self._log = log
        self.max_tentativas = max_tentativas

    def publicar_pendentes(self) -> int:
        conn = self._conexao_factory()
        try:
            linhas = conn.execute(
                "SELECT id, payload, tentativas FROM outbox "
                "WHERE publicado = ? ORDER BY id",
                (PENDENTE,),
            ).fetchall()
            publicados = 0
            for linha_id, payload, tentativas in linhas:
                if self._publicar_um(conn, linha_id, payload, tentativas):
                    publicados += 1
            return publicados
        finally:
            conn.close()

    def _publicar_um(
        self, conn: sqlite3.Connection, linha_id: int, payload: str, tentativas: int
    ) -> bool:
        """Tenta publicar um evento. Falha aqui nunca derruba o lote:
        o erro é registrado no próprio registro e o relay segue para
        o próximo evento."""
        try:
            evento = json.loads(payload)
            self._barramento.publicar(evento)
        except Exception as e:  # payload corrompido ou barramento recusando
            novas_tentativas = tentativas + 1
            motivo = f"{type(e).__name__}: {e}"
            if novas_tentativas >= self.max_tentativas:
                conn.execute(
                    "UPDATE outbox SET publicado = ?, tentativas = ?, "
                    "ultimo_erro = ? WHERE id = ?",
                    (QUARENTENA, novas_tentativas, motivo, linha_id),
                )
                conn.commit()
                self._log.erro(
                    "evento da outbox em quarentena após esgotar tentativas",
                    outbox_id=linha_id,
                    tentativas=novas_tentativas,
                    motivo=motivo,
                )
            else:
                conn.execute(
                    "UPDATE outbox SET tentativas = ?, ultimo_erro = ? WHERE id = ?",
                    (novas_tentativas, motivo, linha_id),
                )
                conn.commit()
                self._log.aviso(
                    "falha ao publicar evento da outbox; nova tentativa no próximo ciclo",
                    outbox_id=linha_id,
                    tentativas=novas_tentativas,
                    motivo=motivo,
                )
            return False
        conn.execute(
            "UPDATE outbox SET publicado = ? WHERE id = ?", (PUBLICADO, linha_id)
        )
        conn.commit()
        self._log.info(
            "evento publicado via outbox",
            evento_id=evento["id"],
            tipo=evento["tipo"],
        )
        return True

    def em_quarentena(self) -> list[dict]:
        """Eventos que esgotaram as tentativas, com o motivo registrado."""
        conn = self._conexao_factory()
        try:
            linhas = conn.execute(
                "SELECT evento_id, tipo, tentativas, ultimo_erro FROM outbox "
                "WHERE publicado = ? ORDER BY id",
                (QUARENTENA,),
            ).fetchall()
            return [
                {
                    "evento_id": evento_id,
                    "tipo": tipo,
                    "tentativas": tentativas,
                    "motivo": motivo,
                }
                for evento_id, tipo, tentativas, motivo in linhas
            ]
        finally:
            conn.close()

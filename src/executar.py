"""Ponto de entrada único: sobe um serviço por processo.

Uso: python -m executar <servico>
Serviços: pedidos, pagamentos, estoque, notificacoes, gateway.

Configuração por variáveis de ambiente:
- PORTA: porta HTTP do serviço;
- DADOS_DIR: pasta dos bancos SQLite (padrão ./dados);
- BARRAMENTO_DB: caminho do SQLite do barramento (padrão DADOS_DIR/barramento.db);
- PEDIDOS_URL, PAGAMENTOS_URL, ESTOQUE_URL, NOTIFICACOES_URL: usadas pelo gateway.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from comum.barramento import BarramentoEventos
from comum.http_base import criar_servidor
from comum.worker import Worker

PORTAS_PADRAO = {
    "pedidos": 8101,
    "pagamentos": 8102,
    "estoque": 8103,
    "notificacoes": 8104,
    "gateway": 8100,
}


def montar(servico: str, dados_dir: str, barramento_db: str, urls: dict | None = None):
    """Monta serviço + worker (sem subir HTTP). Retorna (app, worker, instancias)."""
    Path(dados_dir).mkdir(parents=True, exist_ok=True)
    barramento = BarramentoEventos(barramento_db)
    instancias = {}

    if servico == "gateway":
        from gateway.servico import Gateway

        gw = Gateway(urls or {})
        return gw.aplicacao(), None, {"gateway": gw, "barramento": barramento}

    relays = []
    if servico == "pedidos":
        from pedidos.servico import ServicoPedidos

        instancia = ServicoPedidos(f"{dados_dir}/pedidos.db", barramento)
        relays.append(instancia.relay)
    elif servico == "pagamentos":
        from pagamentos.servico import ServicoPagamentos

        instancia = ServicoPagamentos(f"{dados_dir}/pagamentos.db", barramento)
        relays.append(instancia.relay)
    elif servico == "estoque":
        from estoque.servico import ServicoEstoque

        instancia = ServicoEstoque(f"{dados_dir}/estoque.db", barramento)
        relays.append(instancia.relay)
    elif servico == "notificacoes":
        from notificacoes.servico import ServicoNotificacoes

        instancia = ServicoNotificacoes(f"{dados_dir}/notificacoes.db", barramento)
    else:
        raise ValueError(f"serviço desconhecido: {servico}")

    instancias[servico] = instancia
    instancias["barramento"] = barramento
    worker = Worker(relays, barramento)
    return instancia.aplicacao(), worker, instancias


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in PORTAS_PADRAO:
        print("uso: python -m executar <pedidos|pagamentos|estoque|notificacoes|gateway>")
        raise SystemExit(2)
    servico = sys.argv[1]
    porta = int(os.environ.get("PORTA", PORTAS_PADRAO[servico]))
    dados_dir = os.environ.get("DADOS_DIR", "dados")
    barramento_db = os.environ.get("BARRAMENTO_DB", f"{dados_dir}/barramento.db")
    urls = {
        "pedidos": os.environ.get("PEDIDOS_URL", "http://127.0.0.1:8101"),
        "pagamentos": os.environ.get("PAGAMENTOS_URL", "http://127.0.0.1:8102"),
        "estoque": os.environ.get("ESTOQUE_URL", "http://127.0.0.1:8103"),
        "notificacoes": os.environ.get("NOTIFICACOES_URL", "http://127.0.0.1:8104"),
    }
    app, worker, _ = montar(servico, dados_dir, barramento_db, urls)
    if worker:
        worker.iniciar()
    servidor = criar_servidor(app, porta)
    print(f"[{servico}] ouvindo em http://127.0.0.1:{porta}", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if worker:
            worker.parar()
        servidor.server_close()


if __name__ == "__main__":
    main()

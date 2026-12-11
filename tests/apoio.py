"""Apoio aos testes: monta o sistema completo em processo, com HTTP
real em portas efêmeras e bancos temporários isolados por teste."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "src"))

from comum.barramento import BarramentoEventos
from comum.http_base import servir_em_thread
from comum.worker import Worker
from estoque.servico import ServicoEstoque
from gateway.servico import Gateway
from notificacoes.servico import ServicoNotificacoes
from pagamentos.servico import ServicoPagamentos
from pedidos.servico import ServicoPedidos


class Sistema:
    """Os 5 componentes no ar, falando HTTP de verdade entre si."""

    def __init__(self, max_tentativas: int = 3, backoff_base_s: float = 0.05):
        self._tmp = tempfile.TemporaryDirectory()
        dados = Path(self._tmp.name)
        self.log_saida = io.StringIO()
        self.barramento = BarramentoEventos(
            str(dados / "barramento.db"),
            max_tentativas=max_tentativas,
            backoff_base_s=backoff_base_s,
        )
        self.pedidos = ServicoPedidos(str(dados / "pedidos.db"), self.barramento, self.log_saida)
        self.pagamentos = ServicoPagamentos(str(dados / "pagamentos.db"), self.barramento, self.log_saida)
        self.estoque = ServicoEstoque(str(dados / "estoque.db"), self.barramento, self.log_saida)
        self.notificacoes = ServicoNotificacoes(str(dados / "notificacoes.db"), self.barramento, self.log_saida)
        self.worker = Worker(
            [self.pedidos.relay, self.pagamentos.relay, self.estoque.relay],
            self.barramento,
        )
        self.servidores = {}
        self.urls = {}
        for nome, servico in [
            ("pedidos", self.pedidos),
            ("pagamentos", self.pagamentos),
            ("estoque", self.estoque),
            ("notificacoes", self.notificacoes),
        ]:
            servidor, porta = servir_em_thread(servico.aplicacao())
            self.servidores[nome] = servidor
            self.urls[nome] = f"http://127.0.0.1:{porta}"
        self.gateway = Gateway(self.urls, saida_log=self.log_saida)
        servidor, porta = servir_em_thread(self.gateway.aplicacao())
        self.servidores["gateway"] = servidor
        self.urls["gateway"] = f"http://127.0.0.1:{porta}"

    # ---------- helpers ----------

    def bombear(self) -> dict:
        return self.worker.bombear_ate_esvaziar()

    def http(self, metodo: str, url: str, corpo=None, headers_extra=None):
        dados = json.dumps(corpo).encode() if corpo is not None else None
        headers = {"Content-Type": "application/json"}
        if headers_extra:
            headers.update(headers_extra)
        req = urllib.request.Request(url, data=dados, method=metodo, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}"), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}"), e.headers

    def criar_pedido_http(self, cliente_id="cliente-teste", itens=None, headers_extra=None):
        itens = itens or [
            {"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 4990}
        ]
        return self.http(
            "POST",
            self.urls["gateway"] + "/api/pedidos",
            {"cliente_id": cliente_id, "itens": itens},
            headers_extra,
        )

    def derrubar(self, nome: str) -> None:
        """Simula a queda de um serviço: o processo HTTP some."""
        servidor = self.servidores.pop(nome)
        servidor.shutdown()
        servidor.server_close()

    def fechar(self) -> None:
        for servidor in self.servidores.values():
            servidor.shutdown()
            servidor.server_close()
        self.servidores.clear()
        self._tmp.cleanup()

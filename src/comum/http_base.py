"""Mini-framework HTTP sobre http.server (stdlib).

Rotas declaradas como (método, padrão, função). Padrões aceitam
segmentos {nome}. Toda resposta é JSON, carrega o correlation-id e
passa por métricas e log estruturado. Erros de domínio viram status
HTTP coerentes; exceção inesperada vira 500 com log, nunca derruba o
processo.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import correlacao


class ErroDominio(Exception):
    def __init__(self, status: int, mensagem: str, codigo: str = "erro"):
        super().__init__(mensagem)
        self.status = status
        self.mensagem = mensagem
        self.codigo = codigo


class Requisicao:
    def __init__(self, metodo: str, caminho: str, query: dict, corpo, params: dict):
        self.metodo = metodo
        self.caminho = caminho
        self.query = query
        self.corpo = corpo or {}
        self.params = params


class Aplicacao:
    def __init__(self, servico: str, log, metricas):
        self.servico = servico
        self.log = log
        self.metricas = metricas
        self._rotas: list[tuple[str, re.Pattern, object]] = []

    def rota(self, metodo: str, padrao: str):
        regex = re.compile(
            "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", padrao) + "$"
        )

        def registrar(func):
            self._rotas.append((metodo, regex, func))
            return func

        return registrar

    def despachar(self, req: Requisicao) -> tuple[int, dict]:
        for metodo, regex, func in self._rotas:
            if metodo != req.metodo:
                continue
            m = regex.match(req.caminho)
            if m:
                req.params = m.groupdict()
                return func(req)
        raise ErroDominio(404, f"rota não encontrada: {req.metodo} {req.caminho}", "nao_encontrado")


def criar_servidor(app: Aplicacao, porta: int) -> ThreadingHTTPServer:
    class Manipulador(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silencia o log padrão; usamos JSON
            pass

        def _tratar(self, metodo: str):
            cid = correlacao.extrair(self.headers)
            tamanho = int(self.headers.get("Content-Length") or 0)
            bruto = self.rfile.read(tamanho) if tamanho else b""
            corpo = {}
            if bruto:
                try:
                    corpo = json.loads(bruto.decode("utf-8"))
                except json.JSONDecodeError:
                    return self._responder(400, {"erro": "JSON inválido", "codigo": "json_invalido"}, cid)
            analisado = urlparse(self.path)
            req = Requisicao(
                metodo,
                analisado.path,
                {k: v[0] for k, v in parse_qs(analisado.query).items()},
                corpo,
                {},
            )
            app.metricas.incrementar("http_requisicoes_total")
            try:
                status, resposta = app.despachar(req)
            except ErroDominio as e:
                status, resposta = e.status, {"erro": e.mensagem, "codigo": e.codigo}
                app.metricas.incrementar("http_erros_dominio_total")
            except Exception as e:  # nunca derruba o processo
                status, resposta = 500, {"erro": "erro interno", "codigo": "interno"}
                app.metricas.incrementar("http_erros_internos_total")
                app.log.erro("exceção não tratada", excecao=f"{type(e).__name__}: {e}", caminho=req.caminho)
            app.log.info(
                "requisição atendida",
                metodo=metodo,
                caminho=req.caminho,
                status=status,
            )
            self._responder(status, resposta, cid)

        def _responder(self, status: int, corpo: dict, cid: str):
            dados = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header(correlacao.HEADER, cid)
            self.send_header("Content-Length", str(len(dados)))
            self.end_headers()
            self.wfile.write(dados)

        def do_GET(self):
            self._tratar("GET")

        def do_POST(self):
            self._tratar("POST")

    servidor = ThreadingHTTPServer(("127.0.0.1", porta), Manipulador)
    servidor.daemon_threads = True
    return servidor


def servir_em_thread(app: Aplicacao, porta: int = 0):
    """Sobe o servidor numa thread. Retorna (servidor, porta_real)."""
    servidor = criar_servidor(app, porta)
    thread = threading.Thread(
        target=lambda: servidor.serve_forever(poll_interval=0.02), daemon=True
    )
    thread.start()
    return servidor, servidor.server_address[1]

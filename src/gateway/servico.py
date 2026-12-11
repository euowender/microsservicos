"""API gateway.

Único ponto de entrada para clientes. Responsabilidades:
- Encaminhar criação e consulta de pedidos ao serviço de pedidos.
- Agregar o status completo de um pedido (pedido + pagamento +
  reserva de estoque) com **degradação graciosa**: se um serviço cai,
  a resposta continua útil, marca `parcial: true` e lista quem está
  indisponível — em vez de um 500 que não diz nada.
- Chamar cada serviço com timeout e circuit breaker próprios
  (ClienteHttp), propagando o correlation-id.
- Servir a pasta web/ na raiz quando ela existir (o frontend é
  construído separadamente; aqui só o encaixe).
"""

from __future__ import annotations

from pathlib import Path

from comum.cliente_http import ClienteHttp, ErroHttp, ErroServicoIndisponivel
from comum.http_base import Aplicacao, ErroDominio
from comum.log_json import LogJson
from comum.metricas import Metricas

NOME = "gateway"
PASTA_WEB = Path(__file__).resolve().parents[2] / "web"


class Gateway:
    def __init__(self, urls: dict[str, str], timeout_s: float = 2.0, saida_log=None):
        self.log = LogJson(NOME, saida_log)
        self.metricas = Metricas(NOME)
        self.clientes = {
            nome: ClienteHttp(nome, url, timeout_s=timeout_s)
            for nome, url in urls.items()
        }

    # ---------- agregação com degradação graciosa ----------

    def status_pedido(self, pedido_id: str) -> dict:
        resultado: dict = {"pedido_id": pedido_id, "parcial": False, "indisponiveis": []}

        # Pedido é a fonte principal: sem ele, não há o que agregar.
        try:
            resultado["pedido"] = self.clientes["pedidos"].get(f"/pedidos/{pedido_id}")
        except ErroHttp as e:
            raise ErroDominio(e.status, e.corpo.get("erro", "erro no serviço de pedidos"), e.corpo.get("codigo", "erro"))
        except ErroServicoIndisponivel:
            resultado["parcial"] = True
            resultado["indisponiveis"].append("pedidos")
            self.metricas.incrementar("respostas_parciais_total")
            return resultado

        try:
            resultado["pagamento"] = self.clientes["pagamentos"].get(
                f"/pagamentos/pedido/{pedido_id}"
            )
        except ErroHttp as e:
            if e.status != 404:  # 404 = ainda não processado, não é falha
                resultado["parcial"] = True
                resultado["indisponiveis"].append("pagamentos")
        except ErroServicoIndisponivel:
            resultado["parcial"] = True
            resultado["indisponiveis"].append("pagamentos")

        try:
            resultado["estoque"] = self.clientes["estoque"].get(
                f"/estoque/reserva/pedido/{pedido_id}"
            )
        except ErroHttp as e:
            if e.status != 404:
                resultado["parcial"] = True
                resultado["indisponiveis"].append("estoque")
        except ErroServicoIndisponivel:
            resultado["parcial"] = True
            resultado["indisponiveis"].append("estoque")

        if resultado["parcial"]:
            self.metricas.incrementar("respostas_parciais_total")
            self.log.aviso(
                "status agregado parcial",
                pedido_id=pedido_id,
                indisponiveis=resultado["indisponiveis"],
            )
        return resultado

    def saude(self) -> dict:
        detalhes = {}
        degradado = False
        for nome, cliente in self.clientes.items():
            try:
                cliente.get("/health")
                detalhes[nome] = "ok"
            except (ErroServicoIndisponivel, ErroHttp):
                detalhes[nome] = "indisponivel"
                degradado = True
        return {
            "servico": NOME,
            "status": "degradado" if degradado else "ok",
            "detalhes": detalhes,
        }

    # ---------- HTTP ----------

    def aplicacao(self) -> Aplicacao:
        app = Aplicacao(NOME, self.log, self.metricas)

        @app.rota("POST", "/api/pedidos")
        def criar(req):
            try:
                pedido = self.clientes["pedidos"].post("/pedidos", req.corpo)
            except ErroHttp as e:
                raise ErroDominio(e.status, e.corpo.get("erro", "erro"), e.corpo.get("codigo", "erro"))
            except ErroServicoIndisponivel:
                raise ErroDominio(503, "serviço de pedidos indisponível no momento", "indisponivel")
            return 201, pedido

        @app.rota("GET", "/api/pedidos/{pedido_id}")
        def obter(req):
            try:
                return 200, self.clientes["pedidos"].get(f"/pedidos/{req.params['pedido_id']}")
            except ErroHttp as e:
                raise ErroDominio(e.status, e.corpo.get("erro", "erro"), e.corpo.get("codigo", "erro"))
            except ErroServicoIndisponivel:
                raise ErroDominio(503, "serviço de pedidos indisponível no momento", "indisponivel")

        @app.rota("GET", "/api/pedidos/{pedido_id}/status")
        def status(req):
            return 200, self.status_pedido(req.params["pedido_id"])

        @app.rota("GET", "/api/notificacoes/pedido/{pedido_id}")
        def notificacoes(req):
            try:
                return 200, self.clientes["notificacoes"].get(
                    f"/notificacoes/pedido/{req.params['pedido_id']}"
                )
            except ErroServicoIndisponivel:
                raise ErroDominio(503, "serviço de notificações indisponível no momento", "indisponivel")

        @app.rota("GET", "/health")
        def health(req):
            return 200, self.saude()

        @app.rota("GET", "/metrics")
        def metrics(req):
            retrato = self.metricas.retrato()
            retrato["circuitos"] = {
                nome: c.circuito.retrato() for nome, c in self.clientes.items()
            }
            return 200, retrato

        @app.rota("GET", "/")
        def raiz(req):
            indice = PASTA_WEB / "index.html"
            if indice.exists():
                return 200, {"servico": NOME, "frontend": "web/index.html presente; sirva via /web no servidor de arquivos"}
            return 200, {
                "servico": NOME,
                "descricao": "API gateway do sistema de pedidos (dados simulados)",
                "rotas": [
                    "POST /api/pedidos",
                    "GET /api/pedidos/{id}",
                    "GET /api/pedidos/{id}/status",
                    "GET /api/notificacoes/pedido/{id}",
                    "GET /health",
                    "GET /metrics",
                ],
            }

        return app

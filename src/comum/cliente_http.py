"""Cliente HTTP entre serviços: timeout obrigatório, correlation-id
propagado e circuit breaker por destino.

Toda chamada entre serviços passa por aqui — timeout e disjuntor não
são opcionais. Erros de rede viram `ErroServicoIndisponivel`, que o
chamador trata com degradação graciosa em vez de propagar 500.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import correlacao
from .circuito import CircuitBreaker, CircuitoAberto


class ErroServicoIndisponivel(Exception):
    def __init__(self, destino: str, motivo: str):
        super().__init__(f"serviço '{destino}' indisponível: {motivo}")
        self.destino = destino
        self.motivo = motivo


class ErroHttp(Exception):
    def __init__(self, status: int, corpo: dict):
        super().__init__(f"HTTP {status}: {corpo}")
        self.status = status
        self.corpo = corpo


class ClienteHttp:
    def __init__(
        self,
        nome_destino: str,
        base_url: str,
        timeout_s: float = 2.0,
        circuito: CircuitBreaker | None = None,
    ):
        self.nome_destino = nome_destino
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.circuito = circuito or CircuitBreaker(nome_destino)

    def _requisitar(self, metodo: str, caminho: str, corpo=None) -> dict:
        dados = None
        headers = {"Accept": "application/json", correlacao.HEADER: correlacao.atual()}
        if corpo is not None:
            dados = json.dumps(corpo).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + caminho, data=dados, headers=headers, method=metodo
        )

        def chamar():
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as e:
                corpo_resp = {}
                try:
                    corpo_resp = json.loads(e.read().decode("utf-8") or "{}")
                except Exception:
                    pass
                if e.code >= 500:
                    raise ErroServicoIndisponivel(
                        self.nome_destino, f"HTTP {e.code}"
                    ) from e
                raise ErroHttp(e.code, corpo_resp) from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                raise ErroServicoIndisponivel(self.nome_destino, str(e)) from e

        # Erros 4xx são respostas válidas do serviço (ex.: 404 "ainda
        # não existe"), não falha da dependência: não podem contar
        # para o circuit breaker. Só transporte e 5xx contam.
        resultado_4xx: dict = {}

        def chamar_contando_so_falhas():
            try:
                return chamar()
            except ErroHttp as e:
                resultado_4xx["erro"] = e
                return {}

        try:
            resposta = self.circuito.executar(chamar_contando_so_falhas)
        except CircuitoAberto as e:
            raise ErroServicoIndisponivel(self.nome_destino, str(e)) from e
        if "erro" in resultado_4xx:
            raise resultado_4xx["erro"]
        return resposta

    def get(self, caminho: str) -> dict:
        return self._requisitar("GET", caminho)

    def post(self, caminho: str, corpo: dict) -> dict:
        return self._requisitar("POST", caminho, corpo)

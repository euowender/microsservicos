"""Testes de contrato: o formato combinado é lei.

Inclui a prova de detecção de quebra: payloads propositalmente
quebrados (campo obrigatório removido, tipo trocado, enum violado,
campo inventado) DEVEM ser rejeitados pelo validador. Se um serviço
mudar o formato sem versionar, estes testes quebram.
"""

import copy
import json
import unittest

from apoio import Sistema
from comum import contratos, eventos
from comum.contratos import ErroContrato


def evento_pedido_criado_valido() -> dict:
    return {
        "id": "a" * 32,
        "tipo": "PEDIDO_CRIADO",
        "versao": 1,
        "ocorrido_em": "2026-12-10T21:00:00+00:00",
        "correlation_id": "cid-teste",
        "dados": {
            "pedido_id": "ped-123",
            "cliente_id": "cliente-1",
            "itens": [
                {"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 4990}
            ],
            "valor_total_centavos": 9980,
        },
    }


class TestContratosValidos(unittest.TestCase):
    def test_evento_bem_formado_passa(self):
        contratos.validar_evento(evento_pedido_criado_valido())

    def test_todos_os_eventos_do_fluxo_tem_contrato(self):
        for tipo in [
            "PEDIDO_CRIADO",
            "PAGAMENTO_APROVADO",
            "PAGAMENTO_RECUSADO",
            "ESTOQUE_RESERVADO",
            "ESTOQUE_INSUFICIENTE",
            "PAGAMENTO_ESTORNADO",
        ]:
            schema = contratos.carregar_contrato("evento-" + tipo.lower().replace("_", "-"))
            self.assertEqual(schema["properties"]["tipo"]["enum"], [tipo])

    def test_evento_real_produzido_pelo_servico_de_pedidos_respeita_o_contrato(self):
        sistema = Sistema()
        try:
            sistema.pedidos.criar_pedido(
                "cliente-contrato",
                [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
            )
            conn = sistema.pedidos._conectar()
            try:
                payload = conn.execute("SELECT payload FROM outbox").fetchone()[0]
            finally:
                conn.close()
            contratos.validar_evento(json.loads(payload))
        finally:
            sistema.fechar()

    def test_resposta_da_api_de_pedido_respeita_o_contrato(self):
        sistema = Sistema()
        try:
            pedido = sistema.pedidos.criar_pedido(
                "cliente-contrato",
                [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 1000}],
            )
            contratos.validar(pedido, contratos.carregar_contrato("api-pedido"))
        finally:
            sistema.fechar()

    def test_health_respeita_o_contrato_em_todos_os_servicos(self):
        sistema = Sistema()
        try:
            schema = contratos.carregar_contrato("api-health")
            for nome in ["pedidos", "pagamentos", "estoque", "notificacoes", "gateway"]:
                _, corpo, _ = sistema.http("GET", sistema.urls[nome] + "/health")
                contratos.validar(corpo, schema)
        finally:
            sistema.fechar()

    def test_status_agregado_do_gateway_respeita_o_contrato(self):
        sistema = Sistema()
        try:
            _, pedido, _ = sistema.criar_pedido_http()
            sistema.bombear()
            _, agregado, _ = sistema.http(
                "GET", sistema.urls["gateway"] + f"/api/pedidos/{pedido['pedido_id']}/status"
            )
            contratos.validar(agregado, contratos.carregar_contrato("api-status-pedido-gateway"))
        finally:
            sistema.fechar()


class TestQuebraDeContrato(unittest.TestCase):
    """A prova: se um serviço mudar o formato sem avisar, o validador pega."""

    def test_campo_obrigatorio_removido_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        del quebrado["dados"]["valor_total_centavos"]  # serviço "esqueceu" o campo
        with self.assertRaises(ErroContrato) as ctx:
            contratos.validar_evento(quebrado)
        self.assertTrue(
            any("valor_total_centavos" in p for p in ctx.exception.problemas),
            ctx.exception.problemas,
        )

    def test_campo_renomeado_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        quebrado["dados"]["valorTotal"] = quebrado["dados"].pop("valor_total_centavos")
        with self.assertRaises(ErroContrato):
            contratos.validar_evento(quebrado)

    def test_tipo_trocado_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        quebrado["dados"]["valor_total_centavos"] = "99,80"  # virou texto
        with self.assertRaises(ErroContrato) as ctx:
            contratos.validar_evento(quebrado)
        self.assertTrue(any("integer" in p for p in ctx.exception.problemas))

    def test_valor_negativo_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        quebrado["dados"]["valor_total_centavos"] = -100
        with self.assertRaises(ErroContrato):
            contratos.validar_evento(quebrado)

    def test_enum_violado_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        quebrado["versao"] = 2  # versão futura sem contrato publicado
        with self.assertRaises(ErroContrato):
            contratos.validar_evento(quebrado)

    def test_campo_inventado_e_rejeitado(self):
        quebrado = evento_pedido_criado_valido()
        quebrado["dados"]["desconto"] = 10  # campo fora do contrato v1
        with self.assertRaises(ErroContrato) as ctx:
            contratos.validar_evento(quebrado)
        self.assertTrue(any("desconto" in p for p in ctx.exception.problemas))

    def test_evento_sem_tipo_e_rejeitado(self):
        with self.assertRaises(ErroContrato):
            contratos.validar_evento({"dados": {}})

    def test_envelope_gerado_pela_fabrica_e_valido(self):
        evento = eventos.novo_evento(
            "ESTOQUE_RESERVADO", {"pedido_id": "ped-1", "reserva_id": "res-1"}
        )
        contratos.validar_evento(evento)


if __name__ == "__main__":
    unittest.main()

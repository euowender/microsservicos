"""Smoke test HTTP real contra o gateway (serviços no ar).

Exercita o fluxo completo: cria um pedido, aguarda a confirmação
(pagamento aprovado + estoque reservado), confere o status agregado,
as notificações e a propagação do correlation-id. Também exercita um
pedido recusado (cliente bloqueado, simulação).

Uso: python3 scripts/smoke_test.py [url_do_gateway]
Sai com código 0 se tudo passar; 1 caso contrário.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request

GATEWAY = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8100"
CID = "smoke-test-0001"


def chamar(metodo: str, caminho: str, corpo=None):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(
        GATEWAY + caminho,
        data=dados,
        method=metodo,
        headers={"Content-Type": "application/json", "X-Correlation-Id": CID},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode()), resp.headers.get("X-Correlation-Id")


def aguardar_status(pedido_id: str, esperado: str, tentativas: int = 60) -> dict:
    for _ in range(tentativas):
        _, status, _ = chamar("GET", f"/api/pedidos/{pedido_id}/status")
        if status.get("pedido", {}).get("status") == esperado:
            return status
        time.sleep(0.25)
    raise AssertionError(f"pedido {pedido_id} não chegou a {esperado}: {status}")


def main() -> int:
    falhas = []

    def checar(nome: str, condicao: bool, detalhe: str = ""):
        print(f"{'OK  ' if condicao else 'FALHOU'} {nome} {detalhe}")
        if not condicao:
            falhas.append(nome)

    status_http, saude, _ = chamar("GET", "/health")
    checar("gateway /health responde", status_http == 200 and saude["status"] == "ok", str(saude.get("detalhes")))

    # Fluxo feliz: pedido aprovado e confirmado.
    status_http, pedido, cid_resp = chamar(
        "POST",
        "/api/pedidos",
        {
            "cliente_id": "cliente-smoke",
            "itens": [
                {"produto_id": "camiseta-azul", "quantidade": 2, "preco_unitario_centavos": 4990},
                {"produto_id": "caneca-ceramica", "quantidade": 1, "preco_unitario_centavos": 3490},
            ],
        },
    )
    checar("criação de pedido retorna 201", status_http == 201, f"status={status_http}")
    checar("valor total calculado no servidor", pedido["valor_total_centavos"] == 2 * 4990 + 3490)
    checar("correlation-id propagado na resposta", cid_resp == CID, f"cid={cid_resp}")
    pedido_id = pedido["pedido_id"]

    agregado = aguardar_status(pedido_id, "CONFIRMADO")
    checar("pedido confirmado (pagamento + estoque)", True)
    checar("status agregado completo (não parcial)", agregado["parcial"] is False and not agregado["indisponiveis"])
    checar("pagamento aprovado no agregado", agregado["pagamento"]["status"] == "APROVADO")
    checar("reserva de estoque no agregado", "reserva_id" in agregado["estoque"])

    _, notifs, _ = chamar("GET", f"/api/notificacoes/pedido/{pedido_id}")
    tipos = [n["tipo_evento"] for n in notifs["notificacoes"]]
    checar(
        "notificações do fluxo completo",
        tipos == ["PEDIDO_CRIADO", "PAGAMENTO_APROVADO", "ESTOQUE_RESERVADO"],
        str(tipos),
    )
    checar(
        "correlation-id igual em todas as notificações",
        all(n["correlation_id"] == CID for n in notifs["notificacoes"]),
    )

    # Fluxo de recusa: cliente bloqueado (simulação de antifraude).
    _, pedido2, _ = chamar(
        "POST",
        "/api/pedidos",
        {
            "cliente_id": "cliente-bloqueado",
            "itens": [{"produto_id": "livro-algoritmos", "quantidade": 1, "preco_unitario_centavos": 8990}],
        },
    )
    agregado2 = aguardar_status(pedido2["pedido_id"], "CANCELADO")
    checar("pagamento recusado cancela o pedido", agregado2["pagamento"]["status"] == "RECUSADO")
    checar("motivo do cancelamento registrado", "pagamento recusado" in agregado2["pedido"].get("motivo_cancelamento", ""))

    print()
    if falhas:
        print(f"SMOKE TEST FALHOU: {len(falhas)} verificação(ões): {falhas}")
        return 1
    print("SMOKE TEST PASSOU: fluxo completo via HTTP real")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

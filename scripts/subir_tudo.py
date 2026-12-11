"""Sobe todos os serviços localmente, sem Docker.

Cada serviço roda no seu próprio processo (como no Compose), nas
portas 8100-8104, com bancos em ./dados. Ctrl+C encerra tudo.

Uso: python3 scripts/subir_tudo.py
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
SRC = RAIZ / "src"
SERVICOS = ["pedidos", "pagamentos", "estoque", "notificacoes", "gateway"]


def esperar_saude(porta: int, tentativas: int = 50) -> bool:
    for _ in range(tentativas):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{porta}/health", timeout=1) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def main() -> None:
    dados = RAIZ / "dados"
    dados.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["DADOS_DIR"] = str(dados)
    env["BARRAMENTO_DB"] = str(dados / "barramento.db")
    env["PYTHONPATH"] = str(SRC)

    processos = []
    try:
        for servico in SERVICOS:
            p = subprocess.Popen(
                [sys.executable, "-m", "executar", servico],
                cwd=SRC,
                env=env,
            )
            processos.append(p)
            print(f"subindo {servico} (pid {p.pid})...")
        for servico, porta in [("pedidos", 8101), ("pagamentos", 8102), ("estoque", 8103), ("notificacoes", 8104), ("gateway", 8100)]:
            ok = esperar_saude(porta)
            print(f"  {servico}: {'ok' if ok else 'NÃO RESPONDEU'} (http://127.0.0.1:{porta})")
        print("\nGateway em http://127.0.0.1:8100 — Ctrl+C para encerrar.")
        # Se um serviço cair, os outros continuam no ar (é a tese do
        # projeto): apenas avisamos. Só o Ctrl+C encerra tudo.
        nomes = dict(zip(processos, SERVICOS))
        avisados = set()
        while True:
            for p in processos:
                if p.poll() is not None and p.pid not in avisados:
                    avisados.add(p.pid)
                    print(f"AVISO: {nomes[p]} caiu (código {p.returncode}); os demais seguem no ar.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nencerrando...")
    finally:
        for p in processos:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in processos:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()

"""Worker de fundo: relay da outbox + processamento do barramento.

Em execução real roda em thread com pausa curta. Nos testes, a mesma
lógica é chamada de forma síncrona via `bombear_ate_esvaziar`, o que
torna os testes determinísticos (sem sleeps nem flakiness).
"""

from __future__ import annotations

import threading
import time


class Worker:
    def __init__(self, relays: list, barramento, intervalo_s: float = 0.05):
        self._relays = relays
        self._barramento = barramento
        self._intervalo_s = intervalo_s
        self._parar = threading.Event()
        self._thread: threading.Thread | None = None

    def ciclo(self) -> dict:
        publicados = sum(r.publicar_pendentes() for r in self._relays)
        resumo = self._barramento.processar_disponiveis()
        resumo["publicados"] = publicados
        return resumo

    def bombear_ate_esvaziar(self, max_ciclos: int = 50) -> dict:
        """Repete ciclos até não haver outbox pendente nem entrega pendente
        vencida. Retorna os totais acumulados."""
        totais = {"publicados": 0, "entregues": 0, "duplicados_ignorados": 0, "retentativas": 0, "dlq": 0}
        for _ in range(max_ciclos):
            resumo = self.ciclo()
            for chave in totais:
                totais[chave] += resumo.get(chave, 0)
            if resumo["publicados"] == 0 and resumo["entregues"] == 0 and resumo["retentativas"] == 0:
                break
            if resumo["retentativas"]:
                time.sleep(0.06)  # aguarda o backoff mínimo dos testes
        return totais

    def iniciar(self) -> None:
        def laco():
            while not self._parar.is_set():
                try:
                    self.ciclo()
                except Exception:
                    pass  # o próximo ciclo tenta de novo; erros já logados nas camadas
                self._parar.wait(self._intervalo_s)

        self._thread = threading.Thread(target=laco, daemon=True)
        self._thread.start()

    def parar(self) -> None:
        self._parar.set()
        if self._thread:
            self._thread.join(timeout=2)

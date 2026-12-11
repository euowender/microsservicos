# ADR 0005 — Circuit breaker, timeouts e degradação graciosa

**Status:** aceita

## Contexto

Num sistema monolítico, uma parte lenta ou caída derruba o todo: requisições penduram, threads esgotam, e o usuário recebe um erro genérico. É exatamente o problema que motivou este projeto.

## Decisão

- **Timeout obrigatório** em toda chamada entre serviços (2s no gateway): ninguém espera para sempre.
- **Circuit breaker por destino** com três estados (fechado/aberto/meio-aberto): após 3 falhas seguidas, as chamadas são recusadas imediatamente por 5s; depois, uma chamada de prova decide se fecha ou reabre. Transições provadas por teste com relógio injetável.
- **Degradação graciosa no gateway:** o status agregado de um pedido responde `200` com `parcial: true` e a lista de serviços indisponíveis quando um deles cai — a informação que existe continua útil. Só a operação que depende diretamente do serviço caído (criar pedido sem o serviço de pedidos) retorna `503` com código claro.

## Consequências

- Falha parcial vira resposta parcial, não colapso; o serviço caído ganha fôlego para se recuperar sem ser martelado.
- O estado dos circuitos é observável em `GET /metrics` do gateway.

# ADR 0002 — Outbox transacional para publicar eventos

**Status:** aceita

## Contexto

Gravar o pedido no banco e publicar o evento `PEDIDO_CRIADO` são operações em sistemas diferentes. Publicar direto após o `INSERT` cria duas janelas de inconsistência: processo cai depois de gravar e antes de publicar (pedido órfão, nunca cobrado), ou publica e a transação falha (evento de um pedido que não existe).

## Decisão

Cada serviço grava o evento numa tabela `outbox` **na mesma transação** do dado de negócio. Um relay lê a outbox e publica no barramento, marcando o que já saiu. O teste `test_evento_nao_commitado_e_invisivel_para_o_relay` prova que, sem commit, o relay não enxerga evento algum; o teste de rollback prova que dado e evento somem juntos.

## Consequências

- Consistência garantida entre banco e eventos, sem transação distribuída (2PC).
- A publicação vira *at-least-once*: se o relay cair após publicar e antes de marcar, republica. Isso exige consumidores idempotentes (ADR 0003).
- Latência de publicação = intervalo do relay (milissegundos aqui; em produção, CDC/Debezium ou relay com polling curto).

# ADR 0003 — Consumidores idempotentes

**Status:** aceita

## Contexto

A entrega do barramento é *at-least-once* (como Kafka, SQS e RabbitMQ): o mesmo evento pode chegar duas vezes. Sem proteção, um `PEDIDO_CRIADO` reentregue cobraria o cliente duas vezes e baixaria o estoque duas vezes.

## Decisão

Idempotência em duas camadas:

1. **Barramento:** cada consumidor registra os ids de eventos já processados (`processados`); uma reentrega é reconhecida e descartada sem chamar o tratador.
2. **Domínio:** cada serviço também protege o efeito de negócio (pagamento único por pedido via `UNIQUE`, reserva única por pedido, notificação única por evento). Mesmo que um evento novo com o mesmo significado chegue, o efeito não duplica.

## Consequências

- Reentregas são seguras; retries podem ser agressivos sem medo.
- Custo: uma escrita extra por evento processado e a disciplina de desenhar cada tratador pensando em repetição — que é exatamente a disciplina que sistemas reais exigem.

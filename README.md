# microsservicos — sistema de pedidos que não quebra inteiro

> Todos os dados deste projeto são **fictícios e simulados** (clientes, produtos, pagamentos). Nada aqui processa dinheiro real.

## O problema real

Uma loja cresce e o sistema de pedidos vira um bloco único: pedidos, pagamentos, estoque e notificações moram no mesmo processo. Aí o serviço de e-mail trava numa campanha, a fila de notificações entope — e **ninguém consegue comprar**, porque o processo inteiro está ocupado ou caiu junto.

Este projeto reconstrói esse sistema como serviços independentes, com uma tese simples: **se as notificações caem, pedidos e pagamentos continuam**. Cada serviço tem seu próprio banco, se comunica por eventos com contrato versionado e falha de forma isolada, com degradação graciosa em vez de colapso.

## Arquitetura

```mermaid
flowchart LR
    Cliente -->|HTTP| GW[API Gateway<br/>timeout + circuit breaker<br/>degradação graciosa]
    GW --> P[Pedidos<br/>:8101]
    GW --> PG[Pagamentos<br/>:8102]
    GW --> E[Estoque<br/>:8103]
    GW --> N[Notificações<br/>:8104]

    P -.->|PEDIDO_CRIADO| BUS[(Barramento de eventos<br/>fila durável SQLite<br/>at-least-once)]
    BUS -.-> PG
    PG -.->|PAGAMENTO_APROVADO / RECUSADO| BUS
    BUS -.-> E
    BUS -.-> P
    E -.->|ESTOQUE_RESERVADO / INSUFICIENTE| BUS
    BUS -.-> N
```

**Fluxo de um pedido:** o gateway recebe `POST /api/pedidos` → pedidos grava o pedido e o evento `PEDIDO_CRIADO` na mesma transação (outbox) → pagamentos cobra (gateway simulado) e publica o resultado → estoque reserva os itens (tudo ou nada) → pedidos confirma ou cancela → notificações registra cada passo. Se o estoque falta depois do pagamento aprovado, pagamentos executa a compensação da saga: estorna o valor uma única vez e publica `PAGAMENTO_ESTORNADO`, que notificações confirma ao cliente. O status agregado em `GET /api/pedidos/{id}/status` junta as três visões e, se um serviço estiver fora, responde parcial marcando o que falta.

### Padrões implementados (cada um provado por teste)

| Padrão | Onde | Prova |
|---|---|---|
| Outbox transacional | `src/comum/outbox.py` | `test_evento_nao_commitado_e_invisivel_para_o_relay` |
| Relay da outbox à prova de evento venenoso | `src/comum/outbox.py` + `src/comum/worker.py` | `test_veneno_nao_bloqueia_evento_valido_seguinte`, `test_veneno_vai_para_quarentena_ao_esgotar_tentativas` |
| Compensação de saga (estorno) | `src/pagamentos/servico.py` | `tests/test_estorno.py` (estorno único, recusa não estorna, migração de banco antigo) |
| Consumidores idempotentes | `src/comum/barramento.py` + regras de domínio | `test_idempotencia_reentrega_nao_duplica_efeito`, `test_reentrega_do_evento_nao_cobra_duas_vezes` |
| Retries com backoff + DLQ com motivo | `src/comum/barramento.py` | `test_evento_venenoso_vai_para_dlq_com_motivo` |
| Circuit breaker (3 estados) | `src/comum/circuito.py` | `tests/test_circuito.py` (relógio injetável) |
| Degradação graciosa | `src/gateway/servico.py` | `test_gateway_responde_parcial_quando_estoque_cai` |
| Contratos versionados | `contracts/v1/` + `src/comum/contratos.py` | `TestQuebraDeContrato` (quebra proposital é detectada) |
| Correlation-id ponta a ponta | `src/comum/correlacao.py` | `test_correlation_id_atravessa_todos_os_servicos` |
| Logs JSON + `/health` + `/metrics` | todos os serviços | `test_logs_sao_json_estruturado`, `test_health_e_metrics_de_todos_os_servicos` |

Decisões registradas em [`docs/adr/`](docs/adr/): stack, outbox, idempotência, contratos, circuit breaker.

## Demonstração

Console de operações (demo interativa no navegador, com dados simulados): **https://euowender.github.io/microsservicos/**

Na demo você envia um pedido e acompanha a jornada pelos cinco serviços, derruba qualquer serviço e vê a proteção abrir e o pedido parar com diagnóstico, recupera o serviço e reenvia o evento da fila de erros até o pedido concluir. O código da demo fica em `web/` e roda sem backend: a simulação acontece no navegador, enquanto o sistema real (serviços, barramento, outbox, contratos) é provado pelos testes.

A identidade visual do console segue a direção "Turno Claro": canvas claro frio com tinta azul-marinho, um único azul de ação e o trilho de eventos escuro como terminal; verde, âmbar e vermelho aparecem só para estado real, sempre com ícone e rótulo. A tipografia usa Inter Tight nos títulos, Inter no texto e JetBrains Mono nos dados técnicos, com números tabulares.

## Como rodar

Requer apenas Python 3.10+ (sem nenhuma dependência externa).

**Local, sem Docker** (um processo por serviço, portas 8100–8104):

```bash
python3 scripts/subir_tudo.py
```

**Smoke test** (fluxo completo via HTTP real, com os serviços no ar):

```bash
python3 scripts/smoke_test.py
```

**Docker Compose:**

```bash
docker compose up --build
```

**Testes** (82 testes, todos verdes):

```bash
python3 -m unittest discover -s tests -v
```

## API (via gateway, porta 8100)

| Rota | Descrição |
|---|---|
| `POST /api/pedidos` | Cria pedido: `{"cliente_id": "...", "itens": [{"produto_id": "camiseta-azul", "quantidade": 1, "preco_unitario_centavos": 4990}]}` |
| `GET /api/pedidos/{id}` | Consulta o pedido |
| `GET /api/pedidos/{id}/status` | Status agregado (pedido + pagamento + estoque), parcial se algo cair |
| `GET /api/notificacoes/pedido/{id}` | Notificações registradas do pedido |
| `GET /health` | Saúde do gateway e de cada serviço |
| `GET /metrics` | Contadores e estado dos circuit breakers |

Valores monetários sempre em **centavos inteiros** — dinheiro nunca é float. O catálogo simulado tem `camiseta-azul`, `caneca-ceramica`, `livro-algoritmos` e `teclado-mecanico`. Para ver uma recusa, use o cliente fictício `cliente-bloqueado` (antifraude simulado) ou um total acima de R$ 5.000,00 (limite simulado).

## Limites declarados

- **Dados 100% simulados:** catálogo, clientes e o "gateway de pagamento" são fictícios, com regras determinísticas documentadas no código.
- **O barramento é um SQLite compartilhado**, stand-in local de um broker real (Kafka/RabbitMQ/SQS). A semântica implementada (at-least-once, retries, DLQ, idempotência) é a mesma que um broker exigiria, mas não há particionamento, replicação nem throughput de broker.
- **Sem autenticação/autorização** e sem TLS: é um sistema de estudo de arquitetura, não um serviço exposto.
- **Estorno simulado, como o resto:** a compensação muda o status para `ESTORNADO`, registra o instante e avisa o cliente, mas nenhum dinheiro real se move, porque o gateway de pagamento é fictício.
- **Persistência SQLite por serviço** (WAL): suficiente para o escopo; concorrência alta pediria Postgres por serviço.

## O que eu faria diferente em produção

- **Broker real** (Kafka ou SQS) no lugar do SQLite compartilhado, com schema registry e checagem automática de compatibilidade de contratos no CI.
- **Postgres por serviço** com o relay da outbox via CDC (Debezium) em vez de polling.
- **Framework HTTP maduro** (FastAPI) com validação e OpenAPI gerados a partir dos mesmos contratos.
- **Observabilidade completa:** métricas em formato Prometheus, tracing distribuído (OpenTelemetry) a partir do correlation-id que já propaga, alertas sobre a DLQ (evento venenoso é incidente, não silêncio).
- **Saga com compensações completas:** o estorno por falta de estoque já existe; faltam expiração de reserva e compensação para cancelamento pelo cliente.
- **Deploy independente por serviço** (pipelines separados, rollout canário), em vez de subir tudo junto — que é justamente o ponto de ter serviços separados.
- **Testes de carga e chaos** (derrubar serviços sob tráfego) além dos testes de falha determinísticos que já existem.

## Estrutura

```
src/comum/        infraestrutura transversal (outbox, barramento, circuito, contratos, logs)
src/pedidos/      serviço de pedidos
src/pagamentos/   serviço de pagamentos (gateway simulado)
src/estoque/      serviço de estoque
src/notificacoes/ consumidor leve de eventos
src/gateway/      API gateway com degradação graciosa
contracts/v1/     contratos de eventos e APIs (versionados)
docs/adr/         decisões de arquitetura
tests/            suíte unittest (unitários, contrato, integração, falha)
scripts/          subir_tudo.py, smoke_test.py
web/              console de operações (demo estática do GitHub Pages)
ci/ci.yml         GitHub Actions pronto para colar em .github/workflows/
```

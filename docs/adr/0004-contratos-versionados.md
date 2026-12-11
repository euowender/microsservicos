# ADR 0004 — Contratos de eventos e API versionados

**Status:** aceita

## Contexto

Serviços independentes só são independentes se o formato de comunicação for estável. Se pagamentos renomear `valor_centavos` para `valorTotal` sem avisar, o estoque quebra em produção — e ninguém percebe até o cliente reclamar.

## Decisão

- Contratos em `contracts/v1/` (JSON Schema simplificado, validador próprio sem dependência externa): um por tipo de evento e um por resposta de API pública.
- Todo evento carrega `versao`; mudança incompatível exige `v2` convivendo com `v1` até os consumidores migrarem.
- Testes de contrato validam os payloads **reais** produzidos pelos serviços e provam a detecção de quebra: campo removido, renomeado, com tipo trocado ou inventado é rejeitado (`tests/test_contratos.py::TestQuebraDeContrato`).

## Consequências

- Quebra de formato vira falha de CI, não incidente.
- Custo: disciplina de versionar e manter schemas; em produção, um schema registry (Confluent/Apicurio) com checagem de compatibilidade automática.

# ADR 0001 — Stack: Python com biblioteca padrão, sem dependências externas

**Status:** aceita

## Contexto

O projeto precisa rodar e ser testado de forma confiável neste ambiente (Python 3.12, sem pytest/sklearn/pandas disponíveis) e ser reproduzível por qualquer pessoa que clone o repositório, sem etapa de instalação frágil.

## Decisão

Usar apenas a biblioteca padrão do Python: `http.server` como base HTTP (com um mini-framework próprio de rotas), `sqlite3` como persistência e fila, `unittest` como framework de testes, `urllib` como cliente HTTP entre serviços.

## Consequências

- Zero `pip install`: clonar e rodar. A suíte inteira executa em qualquer Python 3.10+.
- O foco do projeto fica nos padrões distribuídos (outbox, idempotência, circuit breaker, contratos), não em framework.
- Custo assumido: o mini-framework HTTP é propositalmente pequeno (rotas, JSON, erros). Em produção, um framework maduro (FastAPI/Flask) daria validação, OpenAPI e middleware prontos — ver "o que eu faria diferente em produção" no README.

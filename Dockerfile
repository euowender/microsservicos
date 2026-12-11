# Imagem única parametrizada: um serviço por container.
# Build: docker build --build-arg SERVICO=pedidos -t microsservicos-pedidos .
FROM python:3.12-slim

ARG SERVICO=pedidos
ENV SERVICO=${SERVICO} \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    DADOS_DIR=/dados \
    BARRAMENTO_DB=/barramento/barramento.db

WORKDIR /app
COPY src/ ./src/
COPY contracts/ ./contracts/

RUN mkdir -p /dados /barramento && useradd --create-home app && chown -R app /dados /barramento /app
USER app

# A porta real vem da variável PORTA (definida no compose por serviço).
EXPOSE 8100
HEALTHCHECK --interval=5s --timeout=2s --retries=5 \
    CMD python3 -c "import urllib.request,os; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORTA','8100')}/health\", timeout=1)"

CMD ["sh", "-c", "python3 -m executar $SERVICO"]

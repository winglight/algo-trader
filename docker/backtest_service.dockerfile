# syntax=docker/dockerfile:1
FROM ghcr.io/winglight/algo-trader/algo-trader-base:latest

WORKDIR /app

COPY src ./src
COPY config ./config
COPY scripts ./scripts
COPY ./_env_shared.py ./

COPY docker/cleanup_source.py ./cleanup_source.py
RUN python ./cleanup_source.py

COPY docker/replace_localhost.sh ./
RUN chmod +x ./replace_localhost.sh && ./replace_localhost.sh

COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PYTHONPATH=/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data

RUN chmod +x ./scripts/maintenance/generate_backtest_openapi.py

EXPOSE 8108

CMD ["uvicorn", "backtest_service.application:create_app", "--host", "0.0.0.0", "--port", "8108", "--factory"]

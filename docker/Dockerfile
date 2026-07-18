ARG BASE_IMAGE=ghcr.io/winglight/algo-trader/algo-trader-base:latest
FROM ${BASE_IMAGE}

# Set working directory
WORKDIR /app

COPY packages/ati-shared-sdk ./packages/ati-shared-sdk

# Copy only required source code
COPY src/__init__.py ./src/__init__.py
COPY src/config.py ./src/config.py
COPY src/server ./src/server
COPY src/market_data ./src/market_data
COPY src/strategy ./src/strategy
COPY src/strategies ./src/strategies

# Copy only required configuration
COPY config/scanner_metadata_fallback.json ./config/

# Create necessary directories
# RUN mkdir -p /app/config

# Cleanup source and disable docs inside container
COPY docker/cleanup_source.py ./cleanup_source.py
RUN python ./cleanup_source.py

RUN mkdir -p ./config
COPY .env.example ./.env.example
COPY config/*.env.example ./config/
COPY docker/replace_localhost.sh ./replace_localhost.sh
RUN chmod +x ./replace_localhost.sh && ./replace_localhost.sh /app

# Copy and setup entrypoint script
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Copy backend runner script used by compose command
COPY scripts/run/backend.sh ./scripts/run/backend.sh
RUN chmod +x ./scripts/run/backend.sh

# Copy shared env helpers used by config modules
COPY scripts/env/_env_shared.py ./scripts/env/_env_shared.py
COPY tools/strategy_watchdog.py ./tools/strategy_watchdog.py
COPY tools/service_watchdog.py ./tools/service_watchdog.py
COPY tools/service_scheduler.py ./tools/service_scheduler.py
COPY scripts/maintenance/purge_old_studio_runs.py ./scripts/maintenance/purge_old_studio_runs.py
COPY scripts/maintenance/cleanup_old_logs.sh ./scripts/maintenance/cleanup_old_logs.sh
RUN chmod +x ./scripts/maintenance/purge_old_studio_runs.py ./scripts/maintenance/cleanup_old_logs.sh

# Set environment variables
ENV PYTHONPATH=/app/packages/ati-shared-sdk/src:/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data \
    APP_ENV=production

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "src.server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

ARG BASE_IMAGE=ghcr.io/winglight/algo-trader/algo-trader-base:latest
FROM ${BASE_IMAGE}

ARG APP_VERSION="0.1.0"

# Set working directory
WORKDIR /app

COPY --from=ati_shared_sdk . ./packages/ati-shared-sdk
COPY packages/broker-sdk ./packages/broker-sdk

# Copy only required source code
COPY src/__init__.py ./src/__init__.py
COPY src/ib_log_filter.py ./src/ib_log_filter.py
COPY src/config.py ./src/config.py
COPY src/indicator_library ./src/indicator_library
COPY src/server ./src/server
# Compatibility contracts for existing Python strategy plugins; no service implementation.
COPY src/strategy/__init__.py src/strategy/base.py src/strategy/exit.py src/strategy/types.py src/strategy/schedule.py src/strategy/runtime.py src/strategy/code_validation.py src/strategy/discovery.py src/strategy/validation_worker.py ./src/strategy/
COPY src/strategies ./src/strategies

# Copy only required configuration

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
COPY scripts/maintenance/cleanup_old_logs.sh ./scripts/maintenance/cleanup_old_logs.sh
RUN chmod +x ./scripts/maintenance/cleanup_old_logs.sh

# Set environment variables
ENV PYTHONPATH=/app/packages/ati-shared-sdk/src:/app/packages/broker-sdk/src:/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data \
    APP_ENV=production \
    APP_VERSION=${APP_VERSION}

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "src.server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

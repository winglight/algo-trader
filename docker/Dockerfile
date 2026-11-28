ARG BASE_IMAGE=ghcr.io/winglight/algo-trader/algo-trader-base:latest
FROM ${BASE_IMAGE}

# ATI project code; bundled components retain their own licenses.
LABEL org.opencontainers.image.licenses="LicenseRef-ATI-Source-Available-1.0"
COPY LICENSE LICENSE.zh-CN.md LICENSE-EXCEPTIONS.md /usr/share/licenses/ati/

# Set working directory
WORKDIR /app

COPY --from=ati_shared_sdk . ./packages/ati-shared-sdk
COPY packages/broker-sdk ./packages/broker-sdk
COPY requirements-options.lock /tmp/requirements-options.lock
# Install declared SDK dependencies under the existing Options release lock.
ARG TARGETARCH
RUN --mount=type=cache,id=ati-pip-${TARGETARCH},target=/root/.cache/pip,sharing=locked \
    python -c "from pathlib import Path; import re; Path('/tmp/options-runtime-constraints.txt').write_text('\\n'.join(re.findall(r'^[A-Za-z0-9_.-]+==[^ \\n\\\\]+', Path('/tmp/requirements-options.lock').read_text(), re.M)))" \
    && python -m pip install --no-build-isolation --index-url https://pypi.org/simple \
        --constraint /tmp/options-runtime-constraints.txt ./packages/broker-sdk ./packages/ati-shared-sdk

# Copy only required source code
COPY src/__init__.py ./src/__init__.py
COPY src/position_exit_level_contract.py ./src/position_exit_level_contract.py
COPY src/copilot_conditional_events.py ./src/copilot_conditional_events.py
COPY src/copilot_notifications.py ./src/copilot_notifications.py
COPY src/config.py ./src/config.py
COPY src/ai_provider ./src/ai_provider
COPY src/agent_sessions ./src/agent_sessions
COPY src/indicator_library ./src/indicator_library
COPY src/server ./src/server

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
COPY scripts/run/mcp ./scripts/run/mcp
RUN chmod +x ./scripts/run/backend.sh

# Copy shared env helpers used by config modules
COPY scripts/env/_env_shared.py ./scripts/env/_env_shared.py
COPY tools/ib_account_mode.py ./tools/ib_account_mode.py
COPY tools/service_scheduler.py ./tools/service_scheduler.py
COPY scripts/run/cleanup_old_logs.sh ./scripts/run/cleanup_old_logs.sh
RUN chmod +x ./scripts/run/cleanup_old_logs.sh

# Set environment variables
ARG APP_VERSION="0.1.0"
ENV PYTHONPATH=/app/packages/ati-shared-sdk/src:/app/packages/broker-sdk/src:/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data \
    APP_ENV=production \
    APP_VERSION=${APP_VERSION}

EXPOSE 8000
RUN python -c "from src.server.application import create_app"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "src.server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

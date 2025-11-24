# syntax=docker/dockerfile:1
FROM ghcr.io/winglight/algo-trader/algo-trader-base:latest

# Set working directory
WORKDIR /app

# Copy only required source code
COPY src/__init__.py ./src/__init__.py
COPY src/config.py ./src/config.py
COPY src/server ./src/server
COPY src/shared ./src/shared
COPY src/common ./src/common
COPY src/app_logging ./src/app_logging
COPY src/data_layer ./src/data_layer
COPY src/database ./src/database
COPY src/parquet_io ./src/parquet_io
COPY src/redis_client ./src/redis_client
COPY src/queue_manager ./src/queue_manager
COPY src/market_data ./src/market_data
COPY src/orders ./src/orders
COPY src/strategy ./src/strategy
COPY src/strategies ./src/strategies
COPY src/risk ./src/risk
COPY src/ai ./src/ai
COPY src/ai_model_ops ./src/ai_model_ops
COPY src/ib ./src/ib
COPY src/dom ./src/dom

# Copy only required configuration
COPY config/scanner_metadata_fallback.json ./config/

# Create necessary directories
# RUN mkdir -p /app/config

# Cleanup source and disable docs inside container
COPY docker/cleanup_source.py ./cleanup_source.py
RUN python ./cleanup_source.py

# Provide base environment example for entrypoint to bootstrap
COPY .env* /app/
RUN if [ -f "/app/.env.example" ] && [ ! -f "/app/.env" ]; then cp /app/.env.example /app/.env; fi

# Copy localhost replacement script and execute it
COPY docker/replace_localhost.sh ./
RUN chmod +x ./replace_localhost.sh && ./replace_localhost.sh

# Copy and setup entrypoint script
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Copy backend runner script used by compose command
COPY scripts/backend.sh ./scripts/backend.sh
RUN chmod +x ./scripts/backend.sh

# Copy shared env helpers used by config modules
COPY scripts/_env_shared.py ./scripts/_env_shared.py
COPY scripts/pubsub_channels.py ./scripts/pubsub_channels.py

# Set environment variables
ENV PYTHONPATH=/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data \
    APP_ENV=production

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

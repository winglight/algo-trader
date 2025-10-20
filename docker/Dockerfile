# syntax=docker/dockerfile:1
FROM ghcr.io/winglight/algo-trader/algo-trader-base:latest

# Set working directory
WORKDIR /app

# Copy common source code and configuration
COPY src ./src
COPY config ./config
COPY scripts ./scripts
COPY .env ./

# Create necessary directories
RUN mkdir -p /app/config

# Copy localhost replacement script and execute it
COPY docker/replace_localhost.sh ./
RUN chmod +x ./replace_localhost.sh && ./replace_localhost.sh

# Copy and setup entrypoint script
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Set environment variables
ENV PYTHONPATH=/app/src \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data \
    APP_ENV=production

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

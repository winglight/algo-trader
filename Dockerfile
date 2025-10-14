# syntax=docker/dockerfile:1
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY docs ./docs
COPY demo ./demo
COPY .env.example ./

# Ensure a default .env is available without overwriting a user-provided one
RUN if [ -f ".env.example" ] && [ ! -f ".env" ]; then cp .env.example .env; fi

ENV PYTHONPATH=/app/src \
    APP_ENV=production \
    LOG_DIR=/app/logs \
    DATA_DIR=/app/data

RUN mkdir -p /app/logs /app/data

EXPOSE 8000

CMD ["uvicorn", "server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

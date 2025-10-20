# syntax=docker/dockerfile:1
FROM ghcr.io/winglight/algo-trader/algo-trader-base:latest

# Set additional environment variables for main backend service
ENV APP_ENV=production

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "server.application:create_app", "--host", "0.0.0.0", "--port", "8000", "--factory"]

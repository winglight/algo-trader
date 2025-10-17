#!/bin/bash
set -e

# Check if .env file exists in the project root, if not copy from .env.example
if [ ! -f "/app/.env" ]; then
    if [ -f "/app/.env.example" ]; then
        echo "Creating .env file from .env.example..."
        cp /app/.env.example /app/.env
    else
        echo "Warning: No .env.example file found"
    fi
else
    echo "Using existing .env file"
fi

# Export environment variables from .env file if it exists
if [ -f "/app/.env" ]; then
    echo "Loading environment variables from .env file..."
    export $(grep -v '^#' /app/.env | xargs)
fi

# Execute the main command
exec "$@"
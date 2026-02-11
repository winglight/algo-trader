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

load_env_file() {
    local env_path="$1"
    [ -z "$env_path" ] && return 0
    [ ! -f "$env_path" ] && return 0
    local line key value trimmed
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        trimmed="${line#"${line%%[![:space:]]*}"}"
        trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
        [ -z "$trimmed" ] && continue
        case "$trimmed" in
            \#*) continue ;;
        esac
        if [ "${trimmed#export }" != "$trimmed" ]; then
            trimmed="${trimmed#export }"
        fi
        if [ "${trimmed#*=}" = "$trimmed" ]; then
            continue
        fi
        key="${trimmed%%=*}"
        value="${trimmed#*=}"
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ "$value" != \"* && "$value" != \'* ]]; then
            value="${value%%\ #*}"
        fi
        if [[ "$value" == \"*\" && "$value" == *\" ]]; then
            if [ "${#value}" -ge 2 ]; then
                value="${value:1:${#value}-2}"
            else
                value=""
            fi
        elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
            if [ "${#value}" -ge 2 ]; then
                value="${value:1:${#value}-2}"
            else
                value=""
            fi
        fi
        if [ -n "$key" ]; then
            if [ -z "${!key+x}" ]; then
                export "$key=$value"
            fi
        fi
    done <"$env_path"
}

if [ -f "/app/.env" ]; then
    echo "Loading environment variables from .env file..."
    load_env_file "/app/.env"
fi

# Execute the main command
exec "$@"

#!/bin/sh
set -eu

companion_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -z "${COVE_PMV_TOKEN:-}" ]; then
    config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/cove-pmv-maker"
    token_file="$config_dir/token"
    (
        umask 077
        mkdir -p "$config_dir"
        if [ ! -s "$token_file" ]; then
            python3 -c 'import secrets; print(secrets.token_hex(32))' > "$token_file"
        fi
    )
    COVE_PMV_TOKEN=$(cat "$token_file")
    export COVE_PMV_TOKEN
    printf 'Companion token file: %s\n' "$token_file"
fi

python="${PMV_PYTHON:-$companion_dir/.venv/bin/python}"
if [ ! -x "$python" ] && [ -z "${PMV_PYTHON:-}" ]; then
    python=python3
fi
printf 'Companion listening at %s:8765 by default\n' "${COVE_PMV_HOST:-127.0.0.1}"
exec "$python" "$companion_dir/server.py" "$@"

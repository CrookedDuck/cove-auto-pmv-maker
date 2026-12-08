#!/bin/sh
set -eu

companion_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if ! command -v uv >/dev/null 2>&1; then
    printf '%s\n' 'Install uv and make it available on PATH to start the companion.' >&2
    exit 1
fi

if [ -z "${COVE_PMV_TOKEN:-}" ]; then
    config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/cove-pmv-maker"
    token_file="$config_dir/token"
    (
        umask 077
        mkdir -p "$config_dir"
        if [ ! -s "$token_file" ]; then
            od -v -An -N32 -tx1 /dev/urandom | tr -d '[:space:]' > "$token_file"
        fi
    )
    COVE_PMV_TOKEN=$(cat "$token_file")
    export COVE_PMV_TOKEN
    printf 'Companion token file: %s\n' "$token_file"
fi

python_spec="${PMV_PYTHON:-${UV_PYTHON:->=3.11}}"
printf 'Companion listening at %s:8765 by default\n' "${COVE_PMV_HOST:-127.0.0.1}"
exec uv run --no-project --isolated --python "$python_spec" \
    --with-requirements "$companion_dir/requirements.txt" python "$companion_dir/server.py" "$@"

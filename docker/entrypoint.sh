#!/bin/sh
set -eu
AGENTFORGE_RUNTIME_ID=$(cat /proc/sys/kernel/random/uuid)
export AGENTFORGE_RUNTIME_ID
printf '%s\n' "$AGENTFORGE_RUNTIME_ID" > "${AGENTFORGE_RUNTIME_ID_FILE:-/tmp/af-runtime-id}"
for directory in "${AGENTFORGE_REPO_ROOT:-/data/agentforge/repos}" "${AGENTFORGE_HUB:-/data/agentforge/hub}"; do
    if ! mkdir -p "$directory" || [ ! -w "$directory" ]; then
        printf 'AgentForge path must be writable by UID/GID 1000: %s\n' "$directory" >&2
        exit 1
    fi
done
exec "$@"

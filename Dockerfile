FROM scratch AS codex_archives
ADD https://github.com/openai/codex/releases/download/rust-v0.167.0/codex-x86_64-unknown-linux-musl.tar.gz /
ADD https://github.com/openai/codex/releases/download/rust-v0.167.0/codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz /
ADD https://github.com/openai/codex/releases/download/rust-v0.167.0/codex-exec-server-x86_64-unknown-linux-musl.tar.gz /

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates curl gh git ripgrep \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=type=bind,from=codex_archives,target=/tmp/codex-release set -eu; \
    platform=x86_64-unknown-linux-musl; \
    cd /tmp/codex-release; \
    printf '%s  %s\n' \
        9d64836106d5b374e90ee4454c7ebcde7ca7106558bd7e41a34b9f26ebda251a "codex-${platform}.tar.gz" \
        b5074d5dd64643b2c073927e494a588eff31c1f5a27f12c1e2c45f9a6cf07dd4 "codex-code-mode-host-${platform}.tar.gz" \
        b1b372e3db016c039d4143451b1e0b6bdd8aafcb0732b538724ba401a0a7b467 "codex-exec-server-${platform}.tar.gz" \
        | sha256sum --check; \
    for binary in codex codex-code-mode-host codex-exec-server; do \
        tar -xOzf "${binary}-${platform}.tar.gz" "${binary}-${platform}" > "/usr/local/bin/${binary}"; \
        chmod 0755 "/usr/local/bin/${binary}"; \
    done

RUN curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin \
    && rm -rf /root/.cache/antigravity /root/.gemini

WORKDIR /opt/agentforge
COPY pyproject.toml ./
COPY docs/PRD.md ./docs/
COPY src ./src
RUN python -m pip install --no-cache-dir . 'pytest>=8.3.0' 'pytest-asyncio>=0.24.0' 'httpx>=0.27.0' 'ruff>=0.7.0' \
    && useradd --create-home --uid 1000 agentforge \
    && install -d -o agentforge -g agentforge -m 0700 /home/agentforge/.codex \
    && install -d -o agentforge -g agentforge -m 0700 /home/agentforge/.gemini \
    && install -d -o agentforge -g agentforge /workspace /tmp/af-demo

ENV AGENTFORGE_CODEX_BUNDLED=1 \
    AGENTFORGE_HUB=/tmp/af-demo/hub \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER agentforge
# Docker Desktop can present the explicitly mounted workspace as root-owned.
RUN git config --global --add safe.directory /workspace \
    && git config --global --add safe.directory '/workspace/*'
WORKDIR /workspace
EXPOSE 8767
ENTRYPOINT ["sh", "-ec", "export AGENTFORGE_RUNTIME_ID=$(cat /proc/sys/kernel/random/uuid) && test -n \"$AGENTFORGE_RUNTIME_ID\" && exec \"$@\"", "agentforge"]
CMD ["python", "-m", "agentforge.server"]

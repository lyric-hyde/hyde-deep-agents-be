FROM node:20-bookworm-slim AS opencode-build

ARG OPENCODE_AI_VERSION=1.15.5

WORKDIR /opt/opencode
COPY docker/opencode/package.json docker/opencode/package-lock.json ./
RUN chown -R node:node /opt/opencode
USER node
RUN test "$(node -p "require('./package.json').dependencies['opencode-ai']")" = "$OPENCODE_AI_VERSION" \
    && npm ci --omit=dev \
    && npm cache clean --force

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    HYDE_DEEP_AGENT_WORKSPACE_ROOT=/workspace \
    HOME=/home/hyde \
    PATH="/app/.venv/bin:/opt/opencode/node_modules/.bin:${PATH}"

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates git nodejs \
    && pip install --no-cache-dir uv==0.11.15 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY main.py ./
COPY sql ./sql
COPY scripts ./scripts
COPY src ./src
RUN uv sync --frozen --no-dev

COPY --from=opencode-build /opt/opencode /opt/opencode

RUN groupadd --system hyde \
    && useradd --system --gid hyde --create-home --home-dir /home/hyde --shell /usr/sbin/nologin hyde \
    && mkdir -p /app /workspace /home/hyde \
    && chown -R hyde:hyde /workspace /home/hyde

USER hyde

EXPOSE 8080

CMD ["hyde-deep-agent", "serve-api", "--host", "0.0.0.0", "--port", "8080"]

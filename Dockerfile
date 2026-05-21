FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates git nodejs npm \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g opencode-ai || npm install -g opencode

WORKDIR /app
COPY pyproject.toml README.md ./
COPY main.py ./
COPY sql ./sql
COPY scripts ./scripts
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

EXPOSE 8080

CMD ["hyde-deep-agent", "serve-api", "--host", "0.0.0.0", "--port", "8080"]

FROM nvidia/cuda:12.6.3-runtime-ubuntu22.04

ARG KRIG_VERSION=1.8.2

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    KRIG_BIN=/usr/local/bin/krig-miner

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 \
      ca-certificates \
      curl \
      tar \
      gzip \
    && rm -rf /var/lib/apt/lists/*

# Pre-bundle krig-miner binary at image build time (zero startup download latency)
RUN set -eux; \
    mkdir -p /tmp/krig; \
    curl -fsSL "https://github.com/kryptex/krig-miner/releases/download/v${KRIG_VERSION}/krig-miner-${KRIG_VERSION}-linux-x64.tar.gz" -o /tmp/krig.tar.gz; \
    tar -xzf /tmp/krig.tar.gz -C /tmp/krig; \
    BIN_PATH="$(find /tmp/krig -type f -name 'krig-miner*' | head -n 1)"; \
    cp "${BIN_PATH}" "${KRIG_BIN}"; \
    chmod +x "${KRIG_BIN}"; \
    rm -rf /tmp/krig /tmp/krig.tar.gz

WORKDIR /app
COPY entrypoint.py /app/entrypoint.py
RUN chmod +x /app/entrypoint.py

ENTRYPOINT ["python3", "/app/entrypoint.py"]

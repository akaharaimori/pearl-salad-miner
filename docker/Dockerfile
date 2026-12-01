FROM nvidia/cuda:12.6.3-runtime-ubuntu22.04

ARG KRIG_VERSION=1.8.2
ARG SRB_VERSION=3.9.2

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    KRIG_BIN=/usr/local/bin/krig-miner \
    SRB_BIN=/usr/local/bin/SRBMiner-MULTI

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 \
      ca-certificates \
      curl \
      tar \
      gzip \
      libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# 1. Pre-bundle krig-miner (best for Kryptex Pool: 0% dev fee)
RUN set -eux; \
    mkdir -p /tmp/krig; \
    curl -fsSL "https://github.com/kryptex/krig-miner/releases/download/v${KRIG_VERSION}/krig-miner-${KRIG_VERSION}-linux-x64.tar.gz" -o /tmp/krig.tar.gz; \
    tar -xzf /tmp/krig.tar.gz -C /tmp/krig; \
    BIN_PATH="$(find /tmp/krig -type f -name 'krig-miner*' | head -n 1)"; \
    cp "${BIN_PATH}" "${KRIG_BIN}"; \
    chmod +x "${KRIG_BIN}"; \
    rm -rf /tmp/krig /tmp/krig.tar.gz

# 2. Pre-bundle SRBMiner-MULTI (official recommended miner for 2Miners PearlHash)
RUN set -eux; \
    mkdir -p /tmp/srb; \
    SRB_DASH="$(echo "${SRB_VERSION}" | tr '.' '-')"; \
    curl -fsSL "https://github.com/doktor83/SRBMiner-Multi/releases/download/${SRB_VERSION}/SRBMiner-Multi-${SRB_DASH}-Linux.tar.gz" -o /tmp/srb.tar.gz; \
    tar -xzf /tmp/srb.tar.gz -C /tmp/srb; \
    BIN_PATH="$(find /tmp/srb -type f -name 'SRBMiner-MULTI' | head -n 1)"; \
    cp "${BIN_PATH}" "${SRB_BIN}"; \
    chmod +x "${SRB_BIN}"; \
    rm -rf /tmp/srb /tmp/srb.tar.gz

WORKDIR /app
COPY entrypoint.py /app/entrypoint.py
RUN chmod +x /app/entrypoint.py

ENTRYPOINT ["python3", "/app/entrypoint.py"]

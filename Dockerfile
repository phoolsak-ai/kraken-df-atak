FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# openssl is used for legacy RC2/3DES .p12 ATAK Data Package fallback extraction
RUN apt-get update && apt-get install -y --no-install-recommends \
        openssl \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY kraken_df ./kraken_df
COPY config ./config
COPY tools ./tools
COPY pyproject.toml ./

RUN mkdir -p /app/data /app/data/missions /app/data/tiles /app/data/maps /app/certs/tak

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/api/v1/health || exit 1

CMD ["uvicorn", "kraken_df.server.app:app", "--host", "0.0.0.0", "--port", "8080"]

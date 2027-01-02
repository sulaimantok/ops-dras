FROM --platform=$BUILDPLATFORM node:20-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/sulaimantok/ops-dras" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY LICENSE NOTICE THIRD_PARTY_NOTICES ./
COPY third_party_licenses ./third_party_licenses
COPY . .
COPY --from=frontend-builder /app/static/dist /app/app/static/dist

RUN mkdir -p /app/data \
    && rm -rf /app/frontend \
    && chmod +x /app/docker/entrypoint.sh

EXPOSE 8080

ENTRYPOINT ["/app/docker/entrypoint.sh"]

# gthread workers keep concurrent HTTP requests responsive. Long-running
# backup/restore operations execute in the separate persistent queue worker.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", "--worker-class", "gthread", "--timeout", "120", "wsgi:app"]

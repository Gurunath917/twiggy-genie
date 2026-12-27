# Stage 1: Build React + Vite production bundle (same-origin /api)
FROM node:22-alpine AS frontend-build

WORKDIR /build/frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./

ENV VITE_API_BASE_URL=""
RUN npm run build

# Stage 2: Minimal Python 3.12 runtime serving FastAPI, /mcp, SSE chat, and React SPA
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=production \
    API_HOST=0.0.0.0 \
    PORT=8000 \
    FRONTEND_DIST_DIR=/app/frontend_dist \
    RUN_MIGRATIONS_ON_STARTUP=false

RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --home-dir /app --no-create-home appuser

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend/alembic.ini /app/backend/alembic.ini
COPY backend/alembic /app/backend/alembic
COPY backend/app /app/backend/app
COPY scripts/prod_seed.py /app/scripts/prod_seed.py
COPY scripts/start.sh /app/scripts/start.sh
COPY --from=frontend-build /build/frontend/dist /app/frontend_dist

RUN sed -i 's/\r$//' /app/scripts/start.sh \
    && chmod 0755 /app/scripts/start.sh \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=4).read()"

CMD ["/app/scripts/start.sh"]

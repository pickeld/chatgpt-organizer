# syntax=docker/dockerfile:1.7
# ChatGPT Organizer: FastAPI backend + built React frontend in one image.

FROM node:22-alpine AS frontend
WORKDIR /fe
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS backend-build
COPY --from=ghcr.io/astral-sh/uv:0.8.17 /uv /usr/local/bin/uv
WORKDIR /app/backend
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY backend/pyproject.toml ./
COPY backend/organizer ./organizer
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache '.[local-embeddings]'

FROM python:3.12-slim
ARG VERSION=dev
LABEL org.opencontainers.image.source=https://github.com/pickeld/chatgpt-organizer \
      org.opencontainers.image.description="Self-hosted ChatGPT history organizer"
RUN groupadd -g 1000 app && useradd -u 1000 -g app -m -d /home/app app \
    && mkdir -p /data && chown app:app /data
COPY --from=backend-build /opt/venv /opt/venv
COPY --from=frontend /fe/dist /app/frontend/dist
COPY config.yaml /app/config.yaml
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    ORGANIZER_CONFIG=/app/config.yaml \
    ORGANIZER_DATA_DIR=/data \
    ORGANIZER_FRONTEND_DIST=/app/frontend/dist \
    ORGANIZER_VERSION=${VERSION} \
    HF_HOME=/data/models
WORKDIR /app
USER app
EXPOSE 8000
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "organizer.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--workers", "1"]

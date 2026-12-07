# Build deterministic local Tailwind CSS; no CDN or Node runtime in the final image.
FROM node:20-alpine AS ui-build
WORKDIR /src
RUN npm install -g pnpm@9.15.9
COPY package.json pnpm-lock.yaml tailwind.config.cjs ./
RUN pnpm install --frozen-lockfile
COPY app/templates ./app/templates
COPY app/static ./app/static
RUN pnpm build:css

FROM python:3.11-slim
ARG VCS_REF=unknown
LABEL org.opencontainers.image.title="CNMuse" \
      org.opencontainers.image.description="CNMuse 影视订阅、资源审核与媒体库对账工作台" \
      org.opencontainers.image.source="https://github.com/violin321/CNMuse" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.revision="${VCS_REF}"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=ui-build /src/app/static/app.css /app/app/static/app.css
ENV DATA_DIR=/app/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
# This process must stay a single worker. Running jobs are failed on restart,
# never replayed without an explicit review of the remote side effect.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).close()" || exit 1
CMD ["python", "run.py", "web", "--host", "0.0.0.0", "--port", "8000"]

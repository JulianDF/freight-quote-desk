# Quote desk server. Demo mode by default (no keys needed); see docker-compose.yml and .env.example.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY pyproject.toml ./
COPY quote_desk ./quote_desk
COPY brand ./brand
COPY demo ./demo
# Editable install: the app finds brand/ and demo/ next to the package
RUN pip install -e ".[postgres,anthropic,openai]" \
    && useradd --create-home --uid 10001 desk \
    && mkdir -p /app/var /app/data /app/cache \
    && chown -R desk:desk /app/var /app/data /app/cache
USER desk

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
CMD ["uvicorn", "quote_desk.app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

# Quote desk server. Demo mode by default (no keys needed); see docker-compose.yml and .env.example.
#
# Base image: a tag, so security patches arrive with each rebuild. To pin it byte for byte, resolve the
# digest yourself (`docker buildx imagetools inspect python:3.12-slim`) and write
# `FROM python:3.12-slim@sha256:<digest>`; refresh it on a schedule (Dependabot's docker ecosystem can).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# Layer 1: third-party dependencies, from pyproject.toml and the pinned versions in constraints.txt. Only these
# files are copied first, so a code change does not reinstall them. The dependency list is read from
# pyproject.toml (extras included), so the two cannot drift. constraints.txt does not cover psycopg (the
# "postgres" extra), which resolves to the newest 3.x.
COPY pyproject.toml constraints.txt ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; \
print(*p['dependencies'], *(d for e in ('postgres', 'anthropic', 'openai') for d in p['optional-dependencies'][e]), sep='\n')" \
      > /tmp/requirements.txt \
    && pip install -c constraints.txt -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# Layer 2: the code. Editable install (no dependencies left to fetch): the app finds brand/ and demo/ next
# to the package. README.md and LICENSE are read by the build (readme and license in pyproject.toml).
COPY README.md LICENSE ./
COPY quote_desk ./quote_desk
COPY brand ./brand
COPY demo ./demo
RUN pip install --no-deps -c constraints.txt -e . \
    && useradd --create-home --uid 10001 desk \
    && mkdir -p /app/var /app/data /app/cache \
    && chown -R desk:desk /app/var /app/data /app/cache
USER desk

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
# --proxy-headers makes uvicorn trust X-Forwarded-* only from the addresses in FORWARDED_ALLOW_IPS (read by
# uvicorn itself; default 127.0.0.1). Behind a reverse proxy, set it to the proxy's address (or network)
# in the container environment, e.g. FORWARDED_ALLOW_IPS=172.18.0.2; "*" trusts every peer and is only
# safe when the port is reachable from the proxy alone.
CMD ["uvicorn", "quote_desk.app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

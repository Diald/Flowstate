FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY backend/requirements-prod.lock ./requirements-prod.lock
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements-prod.lock \
    && groupadd --system --gid 10001 workflow \
    && useradd --system --uid 10001 --gid workflow --home-dir /nonexistent --shell /usr/sbin/nologin workflow \
    && mkdir /data \
    && chown workflow:workflow /data

COPY backend/app ./app
COPY backend/scripts ./scripts
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2)" || exit 1
CMD ["python", "-m", "app"]

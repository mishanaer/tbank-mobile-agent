FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 1001 appuser

WORKDIR /app
COPY pyproject.toml README.md LICENSE login_cli.py ./
COPY ca/ ./ca/
COPY docs/ ./docs/
COPY src/ ./src/
COPY tbank_mobile/ ./tbank_mobile/

RUN python -m pip install --no-cache-dir . \
    && python -c "from src.tls import rebuild_bundle; rebuild_bundle()"

USER appuser
CMD ["tbank-mobile-server"]

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY brief ./brief
# A new named volume copies this ownership, so the non-root user can write the database.
RUN install -d -o 65534 -g 65534 /data

USER 65534:65534
ENV BRIEF_DB=/data/brief.db PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "brief.web:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]

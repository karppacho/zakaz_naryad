FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
COPY --chmod=755 docker-entrypoint.sh /app/docker-entrypoint.sh
RUN pip install --no-cache-dir uv==0.13.6 && uv sync --frozen --no-dev --no-editable \
    && chmod -R a+rX /app/src /app/migrations /app/alembic.ini /app/pyproject.toml /app/uv.lock \
    && useradd --uid 10001 --create-home zakaz \
    && mkdir -p /app/data && chown -R zakaz:zakaz /app/data
ENV PATH="/app/.venv/bin:$PATH"
USER zakaz
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["zakaz", "bot"]

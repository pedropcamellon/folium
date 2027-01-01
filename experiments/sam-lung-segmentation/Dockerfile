FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /bin/uv
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-cache
COPY sam_bench.py sam_server.py ./
# Model weights (Hugging Face + torchxrayvision) are cached under HOME; mount a volume at /cache.
ENV HOME=/cache
ENTRYPOINT ["/app/.venv/bin/python"]
CMD ["sam_bench.py", "run"]

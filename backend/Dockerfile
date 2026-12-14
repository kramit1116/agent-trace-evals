FROM python:3.13-slim
RUN pip install --no-cache-dir uv==0.11.32
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN uv sync --locked --no-dev
ENV PATH="/app/.venv/bin:$PATH"
USER nobody
CMD ["uvicorn", "ate.main:app", "--host", "0.0.0.0", "--port", "4318"]

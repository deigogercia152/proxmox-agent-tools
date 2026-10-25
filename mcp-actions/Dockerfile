FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /bin/uv

WORKDIR /app

COPY pyproject.toml ./
RUN uv pip install --system --no-cache -r pyproject.toml

COPY app ./app

# Unprivileged runtime user; the compose file also mounts the root filesystem read-only.
RUN useradd --system --uid 10001 --no-create-home appuser
USER 10001

EXPOSE 8002

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8002"]

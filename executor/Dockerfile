FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /bin/uv

WORKDIR /app

COPY pyproject.toml ./
RUN uv pip install --system --no-cache -r pyproject.toml

COPY app ./app

# Runtime user; compose overrides it with the vault owner UID/GID so Nextcloud can sync the notes.
RUN useradd --system --uid 10001 --no-create-home appuser
USER 10001

EXPOSE 8001

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8001"]

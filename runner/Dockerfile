FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /bin/uv

# ssh for the targets, git for the IaC repo. Nothing else: no docker CLI, no socket.
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml requirements.yml ./
RUN uv pip install --system --no-cache -r pyproject.toml \
    && ansible-galaxy collection install -r requirements.yml -p /usr/share/ansible/collections

COPY app ./app

# Runtime user; compose overrides it with the vault owner UID/GID so Nextcloud can sync the notes.
RUN useradd --system --uid 10001 --no-create-home appuser
USER 10001

# Read-only root filesystem: Ansible and ssh only write under /tmp (tmpfs).
ENV HOME=/tmp \
    ANSIBLE_LOCAL_TEMP=/tmp/ansible \
    ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections \
    ANSIBLE_HOST_KEY_CHECKING=True

EXPOSE 8001

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8001"]

FROM node:22-bookworm-slim

# Pin a version you have tested, e.g. --build-arg CLAUDE_CODE_VERSION=2.1.0.
ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# Status line (Clawd, session/week limits, cache, context): needs jq. The hooks (doc approval, Read of uploads) need python3 with its standard library (python3-minimal lacks json).
RUN apt-get update && apt-get install -y --no-install-recommends jq python3 && rm -rf /var/lib/apt/lists/*
COPY --chmod=755 statusline.sh /usr/local/bin/claude-statusline

# The permissions are managed settings: root-owned, so the agent cannot loosen them.
COPY .claude/settings.json /etc/claude-code/managed-settings.json

# The workspace is baked into the image: no mount of this repository.
WORKDIR /workspace
COPY CLAUDE.md .mcp.json ./
COPY .claude ./.claude

# The image's unprivileged `node` user; its home is a volume holding the login (~/.claude*).
USER node
ENV HOME=/home/node

CMD ["claude", "remote-control"]

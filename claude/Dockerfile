FROM node:22-bookworm-slim

# Pin a version you have tested, e.g. --build-arg CLAUDE_CODE_VERSION=2.1.0.
ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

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

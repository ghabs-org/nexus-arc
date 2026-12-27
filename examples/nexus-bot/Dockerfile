FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        git \
        curl \
        ca-certificates \
        procps \
        gpg \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        | gpg --dearmor -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update \
    && apt-get install -y --no-install-recommends glab \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 24 + AI CLIs used by Nexus runtime checks. An empty name leaves that CLI out,
# and Node.js too when all are empty. The published image leaves them out: the bot does not need
# them where agents run on the host, and Claude Code comes with no permission to redistribute it.
ARG COPILOT_NPM_PACKAGE="@github/copilot"
ARG CODEX_NPM_PACKAGE="@openai/codex"
ARG CLAUDE_NPM_PACKAGE="@anthropic-ai/claude-code"
RUN set -- ${COPILOT_NPM_PACKAGE} ${CODEX_NPM_PACKAGE} ${CLAUDE_NPM_PACKAGE}; \
    if [ "$#" -gt 0 ]; then \
      curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
      && apt-get install -y --no-install-recommends nodejs \
      && npm install -g "$@" \
      && npm cache clean --force; \
    fi

WORKDIR /app

ARG NEXUS_ARC_EXTRAS="nexus-bot-runtime"
# Voice transcription needs PyTorch. From this index it comes without 4 GB of NVIDIA packages.
# Leave it empty to transcribe on a graphics card.
ARG TORCH_INDEX_URL="https://download.pytorch.org/whl/cpu"

RUN mkdir -p /home/ubuntu \
    && chmod 755 /home/ubuntu

# Install the third-party packages with an empty stand-in for nexus-arc. They take minutes and
# gigabytes, and this way only a change to pyproject.toml repeats that, not a change to the code.
# The stand-in has its own folder, so the real build cannot pick up any of its files.
COPY pyproject.toml /nexus-arc-packages/pyproject.toml
RUN mkdir /nexus-arc-packages/nexus \
    && touch /nexus-arc-packages/nexus/__init__.py /nexus-arc-packages/README.md \
    && PIP_EXTRA_INDEX_URL="${TORCH_INDEX_URL}" \
        pip install --no-cache-dir "/nexus-arc-packages[${NEXUS_ARC_EXTRAS}]" \
    && rm -r /nexus-arc-packages

# Replace the stand-in with nexus-arc from the parent repo.
COPY pyproject.toml README.md /nexus-arc/
COPY nexus /nexus-arc/nexus
RUN pip install --no-cache-dir --no-deps --force-reinstall /nexus-arc

# Install the chat runtime package (console scripts: nexus-telegram-bot, nexus-discord-bot, etc.)
COPY examples/nexus-bot/pyproject.toml /app/pyproject.toml
COPY examples/nexus-bot/src /app/src
RUN pip install --no-cache-dir /app

COPY examples/nexus-bot/config /app/config
COPY examples/nexus-bot/.env.example /app/.env.example

RUN mkdir -p /app/data /app/logs

CMD ["nexus-telegram-bot"]

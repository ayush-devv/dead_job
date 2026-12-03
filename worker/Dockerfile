# SnoozeHire worker image: one container per team member (ADR-0005, ADR-0007, ADR-0011).
#
# It holds that member's headed Chromium (persistent profile, Xvfb), the noVNC sign-in
# view, the pinned Claude Code CLI and the run supervisor. It never holds the database,
# the key-encryption key or another member's anything.
#
# Build from the repository root (CI does this and publishes
# ghcr.io/ayush-devv/snoozehire-worker with an SBOM):
#
#   docker build -f worker/Dockerfile \
#     --build-arg CLAUDE_CODE_VERSION=<exact version> \
#     -t snoozehire-worker:dev .
#
# CLAUDE_CODE_VERSION has no default on purpose: the CLI is always pinned (ADR-0001
# risk: headless token support may change between versions). BASE_IMAGE may be pinned
# by digest (debian:bookworm-slim@sha256:...); Dependabot keeps it current.

ARG BASE_IMAGE=debian:bookworm-slim
FROM ${BASE_IMAGE}

ARG CLAUDE_CODE_VERSION
RUN if [ -z "${CLAUDE_CODE_VERSION}" ]; then \
      echo "error: pass --build-arg CLAUDE_CODE_VERSION=<exact version> (it is pinned)" >&2; \
      exit 1; \
    fi

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    HOME=/home/snoozehire

# Browser, virtual display, VNC + noVNC, a TCP relay for CDP, Node for Claude Code,
# and the system Python for the (standard-library only) supervisor.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates tini \
      chromium fonts-liberation fonts-noto-core fonts-noto-color-emoji \
      xvfb x11vnc novnc websockify socat \
      nodejs npm \
      python3 \
 && rm -rf /var/lib/apt/lists/*

# npm links `claude` to the package's native binary itself (bin/claude.exe, set up by
# its postinstall); current versions ship no JavaScript entry point to link to.
RUN npm install --global --no-fund --no-audit "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force \
 && claude --version

# The run supervisor is one standard-library file from the engine package.
COPY engine/src/snoozehire/server/supervisor.py /opt/snoozehire/supervisor.py
COPY worker/entrypoint.sh /opt/snoozehire/entrypoint.sh
RUN chmod 0755 /opt/snoozehire/entrypoint.sh \
 && useradd --create-home --home-dir /home/snoozehire --uid 10001 --shell /usr/sbin/nologin snoozehire

# compose runs the container as the install owner's uid:gid, so files in the
# member's volume stay readable by the admin's tooling; 10001 is only the default.
USER 10001
WORKDIR /home/snoozehire

# 7070 supervisor, 9222 CDP relay, 6080 noVNC: all bound to the member network only.
EXPOSE 7070 9222 6080

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/snoozehire/entrypoint.sh"]

# SnoozeHire engine image (ADR-0004, ADR-0007, ADR-0011).
#
# The trusted zone: the database, the key-encryption key, the scheduler, the MCP tool
# server, the adapters and the console. It never gets the Docker socket and has no
# browser of its own (it drives each member's worker browser over CDP).
#
# Build from the repository root (CI publishes ghcr.io/ayush-devv/snoozehire-engine
# with an SBOM):
#
#   docker build -f deploy/engine.Dockerfile -t snoozehire-engine:dev .
#
# Dependencies are installed from uv.lock exactly (SEC3); BASE_IMAGE and UV_IMAGE may be
# pinned by digest and are kept current by Dependabot.

ARG BASE_IMAGE=python:3.12-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.9

FROM ${UV_IMAGE} AS uv

# --------------------------------------------------------------------------- build
FROM ${BASE_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY engine/ engine/
# The wheel ships the playbooks (engine/hatch_build.py reads ../skills).
COPY skills/ skills/
# The exact locked versions of the engine's runtime dependencies, then the wheel.
RUN uv export --frozen --no-dev --no-emit-workspace --no-hashes --package snoozehire \
      -o /requirements.txt \
 && uv build --wheel --package snoozehire --out-dir /dist

# --------------------------------------------------------------------------- runtime
FROM ${BASE_IMAGE}
COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1 \
    SNOOZEHIRE_MODE=server \
    SNOOZEHIRE_DATA_DIR=/data \
    SNOOZEHIRE_SKILLS_DIR=/opt/snoozehire/skills
COPY --from=build /requirements.txt /tmp/requirements.txt
COPY --from=build /dist/ /tmp/dist/
RUN uv pip install --system --no-cache -r /tmp/requirements.txt \
 && uv pip install --system --no-cache --no-deps /tmp/dist/*.whl \
 && rm -rf /tmp/requirements.txt /tmp/dist \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin snoozehire \
 && mkdir -p /data /runs /etc/snoozehire \
 && chown 10001 /data /runs
COPY skills/ /opt/snoozehire/skills/

# compose runs it as the install owner's uid:gid; 10001 is only the default.
USER 10001
WORKDIR /data
# The console and the engine MCP tools (member networks)...
EXPOSE 8765 8766
# ...and the WhatsApp webhook, its own app on its own port (ADR-0008).
EXPOSE 8767
# No ENTRYPOINT: compose and `docker compose run` pass the whole `snoozehire ...` argv.
CMD ["snoozehire", "--help"]

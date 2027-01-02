FROM public.ecr.aws/amazonlinux/amazonlinux:2023.12.20261219.0-minimal@sha256:115cd96018a95d1e173735e9f947986b0fe2bd6015e4e3f6e9dea9130f303c65 AS runtime
RUN dnf install -y --setopt=install_weak_deps=0 python3.12 \
    && dnf clean all

FROM runtime AS build-base
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /bin/

ENV UV_PYTHON=/usr/bin/python3.12 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

# Install from the repository layout so uv.lock's ../../packages path resolves.
WORKDIR /build/services/tracker
COPY packages/create-benchmark-service /build/packages/create-benchmark-service
COPY services/tracker/pyproject.toml services/tracker/uv.lock ./

FROM build-base AS executor-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project --reinstall-package create-benchmark-service --no-group database

FROM build-base AS server-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --no-install-project --reinstall-package create-benchmark-service

FROM runtime AS source
WORKDIR /app
COPY services/tracker/alembic.ini services/tracker/main.py ./
COPY services/tracker/src ./src
RUN python3.12 -m compileall -q /app/src

COPY --chmod=755 services/tracker/entrypoint.sh /entrypoint.sh
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app/src
ENTRYPOINT ["/entrypoint.sh"]

FROM source AS executor
COPY --link --from=executor-deps /app/.venv /app/.venv

FROM source AS server
COPY --link --from=server-deps /app/.venv /app/.venv
COPY --link --from=build-base /bin/uv /usr/local/bin/uv
COPY services/tracker/health_probe.py /app/health_probe.py
EXPOSE 8000

FROM server AS local
COPY --link --from=docker:28-cli@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d /usr/local/bin/docker /usr/local/bin/docker
COPY --link --from=docker:28-cli@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

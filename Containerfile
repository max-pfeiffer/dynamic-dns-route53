# OCI build file, built with Podman:
#   podman build -t dynamic-dns-route53:dev .
#   podman build --platform linux/amd64 -t dynamic-dns-route53:dev .

ARG PYTHON_VERSION=3.15

# --- build: install the locked dependencies and the package into a virtualenv ----------------
FROM ghcr.io/astral-sh/uv:0.13.13 AS uv

FROM docker.io/library/python:${PYTHON_VERSION}-slim AS build

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src

# Dependencies first, so this layer is cached as long as the lockfile does not change
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# Then the project itself, installed as a regular (non-editable) package
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# --- runtime: only Python and the virtualenv -------------------------------------------------
FROM docker.io/library/python:${PYTHON_VERSION}-slim

ARG VERSION=dev

LABEL org.opencontainers.image.title="dynamic-dns-route53" \
      org.opencontainers.image.description="Keeps DNS records of one domain in AWS Route53 up to date" \
      org.opencontainers.image.source="https://github.com/max-pfeiffer/dynamic-dns-route53" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

# Fixed numeric ids, so Kubernetes can verify runAsNonRoot
RUN groupadd --gid 10001 ddns \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin ddns

COPY --from=build /app/.venv /app/.venv

# No bytecode writes at runtime: the root filesystem is read-only in Kubernetes
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 10001:10001

ENTRYPOINT ["python", "-m", "dynamic_dns_route53"]

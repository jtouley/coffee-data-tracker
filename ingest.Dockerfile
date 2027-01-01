# The ingestion jobs' image (src/terraform/ingestion.tf): the coffeedata CLI, the dbt project and the registry seed,
# without the app. Built from the repository root by Cloud Build into the app's Artifact Registry repository
# (docs/ingestion/RUNBOOK.md §1: `gcloud builds submit`, with BuildKit so ingest.Dockerfile.dockerignore applies,
# and --build-arg GIT_SHA so the image knows its commit).
# Each Cloud Run job sets its own command (coffeedata crawl / crawl-retry / merge / enrich-week / build).
# Since #153 it is built, pushed and signed by deploy.yml's ingest-image job; Cloud Build is the emergency route.
# uv, as a named stage: Dependabot updates a pinned FROM, not a COPY --from=<image>.
FROM ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c AS uv

FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

COPY --from=uv /uv /usr/local/bin/uv

RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/ingest
ENV HOME=/home/user \
    PATH=/home/user/ingest/.venv/bin:$PATH \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    COFFEEDATA_LAKE=hf://datasets/jtouley/coffee-data

COPY --chown=user pyproject.toml uv.lock README.md ./
COPY --chown=user src ./src
# git only to fetch covenant at its tag, and gone again in the same layer.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && runuser -u user -- uv sync --locked --no-dev --extra build \
    && apt-get purge -y --auto-remove git && rm -rf /var/lib/apt/lists/*
USER user
RUN python -c "import duckdb; duckdb.sql('INSTALL httpfs')"
COPY --chown=user config ./config
COPY --chown=user dbt ./dbt
COPY --chown=user contracts ./contracts
COPY --chown=user covenant.yaml ./
# The listing copy whose coverage claims every build checks (quality.LISTING); without it every build is held.
COPY --chown=user marketplace/LISTING.md ./marketplace/LISTING.md
# Fail the image build, not every weekly build, if the claims file can't be found (e.g. a non-editable install).
RUN .venv/bin/python -c "from coffeedata import quality; assert quality.LISTING.is_file(), quality.LISTING"
# The same for covenant and the dbt files it writes from the contracts: a build refuses files that differ.
RUN covenant generate --check

# The commit this image is built from, recorded in every lake record it writes (lineage.git_sha: code_version, and
# builds.git_sha): `--build-arg GIT_SHA=$(git rev-parse HEAD)`. Without it the records say "unknown". Last, so a
# new commit doesn't rebuild the layers above.
ARG GIT_SHA=unknown
ENV COFFEEDATA_GIT_SHA=$GIT_SHA

ENTRYPOINT ["coffeedata"]
CMD ["--help"]

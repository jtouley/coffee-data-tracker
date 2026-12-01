# The app's image, for any container host (Cloud Run today). Build from the repository root:
#   docker build -f app/Dockerfile --build-arg GIT_SHA="$(git rev-parse HEAD)" .
# Nothing in it is specific to one host: the port comes from $PORT, secrets from the environment.
# uv, as a named stage: Dependabot updates a pinned FROM, not a COPY --from=<image>.
FROM ghcr.io/astral-sh/uv:0.13.11@sha256:1ea230654c80de5037be1cee4885211349a1cbae3606d4d69c9bd975783759e1 AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY --from=uv /uv /usr/local/bin/uv

RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/app
ENV HOME=/home/user \
    PATH=/home/user/app/.venv/bin:$PATH \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    COFFEEDATA_LAKE=hf://datasets/jtouley/coffee-data \
    COFFEEDATA_USERS=hf://datasets/jtouley/coffee-data-users \
    COFFEEDATA_PHOTOS=hf://datasets/jtouley/coffee-data-photos \
    COFFEEDATA_STAGING=/home/user/app/build/lake-staging \
    COFFEEDATA_PROXY_HOPS=1

COPY --chown=user pyproject.toml uv.lock README.md ./
COPY --chown=user src ./src
RUN uv sync --locked --no-dev --extra app
# DuckDB's httpfs extension (reading the lake over hf://), installed now rather than downloaded on every cold start.
RUN python -c "import duckdb; duckdb.sql('INSTALL httpfs')"
COPY --chown=user app ./app
# config/usage.toml: the usage collector's address, for the CSP and the page script (coffeedata.beacon).
COPY --chown=user config ./config
# The admin (admin.registry.coffee) runs from this same image: `uvicorn --factory admin.main:create_app` (docs/admin/README.md).
COPY --chown=user admin ./admin

# The commit this image is built from, recorded in every lake record it writes (lineage.git_sha: code_version, and
# builds.git_sha): `--build-arg GIT_SHA=$(git rev-parse HEAD)`. Without it the records say "unknown". Last, so a
# new commit doesn't rebuild the layers above.
ARG GIT_SHA=unknown
ENV COFFEEDATA_GIT_SHA=$GIT_SHA

EXPOSE 8080
# One process: accounts, the shot cache and the sign-in limits live in memory (so the host runs one instance).
# No --proxy-headers: the app takes the phone's address for its sign-in limits from the X-Forwarded-For entry the
# host's front end appended (COFFEEDATA_PROXY_HOPS from the right), never from what the client sent.
# COFFEEDATA_APP picks the module: the app (app.main) unless the service sets it, as the usage collector does
# (app.usage, src/terraform/usage.tf).
CMD ["sh", "-c", "exec uvicorn \"${COFFEEDATA_APP:-app.main}:app\" --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers"]

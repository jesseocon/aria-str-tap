# CoStar STR connector image. This image is only STR: the Lighthouse tap is a
# different image. Build from this directory:
#
#   docker build --build-arg ARIA_RUNNER_IMAGE=aria-runner:0.1.11 -t aria-connector-str .
#
# singer-playwright installs from GitHub at the commit pinned in pyproject.toml.
#
# Cloud Run Job: python -m aria_runner execute --run-id <id> (HARNESS=sdk: python -m aria_connector_sdk)
#
# Username and password arrive at run time from the runner. None are baked in.
#
# HARNESS=sdk images install the aria-connector-sdk version aria-connector-sdk.version pins, from its
# wheel in sdk-dist/, and never use the runner image. Fetch the wheel before `gcloud builds submit`
# (.gcloudignore uploads sdk-dist/):
#
#   v=$(cat aria-connector-sdk.version); mkdir -p sdk-dist
#   gcloud storage cp gs://aria-staging-gn-releases/sdk/aria_connector_sdk-$v-py3-none-any.whl sdk-dist/
#
# (aria-runner's deploy/release/sdk.sh fetch does the same), or build it from a checkout:
# `uv build --wheel ../aria-runner/packages/aria-connector-sdk -o sdk-dist`.

ARG ARIA_RUNNER_IMAGE=aria-runner:latest
# What runs the run: "runner" (the default) installs the whole aria-runner (the "runner" extra) from the
# runner image, whose harness runs on the database or the run API as the control plane launches it;
# "sdk" installs the pinned aria-connector-sdk only (the run API harness, no control plane in the image,
# no runner image in the build): only for connectors in the control plane's run_api_connectors.
ARG HARNESS=runner
FROM ${ARIA_RUNNER_IMAGE} AS aria-runner

FROM python:3.12-slim-bookworm AS build

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    UV_HTTP_RETRIES=8 \
    UV_HTTP_TIMEOUT=120 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    MELTANO_PROJECT_ROOT=/app/str \
    MELTANO_SEND_ANONYMOUS_USAGE_STATS=false \
    PATH=/app/str/.venv/bin:$PATH

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates xvfb xauth libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install uv==0.13.0 \
    && useradd --create-home --uid 10001 runner \
    && mkdir -p /app/str /ms-playwright \
    && chown runner:runner /app/str /ms-playwright

# Layers run from slowest-changing to fastest so a code change reuses every dependency
# layer (Cloud Build pulls the previous image as cache). Each RUN depends only on the
# files copied above it. Installs run as runner, so no closing chown copies the layers.
WORKDIR /app/str
USER runner

# 1. Third-party Python packages, exactly as locked. Local packages install in step 5.
COPY --chown=runner:runner pyproject.toml uv.lock ./
COPY --chown=runner:runner packages/tap-str/pyproject.toml packages/tap-str/README.md packages/tap-str/
COPY --chown=runner:runner packages/str-connector/pyproject.toml packages/str-connector/
ARG HARNESS
ENV ARIA_IMAGE_HARNESS=${HARNESS}
RUN uv sync --frozen --no-dev --no-install-local $([ "$ARIA_IMAGE_HARNESS" = sdk ] || echo --extra runner)

# 2. Chromium and its system libraries, plus Google Chrome for logins set to max stealth
#    (patchright drives it; it installs system-wide under /opt/google/chrome).
USER root
RUN playwright install-deps chromium && patchright install chrome && rm -rf /var/lib/apt/lists/* \
    && chown -R runner:runner /ms-playwright
USER runner
RUN playwright install chromium

# 3. Meltano plugin venvs. tap-str is an editable install, so a placeholder package is
#    enough here; the real source lands in step 5. Each pip_url installs against its
#    constraints/ file (exact versions), so a rebuild can't pick up a newer library.
COPY --chown=runner:runner meltano.yml ./
COPY --chown=runner:runner constraints ./constraints
RUN mkdir -p packages/tap-str/tap_str && touch packages/tap-str/tap_str/__init__.py \
    && meltano install \
    && .meltano/extractors/tap-str/venv/bin/playwright install chromium

# 4. dbt packages.
COPY --chown=runner:runner transform/dbt_project.yml transform/packages.yml transform/package-lock.yml transform/
COPY --chown=runner:runner transform/profiles transform/profiles
RUN meltano --environment=development invoke dbt-bigquery:deps

# 5. This project's code. The harness (step 6) installs it.
COPY --chown=runner:runner README.md ./
COPY --chown=runner:runner packages ./packages
COPY --chown=runner:runner transform ./transform

# 6. HARNESS=runner: the whole aria-runner (it ships aria_connector_sdk too), from the runner image.
FROM build AS harness-runner
COPY --from=aria-runner /app/pyproject.toml /app/README.md /app/aria-runner/
COPY --from=aria-runner /app/src /app/aria-runner/src
COPY --from=aria-runner /app/packages /app/aria-runner/packages
RUN uv sync --frozen --no-dev --extra runner \
    && python -m aria_runner connectors export str --out /app/str/connector-manifest.json

# 6. HARNESS=sdk: the pinned aria-connector-sdk wheel and nothing from the runner image (so a control
# plane release never changes it). Its dependencies, browser extra included, are already installed
# from uv.lock (step 1); --no-install-package skips the lock's path source (../aria-runner), which this
# image doesn't have, and the wheel goes in without resolving anything again.
FROM build AS harness-sdk
COPY --chown=runner:runner aria-connector-sdk.version ./
COPY --chown=runner:runner sdk-dist ./sdk-dist
RUN v=$(tr -d '[:space:]' < aria-connector-sdk.version) \
    && test -f "sdk-dist/aria_connector_sdk-${v}-py3-none-any.whl" \
    && uv sync --frozen --no-dev --no-install-package aria-connector-sdk \
    && uv pip install --python .venv/bin/python --no-deps "sdk-dist/aria_connector_sdk-${v}-py3-none-any.whl" \
    && rm -rf sdk-dist \
    && python -c "import aria_connector_sdk as s, sys; sys.exit(s.__version__ != sys.argv[1])" "$v" \
    && python -c "import patchright, playwright, str_connector, tap_str" \
    && python -m aria_connector_sdk connectors export str --out /app/str/connector-manifest.json \
    && ! python -c "import aria_runner" 2>/dev/null

FROM harness-${HARNESS}
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/str-entrypoint

# The entrypoint starts a virtual display so Chromium stays headed on Cloud Run.
ENTRYPOINT ["/usr/local/bin/str-entrypoint"]
CMD ["execute"]

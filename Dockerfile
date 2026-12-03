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

ARG ARIA_RUNNER_IMAGE=aria-runner:latest
# What runs the run: "runner" (the default; what cloudbuild.yaml builds) installs the whole aria-runner
# (the "runner" extra), whose harness runs on the database or the run API as the control plane launches
# it; "sdk" installs aria-connector-sdk only (the run API harness, no control plane in the image): only
# for connectors in the control plane's run_api_connectors. Both copy /app/packages from the runner
# image, so it must be aria-runner 0.2.69 or later (aria-runner #260).
ARG HARNESS=runner
FROM ${ARIA_RUNNER_IMAGE} AS aria-runner

FROM python:3.12-slim-bookworm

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

# 5. aria-runner and this project's code.
COPY --from=aria-runner /app/pyproject.toml /app/README.md /app/aria-runner/
COPY --from=aria-runner /app/src /app/aria-runner/src
COPY --from=aria-runner /app/packages /app/aria-runner/packages
COPY --chown=runner:runner README.md ./
COPY --chown=runner:runner packages ./packages
COPY --chown=runner:runner transform ./transform
RUN harness=aria_runner extra="--extra runner" \
    && if [ "$ARIA_IMAGE_HARNESS" = sdk ]; then harness=aria_connector_sdk extra=""; \
       elif [ "$ARIA_IMAGE_HARNESS" != runner ]; then echo "HARNESS must be runner or sdk" >&2; exit 1; fi \
    && uv sync --frozen --no-dev $extra \
    && python -m $harness connectors export str --out /app/str/connector-manifest.json \
    && { [ "$harness" = aria_runner ] || ! python -c "import aria_runner" 2>/dev/null; }

COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/str-entrypoint

# The entrypoint starts a virtual display so Chromium stays headed on Cloud Run.
ENTRYPOINT ["/usr/local/bin/str-entrypoint"]
CMD ["execute"]

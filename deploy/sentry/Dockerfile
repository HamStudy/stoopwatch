# Build from the repository root after building the separate shim wheel.
# This is an image recipe; Stoopwatch never invokes a container runtime.
ARG SENTRY_IMAGE=ghcr.io/getsentry/sentry:26.11.0@sha256:f62e403de4bc0fd68c17f6b9c0e3ff41c9f98350b2ddfa6933dbb3576205d9e1

FROM ${SENTRY_IMAGE} AS shim-install
COPY dist/sentry-shim/stoopwatch_sentry_shim-*.whl /tmp/stoopwatch-wheels/
# Install into writable scratch as the base image's existing user. Dependencies
# come from Sentry; neither an index nor the backend environment is installed.
RUN set -- /tmp/stoopwatch-wheels/*.whl; \
    test "$#" -eq 1 && \
    python3 -m pip install --no-deps --no-index --no-cache-dir --no-compile \
        --target /tmp/stoopwatch-site-packages "$1"

FROM ${SENTRY_IMAGE}
# Verified against the pinned 26.11.0 image's Python 3.13 virtual environment.
# Override only if a compatible custom base relocates that environment.
ARG SENTRY_SITE_PACKAGES=/.venv/lib/python3.13/site-packages
COPY --from=shim-install /tmp/stoopwatch-site-packages/ ${SENTRY_SITE_PACKAGES}/
RUN python3 -c "from importlib.metadata import version; from importlib.resources import files; import stoopwatch_sentry; assert version('stoopwatch-sentry-shim'); assert files('stoopwatch_sentry').joinpath('page.html').is_file()"
# Inherit USER, ENTRYPOINT, CMD, environment, ports, volumes and working directory.
# Runtime configuration and secrets are supplied by the existing deployment.

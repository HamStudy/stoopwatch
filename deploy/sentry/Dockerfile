# Build from the repository root after building the separate shim wheel.
# This recipe adds only the shim package. It never replaces Sentry source/assets.
ARG SENTRY_IMAGE=ghcr.io/getsentry/sentry:26.11.0@sha256:f62e403de4bc0fd68c17f6b9c0e3ff41c9f98350b2ddfa6933dbb3576205d9e1

FROM ${SENTRY_IMAGE} AS shim-install
COPY dist/sentry-shim/stoopwatch_sentry_shim-*.whl /tmp/stoopwatch-wheels/
RUN set -eu; \
    set -- /tmp/stoopwatch-wheels/*.whl; \
    test "$#" -eq 1; \
    python3 -m pip install --no-deps --no-index --no-cache-dir --no-compile \
        --target /tmp/stoopwatch-site-packages "$1"; \
    test ! -e /tmp/stoopwatch-site-packages/sentry

FROM ${SENTRY_IMAGE}
ARG SENTRY_SITE_PACKAGES=/.venv/lib/python3.13/site-packages
COPY --from=shim-install /tmp/stoopwatch-site-packages/ ${SENTRY_SITE_PACKAGES}/
RUN python3 -c "from importlib.metadata import version; from importlib.resources import files; assert version('stoopwatch-sentry-shim') == '0.4.0a1'; assert all(files('stoopwatch_sentry').joinpath(name).is_file() for name in ('settings.html', 'hunch.html', 'hunch.js', 'launcher.js', 'launcher-module.js'))"
# Inherit USER, ENTRYPOINT, CMD, environment, working directory and volumes.
# Supply the supplemental configuration through the deployment's existing config.

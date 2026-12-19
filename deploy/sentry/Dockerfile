# Build context: repository root, with a shim wheel and verified native overlay.
# See deploy/sentry/README.md. This is an image recipe, never a runtime executor.
ARG SENTRY_IMAGE=ghcr.io/getsentry/sentry:26.11.0@sha256:f62e403de4bc0fd68c17f6b9c0e3ff41c9f98350b2ddfa6933dbb3576205d9e1

FROM ${SENTRY_IMAGE} AS integration-install
COPY dist/sentry-shim/stoopwatch_sentry_shim-*.whl /tmp/stoopwatch-wheels/
COPY dist/sentry-overlay/ /tmp/stoopwatch-overlay/
COPY deploy/sentry/frontend/apply.py deploy/sentry/frontend/manifest.json /tmp/stoopwatch-build/
# Reject a mismatched source base or changed/stale overlay before installation.
RUN set -eu; \
    python3 /tmp/stoopwatch-build/apply.py verify-overlay \
        --overlay /tmp/stoopwatch-overlay --runtime-root /usr/src/sentry; \
    set -- /tmp/stoopwatch-wheels/*.whl; \
    test "$#" -eq 1 && \
    python3 -m pip install --no-deps --no-index --no-cache-dir --no-compile \
        --target /tmp/stoopwatch-site-packages "$1"

FROM ${SENTRY_IMAGE}
# The pinned image uses this environment; override only for a compatible custom base.
ARG SENTRY_SITE_PACKAGES=/.venv/lib/python3.13/site-packages
COPY --from=integration-install /tmp/stoopwatch-site-packages/ ${SENTRY_SITE_PACKAGES}/
COPY --from=integration-install /tmp/stoopwatch-overlay/src/sentry/ /usr/src/sentry/src/sentry/
COPY --from=integration-install /tmp/stoopwatch-overlay/stoopwatch-overlay.json /usr/src/sentry/stoopwatch-overlay.json
RUN python3 -c "import hashlib,json; from pathlib import Path; from importlib.metadata import version; from importlib.resources import files; assert version('stoopwatch-sentry-shim') == '0.3.0a1'; assert files('stoopwatch_sentry').joinpath('settings.html').is_file(); root=Path('/usr/src/sentry'); manifest=json.loads((root/'stoopwatch-overlay.json').read_text()); assert all(hashlib.sha256((root/p).read_bytes()).hexdigest()==h for p,h in manifest['files'].items())"
# Inherit the custom base's USER, ENTRYPOINT, CMD, environment and volumes.
# Supply supplemental Sentry configuration and secrets through the deployment.

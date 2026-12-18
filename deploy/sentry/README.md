# Sentry image with the Stoopwatch shim

This sample adds **only `stoopwatch-sentry-shim`** to Sentry. The Stoopwatch backend,
its model/agent dependencies and PostgreSQL connection remain in a separate
deployment, as shown in [the backend manifest](../kubernetes.yaml). Neither service
needs a Docker daemon, a container socket, or permission to launch other containers.

## Build inputs

Build the shim wheel from the repository root:

```sh
uv build --project shim --wheel --out-dir dist/sentry-shim
```

Keep exactly one `stoopwatch_sentry_shim-*.whl` in that directory; remove an old
release wheel before building a different release. Submit the repository root
as the image build context and use `deploy/sentry/Dockerfile` in your existing
image build pipeline. For a builder that accepts Docker CLI syntax, the equivalent
build invocation is:

```sh
docker build -f deploy/sentry/Dockerfile \
  -t registry.example.com/sentry:26.11.0-stoopwatch .
```

That command is an example for your image builder, not something the backend
executes or a requirement to run a local Docker daemon. No image is built,
published or deployed by this repository's tests.

The default `SENTRY_IMAGE` pins the same Sentry **26.11.0** tag and digest as the
[compatibility manifest](../../compatibility/sentry-26.11.0/manifest.json). To retain
your existing S3 plugin or other image additions, provide the existing custom
Sentry image as the base, preferably by digest:

```sh
docker build -f deploy/sentry/Dockerfile \
  --build-arg SENTRY_IMAGE=dockerreg.zzt.net/sentry/sentry:26.11.0-s3.1 \
  -t registry.example.com/sentry:26.11.0-s3.1-stoopwatch .
```

The recipe installs the wheel into temporary storage under the base image's
existing user, then copies only that installed package into a fresh copy of the
same base. It uses `--no-deps --no-index`, leaving Sentry's dependencies intact.
It never sets `USER`, `ENTRYPOINT`, `CMD`, `ENV`, `WORKDIR` or a new volume, so
those remain inherited from your chosen image. The build context allowlist
excludes local configuration and credentials. The final build step checks the
shim import, distribution metadata and page asset; it does not start Sentry.

The pinned [upstream Dockerfile](https://github.com/getsentry/sentry/blob/c54c3cec809a38cc3a72d6a51e303f35b35b8b5e/self-hosted/Dockerfile)
creates `/.venv`, retains pip, and selects Python 3.13 before switching to the
`sentry` user. Accordingly, the recipe copies into
`/.venv/lib/python3.13/site-packages`. A compatible custom base that relocates
that environment can override the `SENTRY_SITE_PACKAGES` build argument. The
import check will fail if the destination is not on its Python path. This recipe
targets the regular image with its shell and pip; distroless images need a
separate compatible installation stage.

## Runtime configuration

Keep the deployment's existing `sentry.conf.py`, database settings, storage
configuration and integration credentials. Mount
[`stoopwatch.conf.py`](stoopwatch.conf.py) as an additional read-only configuration
file, for example at `/etc/sentry/stoopwatch.conf.py`, and append this loader to
the **existing** `sentry.conf.py`:

```python
from pathlib import Path

_stoopwatch_config = Path("/etc/sentry/stoopwatch.conf.py")
exec(compile(_stoopwatch_config.read_text(), str(_stoopwatch_config), "exec"), globals())
```

Load the snippet once, after the existing Sentry settings. It appends the shim
application and uses its URL configuration, which includes Sentry's normal URL
configuration. If you already use a custom `ROOT_URLCONF`, compose those routes
explicitly instead of replacing that customization. The snippet retains existing
SCM rotation/public keys while adding the backend's keys. Reuse the current
`SEER_API_SHARED_SECRET` if your Sentry deployment already configures it.

Supply these environment variables to every Sentry process loading that config:

| Variable | Value |
| --- | --- |
| `STOOPWATCH_URL` | Backend origin reachable from Sentry, for example `http://stoopwatch:3000` |
| `STOOPWATCH_ENABLED` | `true` to enable; `false` to disable issue operations (default `true`) |
| `STOOPWATCH_TIMEOUT` | Backend request timeout in seconds (default `30`) |
| `SEER_API_SHARED_SECRET` | Same secret as the backend's `sentry.signing_secrets` entry |
| `SCM_RPC_SHARED_SECRET` | Same secret as the backend's `sentry.scm_rpc_secret` |
| `STOOPWATCH_GIT_PUBLIC_KEY_FILE` | Mounted Ed25519 public-key PEM path, for example `/run/secrets/stoopwatch-git-public.pem` |

Use the existing Kubernetes Secret references for secret environment variables
and a read-only mount for the public-key file. Only the backend receives the
matching private key. Mount the supplemental configuration through the existing
ConfigMap/configuration mechanism; do not replace the whole `/etc/sentry`
directory with a ConfigMap containing only this file. All Sentry pods loading the
updated settings need the shim image and those configuration inputs, including
worker or migration pods if they share `sentry.conf.py`. Keep their existing
commands and arguments; only the web process serves the Stoopwatch page.

Restarting the affected Sentry processes is required to load changed settings.
Then open `/stoopwatch/<organization-id-or-slug>/<issue-id>/` on the Sentry host
while signed in. See the [shim README](../../shim/src/stoopwatch_sentry/README.md)
for permissions, repository linking, routes and the outstanding installed-Sentry
acceptance checks. This image recipe has only been checked statically; an image
build and deployment acceptance test are still required in your chosen pipeline.

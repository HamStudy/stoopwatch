# Install Stoopwatch alongside stock Sentry

Use matching **0.4.0a1** backend and shim wheels with **Sentry 26.11.0**. No Sentry
source edits, compiled-asset replacement, frontend build or runtime monkey-patch
is part of this installation.

There are two deployment components:

1. A separate Stoopwatch service and its PostgreSQL database.
2. The small `stoopwatch-sentry-shim` package installed beside Sentry, with the
   supplemental configuration loaded by Sentry web and workers.

The shim's launcher appears on the normal issue toolbar and opens the Hunch
popup. Its URL handlers call Sentry's existing Seer queue, native run records,
signed transport and completion callbacks. Source access uses Sentry's SCM
services and existing integration credentials. The popup is Stoopwatch-owned UI;
it does not replace or rebuild Sentry's React Seer panel.

## Build the shim wheel and custom image

From this repository:

```sh
uv build --project shim --wheel --out-dir dist/sentry-shim
```

Keep exactly one current wheel in that directory. Pass the repository root and
[Dockerfile](Dockerfile) to your existing OCI image build pipeline. The recipe
installs only that wheel with `--no-deps --no-index`, verifies its version and
assets, and preserves the base image's user, startup command and environment.
It does not copy files into Sentry's source or static directories. No Sentry
checkout, Node installation, frontend compiler or patch application is needed.

The default base is the pinned upstream image in the
[compatibility manifest](../../compatibility/sentry-26.11.0/manifest.json).
To retain compatible independent additions such as S3 support, set the builder's
`SENTRY_IMAGE` argument to your existing **26.11.0** image, preferably by digest.
**Do not use a base containing earlier Stoopwatch/Open Seer source patches.**
Rebuild that base from upstream plus the independent additions you still need.
This installer neither needs nor reverses old patches.

The default package directory is `/.venv/lib/python3.13/site-packages`; change
`SENTRY_SITE_PACKAGES` if your compatible base uses another Python environment.
The shim has no dependency installation step in Sentry. Keep the separate
backend's PydanticAI and agent dependencies out of Sentry's environment.

These recipes are inputs to your build system. Neither deployed service invokes
Docker, another container runtime, a VM, an executor service or per-task pods.
A successful wheel build does not establish that your image has been built or
that an installed Sentry deployment has passed acceptance.

## Configure Sentry web and workers

Keep the deployment's existing `sentry.conf.py`, database, storage and integration
configuration. Mount [stoopwatch.conf.py](stoopwatch.conf.py) read-only, for example
at `/etc/sentry/stoopwatch.conf.py`, and load it once at the end of your existing
configuration:

```python
from pathlib import Path

_stoopwatch_config = Path('/etc/sentry/stoopwatch.conf.py')
exec(compile(_stoopwatch_config.read_text(), str(_stoopwatch_config), 'exec'), globals())
```

This is deployment configuration, not a change to the Sentry source tree. Mount
only the supplemental file; do not replace the whole `/etc/sentry` directory with
a ConfigMap containing just that file.

The configuration:

- Appends the separate shim to `INSTALLED_APPS` and selects its `ROOT_URLCONF`.
  The shim registers its own handlers before including the unchanged Sentry
  URLconf. Compose an existing custom URLconf explicitly if you already have one.
- Adds `/stoopwatch/assets/launcher.js` to the existing `INJECTED_SCRIPT_ASSETS`
  list. Stock Sentry renders it with its normal CSP nonce. The launcher adds only
  its own issue-toolbar element and opens its own popup; it does not replace
  Sentry's JavaScript, browser methods or bootstrap identity.
- Points `SEER_AUTOFIX_URL` at the backend and enables signed viewer propagation.
- Adds callback/SCM verification keys while retaining existing rotation keys,
  enables the native SCM Git endpoint, and selects step-by-step investigation
  instead of hosted single-run coding and SaaS credit checks.

| Environment variable on Sentry | Value |
| --- | --- |
| `STOOPWATCH_URL` | Backend origin reachable from Sentry, e.g. `http://stoopwatch:3000`; also used for `SEER_AUTOFIX_URL` |
| `STOOPWATCH_ENABLED` | `true` enables the launcher and Autofix adapters; `false` removes them; default `true` in this opt-in snippet |
| `STOOPWATCH_TIMEOUT` | Shim request timeout in seconds; default `30` |
| `SEER_API_SHARED_SECRET` | Same request/viewer secret as backend `sentry.signing_secrets` |
| `SEER_RPC_SHARED_SECRET` | Same completion-callback secret as backend `sentry.rpc_secret` |
| `SCM_RPC_SHARED_SECRET` | Same SCM secret as backend `sentry.scm_rpc_secret` |
| `STOOPWATCH_GIT_PUBLIC_KEY_FILE` | Mounted Ed25519 public-key PEM path |

Only Stoopwatch receives the matching Git private key. All Sentry processes
loading this configuration need the wheel and required environment, including
web, workers and migration pods sharing `sentry.conf.py`. Keep their existing
commands and arguments and restart them after changing configuration. The shim
serves its own assets; there are no replacement Sentry assets to publish to a CDN.
Do not enable unrelated Seer Explorer, summaries or code-publication features
against Hunch.

## Configure the separate backend

Use [config.example.json](../../config.example.json) through
`STOOPWATCH_CONFIG_JSON` or `STOOPWATCH_CONFIG`. Provision a dedicated PostgreSQL
database/user and persistent backups; it may use the same PostgreSQL server as
Sentry, but must not reuse Sentry's database/schema. Set `work_root` to a writable
volume with sufficient space for source trees, archives and concurrent work.
Scratch can be ephemeral and per-pod. Multiple replicas share the database,
signing keys, settings encryption key and deployment configuration. The
[Kubernetes example](../kubernetes.yaml) supplies two backend replicas and local
scratch; it does not install PostgreSQL or modify Sentry.

For UI-managed models, start with empty `profiles` and `projects`, and supply
`STOOPWATCH_SETTINGS_ENCRYPTION_KEY` to every backend pod. Ordinary provider keys
can then be entered in Hunch settings and stored encrypted in PostgreSQL; they
need not be separate Kubernetes secrets. Database/signing/encryption/SCM keys
remain infrastructure secrets. Monitoring uses `STOOPWATCH_ERROR_DSN`,
`STOOPWATCH_ENVIRONMENT` and `STOOPWATCH_RELEASE` environment variables.

Database/configuration schema **2** remains the current contract. Schema 1 is
rejected without migration or data deletion. There are no legacy HTTP or
credential adapters; use matching application versions across all replicas.

## Verify the integration

Open an ordinary issue and use **Hunch** on its toolbar. Open settings, select a
provider/model and credentials, link project repositories, then investigate,
refine and download the brief. Direct navigation to the native Autofix page URL also serves
the owned Hunch page. A blocked popup has a normal-link fallback.

The [shim reference](../../shim/src/stoopwatch_sentry/README.md) names every owned
route and native integration boundary. The [acceptance checklist](../../ACCEPTANCE.md)
covers installed Sentry login/CSRF, native run mirrors/callbacks, real GitLab and
submodule access, cancellation, revoked permissions and multiple replicas. It
also distinguishes actual local evidence from the deployment checks still needed.

The script setting is a stock extension hook; the toolbar anchor and Seer/SCM
Python interfaces are version-specific integration contracts. Validate them
against a new upstream version before changing the Sentry image pin. A changed
upstream contract must be handled in the shim, never by patching Sentry.

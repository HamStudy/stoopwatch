# Install Stoopwatch in Sentry's native issue workflow

Use **0.3.0a1** backend and shim with the pinned Sentry **26.11.0** integration.
The native Seer entry point opens **Hunch**: investigate, view findings/proposed
fix, refine, cancel, download `hunch.md`, and open configuration. Hunch produces a
handoff for an external coding agent; it does not edit code or publish PRs.

There are three required pieces:

1. The separate Stoopwatch backend deployment and its persistent PostgreSQL DB.
2. The small `stoopwatch-sentry-shim` wheel in Sentry's Python environment.
3. The pinned native Sentry source patch **and rebuilt frontend assets** in the
   Sentry image. A shim-only image does not provide the native issue integration.

The [backend manifest](../kubernetes.yaml) runs ordinary replicas with local
scratch. No Docker daemon/socket, VM, execution service or task pods are needed.
The recipes below are inputs to your OCI image build pipeline; neither deployed
service invokes a container runtime. No live cluster changes are part of building.

## Build the native overlay

Use a clean checkout of the exact upstream source commit from the
[compatibility manifest](../../compatibility/sentry-26.11.0/manifest.json):

```sh
git clone https://github.com/getsentry/sentry.git /build/sentry-hunch
git -C /build/sentry-hunch checkout c54c3cec809a38cc3a72d6a51e303f35b35b8b5e
python3 deploy/sentry/frontend/apply.py apply --source /build/sentry-hunch
```

Run these commands from the Stoopwatch repository root unless noted otherwise.
The apply tool verifies original and resulting hashes for every integration file
plus the listed build inputs. It refuses mismatches in those files instead of
fuzz-applying the patch. It does not audit every other upstream source file: use
the clean exact checkout above, and do not mix in unrelated source edits. The
[patch](frontend/sentry-26.11.0-hunch.patch) and
[manifest](frontend/manifest.json) are reviewable release inputs.

Install the source's **Node 26.13.1** (`.node-version`) and **pnpm 12.10.1**
(`packageManager`). In `/build/sentry-hunch`, run `pnpm install --frozen-lockfile`.
Then build and export from the Stoopwatch root:

```sh
python3 deploy/sentry/frontend/apply.py build --source /build/sentry-hunch
python3 deploy/sentry/frontend/apply.py export \
  --source /build/sentry-hunch --output dist/sentry-overlay
uv build --project shim --wheel --out-dir dist/sentry-shim
```

The build tool cleans the frontend output, validates toolchain versions, runs
upstream `pnpm run build-production`, and records the patch identity and output
hashes. Export requires that completed build receipt, verifies its contents and
writes only patched Python runtime files plus compiled frontend assets. It refuses
an existing output directory; move a previous release aside before exporting.
Do not hand-copy an old `app.js` or reuse an overlay from another patch version.
The development-only `--allow-node-version-mismatch` build option records the
actual Node version; release builders should use the upstream pin.

Keep exactly one current shim wheel in `dist/sentry-shim`. The [Dockerfile](Dockerfile)
expects that wheel and `dist/sentry-overlay` in the repository-root build context.
It checks the custom base's relevant Python files against the source pin, verifies
the overlay, installs the shim with `--no-deps --no-index`, and copies the verified
source/assets. It preserves the base's user, startup commands, environment and
existing additions. Configuration and secrets are excluded from the build context.

The default base is the pinned upstream image. To retain compatible S3 or other
additions, set the image builder's `SENTRY_IMAGE` argument to your existing
26.11.0 custom image, preferably by digest, for example
`dockerreg.zzt.net/sentry/sentry:26.11.0-s3.1`. A base with a conflicting old Seer
patch must first be rebuilt from clean upstream plus its useful custom additions;
this integration does not migrate another patch stack. The pinned runtime source
path is `/usr/src/sentry`, and Python packages live in
`/.venv/lib/python3.13/site-packages`. Only the latter is configurable via
`SENTRY_SITE_PACKAGES`; other layouts require an intentional recipe adaptation.

Use your existing Kubernetes/OCI image builder with this Dockerfile. No local
Docker daemon is required. A successful local frontend build or wheel build does
not establish that your resulting image has been built and deployed successfully.

## What the source patch changes

- Adds a `stoopwatchEnabled` bootstrap option and a narrow Seer-access opt-in for
  `STOOPWATCH_ENABLED`, while preserving organization AI opt-out and self-hosted
  identity. It does not set `IS_DEV` or pretend Sentry is hosted.
- Makes Hunch reachable from the native issue tab/sidebar and adapts presentation
  to the investigation/handoff capability. Native root-cause/solution cards and
  Autofix dispatch/polling remain in use; coding/publication controls are absent.
- Carries a typed Hunch command UUID and expected revision through the native
  continuation request. Sentry retains the same native run UUID across stages;
  separate command identity makes retries and repeated refinements unambiguous.
- Adds Hunch status/artifact handling and a same-origin settings popup that
  refreshes readiness after saves. Existing Sentry workflows remain unchanged
  when Stoopwatch is disabled.

The shim supplies truthful setup extensions, configuration, repository management,
scoped cancellation/download and evidence/dependency relays. It does not replace
native Autofix start/state routes or add Sentry database tables. See the
[shim reference](../../shim/src/stoopwatch_sentry/README.md) for exact boundaries.

## Configure Sentry web and workers

Keep the deployment's existing `sentry.conf.py`, database, storage and integration
configuration. Mount [stoopwatch.conf.py](stoopwatch.conf.py) read-only, for example
at `/etc/sentry/stoopwatch.conf.py`, and append this loader to the existing config:

```python
from pathlib import Path

_stoopwatch_config = Path('/etc/sentry/stoopwatch.conf.py')
exec(compile(_stoopwatch_config.read_text(), str(_stoopwatch_config), 'exec'), globals())
```

Load it once at the end. It appends the shim application and selects its URLconf,
which includes Sentry's normal routes. Compose an existing custom URLconf
explicitly if your deployment has one. Mount only the supplemental file; do not
replace the whole `/etc/sentry` directory with a ConfigMap containing just it.

| Environment variable on Sentry | Value |
| --- | --- |
| `STOOPWATCH_URL` | Backend origin reachable from Sentry, e.g. `http://stoopwatch:3000`; also assigned to native `SEER_AUTOFIX_URL` |
| `STOOPWATCH_ENABLED` | `true` enables Hunch; `false` disables the integration; default `true` in this opt-in snippet |
| `STOOPWATCH_TIMEOUT` | Shim request timeout in seconds; default `30` |
| `SEER_API_SHARED_SECRET` | Same request/viewer secret as backend `sentry.signing_secrets` |
| `SEER_RPC_SHARED_SECRET` | Same callback secret as backend `sentry.rpc_secret` |
| `SCM_RPC_SHARED_SECRET` | Same SCM secret as backend `sentry.scm_rpc_secret` |
| `STOOPWATCH_GIT_PUBLIC_KEY_FILE` | Mounted Ed25519 public-key PEM path |

The snippet retains existing callback/SCM key lists and adds the supplied keys.
Only Stoopwatch receives the matching Git private key. It enables viewer context
and native SCM Git, and selects the step-by-step protocol rather than hosted
single-run coding or SaaS credit checks. Native quota responses remain truthful.
Do not enable unrelated Seer Explorer, summaries or coding products against Hunch.

All Sentry processes loading this configuration need the shim/image and required
environment, including web, workers and migration pods sharing `sentry.conf.py`.
Keep their commands/arguments. Restart affected processes and serve the new static
assets through the deployment's normal static/CDN mechanism; invalidate stale
cached bootstrap/entrypoint assets where applicable.

## Configure the separate backend

Use [config.example.json](../../config.example.json) through
`STOOPWATCH_CONFIG_JSON` or `STOOPWATCH_CONFIG`. Provision a dedicated PostgreSQL
database/user and persistent backups; it may use the same PostgreSQL server as
Sentry, but must not reuse Sentry's database/schema. Set `work_root` to a writable
volume with sufficient space for source trees, archives and concurrent work.
Scratch can be ephemeral and per-pod. Multiple replicas share the database,
signing keys, encryption key and deployment configuration.

For UI-managed models, start with empty `profiles` and `projects`, and supply
`STOOPWATCH_SETTINGS_ENCRYPTION_KEY` to every backend pod. Ordinary provider keys
can then be entered in Hunch settings and stored encrypted in PostgreSQL; they
need not be separate Kubernetes secrets. Database/signing/encryption/SCM keys
remain infrastructure secrets. Monitoring uses `STOOPWATCH_ERROR_DSN`,
`STOOPWATCH_ENVIRONMENT` and `STOOPWATCH_RELEASE` environment variables.

This release requires fresh database/configuration **schema 2**. It rejects old
state without deleting it. There are no migration adapters, old issue pages,
generic `/api/runs/` routes or legacy credential envelopes. Use matching artifacts
on all replicas and recreate settings in the new database.

Finally, run the [installed-Sentry acceptance sequence](../../ACCEPTANCE.md):
start from a normal issue, configure a model from the native panel, investigate a
disposable GitLab issue, refine twice, download, cancel, and verify native mirror
callbacks, access revocation and multi-replica behavior. The acceptance document
states exactly which checks have actually been completed.

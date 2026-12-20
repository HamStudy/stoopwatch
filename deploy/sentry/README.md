# Install Stoopwatch alongside stock Sentry

Use matching **0.6.0a2** backend and shim wheels with **Sentry 26.11.0**. No Sentry
source edits, compiled-asset replacement, frontend build or runtime monkey-patch
is part of this installation.

There are two deployment components:

1. A separate Stoopwatch service and its PostgreSQL database.
2. The small `stoopwatch-sentry-shim` package installed beside Sentry, with the
   supplemental configuration loaded by Sentry web and workers.

The native issue **Autofix** tab runs Hunch through Sentry's existing Seer queue,
run records, signed transport and completion callbacks. The native main **Seer**
link opens a branded Hunch hub. Hunch tools/configuration use owned pages and
popups. Source access uses Sentry's SCM services and existing credentials.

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
  list. Stock Sentry renders it with its normal CSP nonce. This extension adds
  Hunch attribution/tools, opens owned tools/settings pages and identifies native code actions as handoffs,
  preserves self-hosted health alerts, and scopes native diagnostics separately.
- Configures `StoopwatchDjangoTemplates` while preserving the original engine's
  alias, options, loaders and directories. It adapts browser `isSelfHosted` only
  for authenticated native issue/Seer documents; `/api/client-config/` applies the
  same rule. Server `SENTRY_MODE`, browser `sentryMode`/`isOnPremise` and all
  permissions remain unchanged. Crossing the scope performs a full navigation.
- Enables `autofix-page`, `seer-added`, `seer-primary-nav`, `seer-public-rpc` and `seer-automations`.
  The last flag exposes the native main Seer link; its destination is Hunch's hub,
  and scheduled workflow APIs explicitly refuse unsupported operations. Scheduled
  execution is explicitly disabled; organization `openMembership` is unchanged.
  The navigation flag also gates existing metric-triggered workflows, so enabled
  native workflow configurations must be disabled before using this service.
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
Do not enable unrelated Seer product flags or point every `SEER_*_URL` at Hunch.
The [source audit](../../docs/seer-integration-audit.md) lists supported contracts
and separate products. Native issue summaries reuse completed Hunch reports;
they do not launch a second summarizer.

## Configure the separate backend

Use [config.example.json](../../config.example.json) through
`STOOPWATCH_CONFIG_JSON` or `STOOPWATCH_CONFIG`. Provision a dedicated PostgreSQL
database/user and persistent backups; it may use the same PostgreSQL server as
Sentry, but must not reuse Sentry's database/schema. Set `STOOPWATCH_WORK_ROOT` (or JSON `work_root`) to a writable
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

Store schema **3** and configuration schema **2** are required. Existing schema-3
stores can be reused. Older schemas are rejected without migration or data
deletion; provision a fresh Stoopwatch database after stopping its backend workers.
Sentry's old run records need not be deleted. There are no legacy HTTP or
credential adapters; use matching application versions across all replicas.

## Verify the integration

Open an ordinary issue and select its **Autofix** tab. Use **Hunch tools →
Settings** to choose a provider/model and credentials, optionally link repositories,
then start analysis, request a plan and download the handoff. Test the native main
**Seer** link and its Hunch hub too. Direct Autofix URLs render unchanged native
Sentry React content; only Hunch tools/settings/hub pages are owned by the shim.

The [shim reference](../../shim/src/stoopwatch_sentry/README.md) names every owned
route and native integration boundary. The [acceptance checklist](../../ACCEPTANCE.md)
covers installed Sentry login/CSRF, native run mirrors/callbacks, real GitLab and
submodule access, cancellation, revoked permissions and multiple replicas. It
also distinguishes actual local evidence from the deployment checks still needed.

The script setting is a stock extension hook. The extension owns its panel and
uses browser URL events; it does not match native labels, header markup or React
internals. Seer transport/state/SCM and client bootstrap fields are internal,
version-specific Sentry contracts. They can change without notice.

Run Django deployment checks from the configured Sentry Python environment:

```sh
sentry django check --deploy --tag stoopwatch --database default
```

The checks report missing settings, incompatible native callable signatures and
state fields, and warn for untested Sentry versions. Version detection uses
`sentry.__version__`; Sentry's package metadata deliberately says `0.0.0`.
An older shim reporting `installed: 0.0.0` needs this checker fix, not a Sentry
version override or a silenced warning. With an explicit `--database`
alias, a separate read-only check rejects enabled native Seer workflow configs;
run it for every relevant Sentry cell database. Disable conflicting workflows
through Sentry's native configuration before enabling Stoopwatch. Without the DB
option, the check warns that conflicts were not inspected. No rows are changed
and no database query runs at application startup. These checks do not prove frontend
compatibility. Run the source-oracle and unchanged-asset browser tests in
[ACCEPTANCE.md](../../ACCEPTANCE.md) before changing the image pin. Handle changed
contracts in the shim, never by patching Sentry. See the exact remaining browser
flag effects and integration boundaries in the [audit](../../docs/seer-integration-audit.md).

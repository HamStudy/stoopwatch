# Stoopwatch Sentry shim

This package installs beside pristine Sentry **26.11.0**. It owns its Django
routes and page assets; it does not modify Sentry source, replace imported
functions or change the installation's hosted mode. Sentry remains the authority
for users, issue access, organization AI opt-out, repository associations and
GitLab/GitHub integration credentials.

This is custom integration code selected through deployment configuration, not
an official Sentry plugin framework.

The Stoopwatch page hosts **Hunch**, an AI investigator that gathers evidence
and prepares a Markdown brief for an external coding agent. Stoopwatch is not
affiliated with or endorsed by Sentry and does not aim for full Seer feature
parity. The shim owns its visible branding; it does not rename or replace
Sentry's native Seer UI. Native `seer` identifiers remain integration contracts.

Install the separate **shim wheel** built from `shim/pyproject.toml` in
the Sentry web environment, then append to the deployment's existing
`sentry.conf.py`. Do not install the backend wheel in Sentry's environment:
their SDK/Pydantic dependency versions differ. The shim uses Sentry's existing
Python dependencies.

The [sample Sentry image recipe](../../../deploy/sentry/README.md) builds on the
pinned upstream image or your existing custom image, preserving its user and
startup behavior. It includes an environment-driven
[`stoopwatch.conf.py` snippet](../../../deploy/sentry/stoopwatch.conf.py) to mount
and load from your existing `sentry.conf.py`. It keeps existing SCM rotation keys
and does not overwrite the deployment's Sentry configuration. The backend remains
a separate deployment. The recipe is an input to your image build pipeline;
neither the shim nor the backend uses a container runtime to execute work.

Use the Python backend's configured port in `STOOPWATCH_URL`. The URL must be an
origin, with no path or credentials. The shim uses Sentry's signed request helper
and current viewer context; the service verifies both exact-body HMAC and native
viewer JWT. Provider credentials never enter browser responses or agent tools.
Supply configuration values and secret files through the existing Sentry
deployment configuration. The Python backend has separate configuration and
durable state; this shim adds no database tables or migration.

Open `/stoopwatch/<organization-id-or-slug>/<issue-id>/` on the Sentry host while
signed in. The page provides investigation, refinement, a preview of the latest
completed brief, a **Download hunch.md** action, cancellation and state refresh.
Hunch proposes a fix and verification steps; it does not edit code, run checks or
publish changes. Briefs are displayed as text, not executable HTML. Downloads
come from the persisted backend artifact, with an application-owned filename and
Markdown attachment headers. A previous completed brief remains available while
refinement is unfinished, and the preview labels it accordingly.

All browser POSTs, including downloads, require the native session's CSRF token.
Issue operations require current event-read access and respect organization AI
opt-outs. Only the initiating user may continue or cancel a run; backend
revision checks prevent stale requests. Downloading rechecks current source
repository access as well as issue access. The unmodified
native Autofix sidebar remains gated; this is an owned Sentry-authenticated page,
not a claim that a custom runtime script enabled every native widget.

The page's **Project repositories** section lists existing links and available
organization repositories, and can link or unlink them. These operations reuse
the native Sentry repository serializers and mutations with native project
settings permissions. Linking requires a repository already installed through
Sentry's integration; it does not create another GitLab/GitHub credential store.
The backend's project configuration separately controls enabled repositories,
model profiles and read-only MCP tools.

## Routes and credential boundary

All issue API routes start with
`/api/0/organizations/<org>/issues/<issue>/stoopwatch/`:

- `start/`, `state/`, `continue/`, `cancel/`: browser/API proxy to the matching
  Python backend `/api/runs/` operation. Start and continue select the `hunch`
  capability with `investigate` or `refine` stages. Scope always comes from the
  authorized Sentry issue; callers cannot supply a replacement organization,
  project or group. Other capabilities and the former repair stages are refused.
- `brief/`: POST with `run_id`; downloads the latest completed `hunch.md` from
  backend `/api/runs/brief`. It requires current access, ignores any model-supplied
  filename or media type, and sends `private, no-store` and `nosniff` headers.
- `bridge/`: service-only POST with signed viewer JWT and exact-body HMAC.
  Fixed operations are `authorize`, `issue`, `event`, `repositories` and
  `repository`. The last additionally requires `repository_id` and current
  project Seer membership. No code mutation or publication operations are exposed.
- `dependencies/<root-repository-id>.git/<git-route>`: service-only smart-HTTP
  dependency fetch, with current signed viewer context, native Ed25519 root grant
  and `X-Scm-Git-Dependency`. Both grant formats match the existing Stoopwatch wire
  contract. Each request rechecks current issue access and root repository membership.
  The dependency proof binds the URL to the exact root grant and cannot extend its
  lifetime. Dependency pushes are refused.

Repository settings use `/api/0/projects/<org>/<project>/stoopwatch/repositories/`
(GET list, POST add) and its `<repository-id>/` child (DELETE unlink). They do
not expose native bulk replacement or delete the underlying organization repo.

Registered root Git and SCM API requests continue through the unmodified Sentry
SCM endpoints. The Python backend must call the scoped bridge before each such
operation; native SCM credentials alone do not establish the initiating user's
current project access. Enable Sentry's existing SCM Git endpoint feature as in
the supported deployment profile.

Dependency credentials come from active integrations in the same organization,
selected by exact origin/base path and account. Anonymous public dependencies are
supported. Redirects are not followed; ambient proxy/credential settings are not
inherited; native Sentry outbound-address controls remain. The native SCM stream
helpers supply their existing chunk size and connect/read timeouts, not a total
repository-size cap. Dependency Git URLs are normalized by the backend before
they reach the shim. Current Python source snapshots retain symlink and gitlink
semantics separately from the relay.

## Verification scope

`test_shim.py` sends real Django TestClient/DRF requests through the owned routes
with explicit Sentry authentication/model boundaries. It verifies session CSRF,
scope construction, access revocation, policy refusal, signature/body binding,
repository unlinking, authenticated Markdown downloads and safe presentation. `test_shim_dependencies.py` executes
the actual dependency proof/origin-selection functions with real Ed25519 keys and
explicit native service boundaries. These are not installed Sentry acceptance.
An installed pristine Sentry test must still verify middleware/SSO/viewer-context
propagation, actual integration refresh, streamed Git transport and native proxy
configuration. No production deployment is performed by these tests.

`node --test tests/test_shim_page.mjs` checks the page's control and download
behavior using a minimal DOM test fixture. It covers unfinished refinements,
safe text display, failed-stage retry, run ownership and server-owned downloads.
Node is a development-test tool only; the deployed service and shim do not need it.

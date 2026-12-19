# Sentry integration for Hunch

The **0.3.0a1** shim works with the matching Stoopwatch backend and the pinned
Sentry **26.11.0** native integration patch. The wheel alone does not enable the
native UI. Follow the [image and installation guide](../../../deploy/sentry/README.md).
Stoopwatch is independent of Sentry; Hunch is its investigation assistant, not a
claim of Seer feature parity. Internal `seer` names are compatibility contracts.

The patched native issue entry point opens **Hunch**. Sentry's own Autofix
endpoints dispatch investigations and refinements, maintain native run records,
and poll results. Hunch reports real progress, root-cause findings and proposed
fixes, and offers cancellation and Markdown download. It does not claim to edit
source, run checks or create pull requests. Unsupported repair/publication
requests are rejected explicitly. There is no separate investigation page or
second start/state/continue HTTP interface.

The source patch adds a narrow self-hosted opt-in and Hunch presentation. It does
not change Sentry's hosted mode, monkey-patch imported classes, or enable unrelated
AI features. This is custom integration code, not an official Sentry plugin API.
The shim adds no Sentry database tables; Sentry's existing run and integration
records remain authoritative on its side. Stoopwatch uses its own PostgreSQL DB.

## Settings from the issue panel

**Hunch settings** opens
`/stoopwatch/<organization-id-or-slug>/projects/<project-id-or-slug>/settings/?popup=1`
on the same Sentry origin. The direct URL works without popup mode too. Saving
notifies the opener to recheck setup; a blocked popup has a normal-link fallback.
Settings provide model/provider/credential selection, per-project and per-stage
profiles, instructions, read-only MCP selections and repository associations.
See the [configuration guide](../../../docs/configuration.md).

Project settings changes require native project write/admin permission;
organization model-profile changes require separate organization write/admin
permission. Readers see read-only forms. Credentials are write-only and encrypted
in backend PostgreSQL using `STOOPWATCH_SETTINGS_ENCRYPTION_KEY`. That key belongs
only in the backend. Settings use revisions to prevent lost updates, and protect
independent unsaved profile/project drafts. Normal saves never make model calls;
the explicit tool-calling diagnostic requires billing consent.

## HTTP boundaries

Browser requests use Sentry's existing session. All browser mutations, including
brief downloads, require its CSRF token. Scope comes from authorized Sentry
objects, not caller-supplied permission flags. AI opt-outs and current issue,
project and repository access are enforced. Only the run initiator with current
write permission can refine or cancel. Downloads recheck source access.

| Route | Owner and purpose |
| --- | --- |
| `/api/0/organizations/<org>/issues/<issue>/autofix/` | Native Sentry start/refine/state; not replaced by the shim |
| Same issue prefix + `autofix/setup/` | Shim combines actual native setup fields with Hunch readiness, actionable problems and a settings URL |
| `/api/0/organizations/<org>/seer/setup-check/` | Shim retains native organization quota fields and adds Hunch identity/capabilities |
| Same issue prefix + `stoopwatch/cancel/` | POST `{run_id, request_id, expected_revision}`; checks native run/issue association and proxies a stop update |
| Same issue prefix + `stoopwatch/brief/` | POST `{run_id}`; checks native run/issue association and downloads the latest completed `hunch.md` |
| Same issue prefix + `stoopwatch/bridge/` | Service-only evidence, authorization and native-mirror readiness operations |
| Same issue prefix + `stoopwatch/dependencies/<root-repository-id>.git/<git-route>` | Service-only fetch relay for submodules and skill dependencies |
| `/api/0/projects/<org>/<project>/stoopwatch/repositories/` | GET linked repositories, POST link; `<repository-id>/` DELETE unlinks |
| `/api/0/organizations/<org>/repos/` | Native Sentry GET lists available organization repositories for the settings picker |
| Same project prefix + `stoopwatch/settings/` | GET/POST project configuration |
| `/api/0/organizations/<org>/stoopwatch/model-profiles/` | GET/POST/DELETE organization profiles |
| Same organization prefix + `stoopwatch/model-setup/`, `model-catalog/` | GET provider forms and model metadata |
| Same organization profile prefix + `validate/`, `test/` | Explicit POST nonbillable validation or consented model diagnostic |

The private issue bridge permits only `authorize` (optional `write`), `issue`,
`event`, `repositories`, `repository` (repository ID), and `native_mirror` (native
run ID plus UUID). It verifies exact-body HMAC and signed human viewer identity,
then rechecks native permissions. Mirror readiness checks bind organization,
project, issue, numeric run ID and native UUID, so callback delivery waits for the
correct Sentry record. Settings have similarly scoped service-only authorization
bridges. Neither bridge grants source edits or publication.

The backend accepts Sentry's native Autofix feature requests under
`/v1/automation/agent/feature/run` and native state/batch reads, and sends
completion callbacks back to Sentry. The shim's small native setup/brief/stop extensions all share that
protocol adapter and the same durable Hunch queue. There is no `/api/runs/` API.
The signed HTTP helper propagates the current viewer; the backend verifies both
signature and viewer context. Sentry receives completion results through its
native internal Seer RPC endpoints, using the separate callback secret.

Downloads use an application-owned filename, Markdown attachment headers,
`private, no-store` and `nosniff`. Rendered findings are untrusted text/Markdown,
never executable HTML. An earlier completed brief remains available during
refinement; the panel distinguishes it from current work.

## SCM and credentials

Sentry retains integration OAuth/provider tokens and refresh logic. Registered
root repositories use native SCM RPC and fetch-only Git endpoints. Linking reuses
native Seer project-repository records and project settings permissions; it does
not create another provider credential store or delete organization repositories.
An unlinked or unavailable repository is not a hard prerequisite for issue-only
investigation; Hunch records missing source context.

The dependency relay uses current signed viewer context, an Ed25519 root grant
and `X-Scm-Git-Dependency`. Every fetch rechecks issue access and root membership.
The dependency proof binds its URL to that root grant and cannot extend its
lifetime. Credentials are selected from active same-organization integrations by
exact origin/base path and account. Anonymous public dependencies work too.
Redirects, ambient credentials/proxies and Git pushes are refused; Sentry's
native outbound-address policy and stream transport deadlines still apply.
There is no application repository-size cap. Recursive pinned checkouts and
symlink semantics are handled by the backend, not flattened by the relay.

Use the supplemental configuration from the image guide on all Sentry processes
that load these settings, including web and workers. It points `SEER_AUTOFIX_URL`
at the separate backend, enables viewer propagation and SCM Git, and preserves
existing key lists while adding request/callback/SCM credentials. Only Stoopwatch
receives the Git private key; Sentry receives its public key. Only the backend
receives model/MCP credentials and its database/encryption settings.

## Validation

Django/DRF tests exercise actual shim routes with explicit native authentication
and model boundaries: CSRF, current access, immutable scope, mirror binding,
setup truthfulness, settings conflicts and safe downloads. Dependency tests use
real Ed25519 keys and production relay policy. JavaScript tests and an isolated
browser fixture cover configuration behavior. These tests do not substitute for
an installed Sentry test of middleware/SSO, run mirroring, callbacks and real SCM
refresh/streaming. See [acceptance](../../../ACCEPTANCE.md) for exact evidence and
the remaining deployment checks.

# Sentry integration for Hunch

The **0.6.0a2** shim works with the matching backend and **stock Sentry 26.11.0**.
Install its separate wheel and supplemental configuration; no Sentry source,
compiled assets, templates or imported runtime functions are modified. Follow the
[installation guide](../../../deploy/sentry/README.md). Stoopwatch is independent
of Sentry; Hunch is its investigation assistant, not a claim of Seer feature parity.
Internal `seer` names are compatibility contracts.

The **native issue Autofix tab** renders Sentry's unchanged React analysis and
plan cards. The **native main Seer link** opens an explicitly branded Hunch hub
with recent runs, issue search and project settings. The script-extension hook
adds a separate Hunch attribution/tools panel and configuration/report popups.
Native coding actions prepare a Markdown handoff through the same API contract,
including command-palette actions and translated interfaces; no coding worker
or source edit is invented.

The configured Django template backend and client-config view set browser
`isSelfHosted=false` only for authenticated native issue/Seer documents. Stock
Sentry otherwise hides the issue tab even with `autofix-page`. Server mode stays
`SELF_HOSTED`, and browser `sentryMode`, `isOnPremise`, origins, users and permission
fields remain unchanged. Crossing that scope loads a fresh document. The extension
preserves self-hosted health alerts. Use its **Self-hosted diagnostics** link
before native **Unminify Code**: on AI-enabled documents, Sentry's own wizard
helper uses the shared browser flag and adds `--saas`. The diagnostics link opens
the ordinary self-hosted document, where the original instructions are correct.
Select the frame again there; Stoopwatch does not rewrite the native dialog. Mandatory native superuser setup and
Beacon-consent prompts retain the ordinary self-hosted document until completed.
This is explicit shim configuration, not a replacement template or runtime patch.

The shim's URLconf owns the Autofix start/state/setup handlers. These authorize
through native endpoint permissions and call **unchanged Sentry primitives**:
`enqueue_seer_run` creates native mirrors and queues dispatch transactionally;
`make_feature_run_request` continues the same native run; `fetch_run_status`
parses state through Sentry's `SeerRunState`. Native Seer RPC handles result and
completion callbacks. The hosted client's product-access constructor is not
used or changed. Hunch command identity is appended to the shim's own request
payload after validation by the stock Autofix payload model.

These are pinned internal contracts, not a stable upstream third-party API.
The native UI adapter handles `/organizations/<org>/...` and customer-domain
`/issues/...` routes using Sentry's published bootstrap organization identity.
Browser API/settings URLs preserve the organization slug. The backend Sentry
base URL must be an organization-neutral internal or canonical Sentry origin,
not an organization-specific customer domain: signed service bridge routes use
native numeric organization IDs. Navigation observes standard URL events (with
a URL-only fallback for older browsers), never native button text or DOM layout.
Stoopwatch preserves server deployment identity and does not claim unrelated AI products.
The shim adds no Sentry database tables; native run and integration records stay
in Sentry. Stoopwatch uses a dedicated PostgreSQL database. Hunch does not edit
source, run checks or publish changes. Native coding actions display the handoff
in the unchanged Code Changes card; its stock heading may still say the fix could
not be applied automatically. Unsupported product APIs are rejected explicitly.
The native Autofix tab shows the latest run. Saved-run selections use Hunch tools,
which send the exact native run UUID and never silently switch to the latest.

## Settings from the issue panel

Native project Seer settings links delegate to the owned settings page.
**Hunch tools → Settings** opens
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

Browser requests use Sentry's existing session. Browser mutations and the tools
page's brief download POST require its CSRF token. The native code card explains
how to open **Hunch tools → Download hunch.md**; stock Sentry Markdown does not
render links to extension-owned routes. Scope comes from authorized Sentry
objects, not caller-supplied permission flags. AI opt-outs and current issue,
project and repository access are enforced. Only the run initiator with current
write permission can refine or cancel. Downloads recheck source access.

| Route | Owner and purpose |
| --- | --- |
| `/api/0/organizations/<org>/issues/<issue>/autofix/` | Shim-owned start/refine/state adapter calling the unchanged native queue, transport, mirrors and state parser |
| `/organizations/<org>/issues/<issue>/autofix/` | Stock Sentry page and React tab; not shadowed by a shim page |
| `/stoopwatch/<org>/issues/<issue>/` | Owned Hunch tools/report popup |
| `/stoopwatch/<org>/`, native `/organizations/<org>/seer/automations/` | Owned Hunch organization hub launched from native Seer navigation |
| `/api/client-config/` | Native view subclass with the same scoped browser capability as the configured template backend |
| Same organization prefix + `seer/runs/`, `seer/explorer-chat/`, `seer/explorer-update/` | Authorized native run listing, issue-scoped continuation and interrupt; no arbitrary global chat |
| Same organization prefix + `seer/workflows/configs/`, `seer/workflows/runs/` and children | Explicit unsupported-capability response; never invokes a scheduled workflow |
| Same issue prefix + `summarize/` | Saved Hunch report in native issue-summary schema; no extra model call |
| Same issue prefix + `autofix/repos/` | Actual repositories inspected by this run, read-only |
| `/stoopwatch/assets/<asset>` | Packaged shim-only launcher, investigation and settings assets |
| Same issue prefix + `autofix/setup/` | Shim combines actual native setup fields with Hunch readiness, actionable problems and a settings URL |
| `/api/0/organizations/<org>/seer/setup-check/`, `onboarding-check/` | Self-managed availability and actual SCM state; no Sentry credit requirement or scanner capability |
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
completion callbacks back to Sentry. The shim's dispatch/setup/brief/stop handlers share that
protocol adapter and the same durable Hunch queue. There is no `/api/runs/` API.
The signed HTTP helper propagates the current viewer; the backend verifies both
signature and viewer context. Sentry receives completion results through its
native internal Seer RPC endpoints, using the separate callback secret.

Downloads use an application-owned filename, Markdown attachment headers,
`private, no-store` and `nosniff`. Rendered findings use sanitized Markdown with escaped HTML, safe links and no remote images. An earlier completed brief remains available during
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

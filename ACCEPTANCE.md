# Acceptance and release checks

This document separates local evidence from an installed Sentry deployment test.
Release **0.6.0a1** uses the separate shim and stock Sentry extension/Seer contracts.
No Sentry source modifications, replacement bundles or runtime monkey-patches
are allowed. No production Sentry or Kubernetes deployment is changed by these
checks.

## Local checks

The release checks cover:

- Native Autofix dispatch/state/stop/brief contracts and real PostgreSQL queue,
  request identity, revision, mirror correlation, callback delivery and leases.
- Investigation/refinement with real Git and PostgreSQL, recursive submodules,
  symlinks, large source, snapshot restoration and official locked skills.
- PydanticAI loops against local HTTP/provider/MCP fixtures, SDK provider
  discovery, model metadata and structured credentials.
- Django/DRF routes, session/CSRF boundaries, current permissions, run binding,
  pending native mirrors, setup truthfulness and safe downloads.
- Shim-owned launcher, investigation and settings JavaScript, plus an isolated
  headless browser using actual assets and synthetic API responses.
- **Unmodified pinned Sentry source**: native queue/mirror/dispatch primitives,
  payload and state models, completion stopping decisions, and the stock layout's
  script-extension hook with its native CSP nonce.
- **Installation integrity**: the wheel contains only the `stoopwatch_sentry`
  namespace and its metadata, no `.pth` files or dependency replacements. A
  wheel-install check verifies existing Sentry bytes stay unchanged. The sample
  image recipe copies only the shim package and has no source/asset overlay.

Local validation on **2026-12-19** for **0.6.0a1**:

- **725 Python tests passed, zero skipped**, including disposable PostgreSQL,
  unchanged-source oracles, native settings/overview/summary, evidence provenance,
  callback settlement, retention/cleanup races and wheel checks.
- **68 Node tests passed** for settings, reports, hub, navigation boundaries and
  the unchanged native summary consumer.
- The actual stock frontend browser workflow passed, including an unconfigured
  project exposing its settings and readiness message without dispatching a run.
- Separate Chromium checks passed for hub pagination, permissions, Markdown
  safety and light/dark/mobile presentation. Independent adversarial review
  findings were fixed and regression-tested.
- Backend and shim wheels built; Ruff, whitespace and documentation links passed.
  Final wheel-install checks passed after rebuilding the packaged UI changes.

The stock-asset browser check now exercises the actual native Autofix tab, start
and plan requests, native main Seer navigation, Hunch hub, code-action handoff,
settings, Markdown download, scoped navigation and preserved self-hosted alerts.
All 7,897 original distribution assets are hash-verified before the test. Browser
API responses are synthetic and external requests are blocked. Owned pages are
also checked in light/dark themes and at mobile widths.

No OCI image was built or deployed, and no live Sentry, Kubernetes cluster, real
model account or production database was used. Local browser servers and the
disposable PostgreSQL fixture were stopped after validation.

The OCI image and full Sentry deployment require separate acceptance. Source
oracle tests stub external framework/database/HTTP boundaries; local browser
fixtures stub API responses. Neither proves installed middleware, SSO, outbox
workers, completion callbacks and SCM access working together. Native callbacks
are acknowledged at the RPC boundary; Sentry can log/swallow internal hook
failures, and a lost HTTP acknowledgement can repeat notification effects.

## Review findings and resolution

The implementation was reviewed in repeated author and independent cross-review
rounds. The final independent review reported no further actionable correctness
defects in the reviewed scope; this is not a guarantee of defect-free software.

| Review focus | Findings closed |
| --- | --- |
| Native UI and history | Removed translated-button and header-DOM dependencies; selected historical UUIDs stay selected; lost admission polling cannot mistake an old selected run for a newly accepted one; handoff and retry states remain usable. |
| Native protocol and deployment | All native code/PR/agent request variants prepare a truthful Markdown handoff; changed native callable/state contracts are detected; scheduled execution is disabled; enabled conflicting native workflows are checked explicitly against the DB. |
| Delivery and persistence | Permanent callback errors and absent/failed mirrors stop retrying; operator settlement is fenced; retention/deletion races protect active work and snapshots; scratch reclamation requires ownership and released locks. |
| Evidence and privacy | Same-command inputs remain byte-identical; inspected-event identity drives summaries; cross-project traces are reauthorized on saved access; log project identity is bound and validated. |
| Complete regression suite | Existing test doubles were updated for new evidence callbacks, authoritative project metadata and selected-run query fields; production behavior was not weakened to accommodate mocks. |

The source-map wizard still requires the explicit **Self-hosted diagnostics**
view for correct self-hosted instructions. Native headings retain Sentry's Seer
wording, and its Markdown renderer does not link to unknown owned routes; Hunch
explains its actual behavior and uses Hunch tools for download/configuration.
These are documented integration boundaries, not hidden runtime overrides.

## Reproduce local checks

Install the locked environment with the `server`, `agent` and `test` extras.
Provide a disposable local PostgreSQL URL ending in `_test`; fixtures create and
drop uniquely named test databases. Do not use a production database. Set the
source path to the **unmodified** compatibility-pinned Sentry checkout. Do not
reuse a source tree patched by an earlier Stoopwatch release.

```sh
uv sync --locked --extra server --extra agent --extra test
uv build --wheel --out-dir dist
uv build --project shim --wheel --out-dir dist/sentry-shim
export STOOPWATCH_TEST_DATABASE_URL=postgresql://USER@127.0.0.1:PORT/stoopwatch_test
export STOOPWATCH_SENTRY_SOURCE=/build/sentry-26.11.0
export STOOPWATCH_SHIM_WHEEL="$PWD/dist/sentry-shim/stoopwatch_sentry_shim-0.6.0a1-py3-none-any.whl"
uv run --no-sync pytest -q
export STOOPWATCH_TEST_PYTHON="$PWD/.venv/bin/python"
# Native summary-consumer tests transpile a small unchanged upstream function:
export STOOPWATCH_TYPESCRIPT_MODULE=/tools/node_modules/typescript/lib/typescript.js
node --test tests/test_settings_page.mjs tests/test_hunch_page.mjs tests/test_hub.mjs tests/test_native_summary_ui.mjs
uv run --no-sync ruff check src shim tests
```

Provider fixture tests bind localhost ports; skills tests require ICU. Inspect
skips: database, pinned-source and built-wheel checks require the corresponding
environment variables. The native summary consumer requires the TypeScript module path above; without it,
its two Node checks explicitly skip. The source oracles execute selected unchanged native
functions with their service boundaries supplied by fixtures; they do not boot
Sentry. The source pin is a tested compatibility boundary, not a guarantee for
other Sentry releases. The shim image guide requires no Sentry frontend build.

The stock frontend browser check needs Playwright and the **original compiled
assets from the pinned upstream image**, not a rebuilt or edited bundle. It
verifies the full asset-tree digest before launching its own headless browser and
localhost fixture server, blocks external requests, and closes both on exit:

```sh
export STOOPWATCH_SENTRY_ASSETS=/build/stock/src/sentry/static/sentry
# Optional if Playwright is installed outside Node's normal resolution path:
export STOOPWATCH_PLAYWRIGHT_MODULE=/tools/node_modules/playwright/index.mjs
node tests/test_stock_sentry_browser.mjs
```

This checks the native Autofix tab and Seer navigation, actual start/plan request
shapes, Hunch handoff/hub, settings and Markdown download with synthetic responses. It also
exercises nonce-based `strict-dynamic` CSP, disables service workers in the test
context so request interception is complete, and checks unchanged server-mode
metadata plus browser capability restoration outside the native AI scope. It does
not require an installed Sentry service or make an LLM call. The separate
`tests/hunch_preview.py` fixture supports visual checks of investigation,
refinement and failure states using the actual owned popup assets.

A live provider probe is separate and billable. `stoopwatch probe-model --profile
NAME` validates tool calling without issue/source data. `tests/live_hunch.py`
exercises an investigation against disposable source; `--with-skill` also checks
an official skill load and supporting-file citation. These probes do not contact
Sentry, modify source or execute proposed verification commands.

## Installed-Sentry acceptance

Use an isolated Sentry installation/project, matching **0.6.0a1** backend and shim,
stock **26.11.0** source/frontend, and a dedicated backend database at schema 3 (model configuration schema 2).
Use the intended ingress, SSO/session middleware and custom image additions.
There is no automatic migration from earlier Stoopwatch state or settings.

1. Open an issue normally and select the actual native Autofix tab. Confirm the
   native main Seer entry opens Hunch's hub and native Seer settings open owned
   model configuration. Verify popup blocking leaves a usable destination. Check
   unchanged Sentry source/compiled assets and server SELF_HOSTED mode. Browser
   `isSelfHosted` is scoped false only on the documented AI surfaces; ordinary
   pages and source-map diagnostics retain true. Check health alerts, back/forward
   navigation, the explicit self-hosted diagnostics view/source-map wizard and organization AI opt-out.
2. With no configured model, open settings from that panel. Choose a provider,
   model and credentials; use **Save and use for this project**. Confirm popup
   save/close refreshes readiness and credential values never return to the UI.
   Check read-only users and project-vs-organization administrator permissions.
3. Link a disposable GitLab repository from project settings. Include a pinned
   private submodule, an in-workspace symlink, a large source file and a
   `skills-lock.json` entry. Confirm source/skill evidence and exact pins appear
   in the brief. An issue-only project must also be usable without repositories.
4. Start analysis and request a plan from the native Autofix tab. Verify actual native Sentry run records,
   progress polling, Hunch findings and complete `hunch.md`. Check that native
   result and completion-hook callbacks settle the run. No code-change or PR
   claim should appear. The native code-fix action must open the handoff, not
   submit unsupported work. Verify root-cause retry and native run selection too.
5. Refine twice on the same native run, including identical user guidance. Check
   distinct command request IDs, current revisions and an updated complete brief.
   Retry a failed transport request; it must not execute the same command twice.
6. Cancel active work, reject stale revisions, and revoke issue/repository access.
   Exports must recheck access. Disable Hunch during a run and verify cancellation
   and safe terminal state; saved source must not leak through status polling.
7. Interrupt the callback connection and restore it. Confirm safe error logs,
   visible delivery status and eventual native settlement without another model
   call. Restart a backend worker and test two replicas claiming work; a lost
   in-flight model call must not replay automatically.
8. Inspect STDOUT and the configured monitoring project for useful safe failures.
   Confirm logs and telemetry contain no prompts, model responses, event bodies,
   source or credentials. Validate the image's health checks and writable scratch
   volume under the intended Kubernetes security context.

A deployed end-to-end pass must record image digests, backend/shim versions,
Sentry source pin, project/issue/run IDs, model used and observed outcomes.
Until that evidence exists, local browser/protocol checks must not be
reported as a successful test of the running Sentry instance.

# Acceptance and release checks

This document separates local evidence from an installed Sentry deployment test.
Release **0.4.0a1** uses the separate shim and stock Sentry extension/Seer contracts.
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

Local results on **2026-12-19**, using the final **0.4.0a1** wheels:

- **489 Python tests passed, zero skipped**, with disposable local PostgreSQL,
  pristine pinned source and wheel-install checks enabled. Native dispatch,
  payload/state parsing, completion stopping decisions and scope auditing are
  exercised using unchanged upstream code with explicit fixture boundaries.
- **50 JavaScript tests passed** for configuration, investigation and the launcher.
- The actual stock compiled Sentry frontend passed issue launch → Hunch popup →
  settings popup → Markdown download → issue-list/second-issue/back navigation.
  All **7,897** distribution files matched the original asset-tree digest;
  `isSelfHosted` stayed true. Nonce/`strict-dynamic` CSP was enforced, service
  workers were blocked in the test context, and external traffic was blocked.
- The owned popup was visually checked at desktop/mobile widths and exercised
  through investigation, progress, completion and refinement with the previous
  report retained. Browser APIs/results were synthetic; no model call was made.
- Both wheels built; Ruff, whitespace and documentation-link checks passed.
  Independent review found no remaining blocking issue or core-mutation path.

No OCI image was built or deployed, and no live Sentry, Kubernetes cluster, real
model account or production database was used. Local browser servers and the
disposable PostgreSQL fixture were stopped after validation.

The OCI image and full Sentry deployment require separate acceptance. Source
oracle tests stub external framework/database/HTTP boundaries; local browser
fixtures stub API responses. Neither proves installed middleware, SSO, outbox
workers, completion callbacks and SCM access working together. Native callbacks
are acknowledged at the RPC boundary; Sentry can log/swallow internal hook
failures, and a lost HTTP acknowledgement can repeat notification effects.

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
export STOOPWATCH_SHIM_WHEEL="$PWD/dist/sentry-shim/stoopwatch_sentry_shim-0.4.0a1-py3-none-any.whl"
uv run --no-sync pytest -q
node --test tests/test_settings_page.mjs tests/test_hunch_page.mjs
uv run --no-sync ruff check src shim tests
```

Provider fixture tests bind localhost ports; skills tests require ICU. Inspect
skips: database, pinned-source and built-wheel checks require the corresponding
environment variables. The source oracles execute selected unchanged native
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

This checks stock issue rendering, the Hunch action, native SPA navigation,
popup/settings access and Markdown download with synthetic responses. It also
exercises nonce-based `strict-dynamic` CSP, disables service workers in the test
context so request interception is complete, and checks that Sentry remains
self-hosted. It does
not require an installed Sentry service or make an LLM call. The separate
`tests/hunch_preview.py` fixture supports visual checks of investigation,
refinement and failure states using the actual owned popup assets.

A live provider probe is separate and billable. `stoopwatch probe-model --profile
NAME` validates tool calling without issue/source data. `tests/live_hunch.py`
exercises an investigation against disposable source; `--with-skill` also checks
an official skill load and supporting-file citation. These probes do not contact
Sentry, modify source or execute proposed verification commands.

## Installed-Sentry acceptance

Use an isolated Sentry installation/project, matching **0.4.0a1** backend and shim,
stock **26.11.0** source/frontend, and a dedicated backend database at schema 2.
Use the intended ingress, SSO/session middleware and custom image additions.
There is no automatic migration from earlier Stoopwatch state or settings.

1. Open an issue normally. Confirm the Hunch action appears in the normal
   toolbar through the stock script-extension setting and opens the owned popup.
   Verify popup blocking offers a usable normal link. Sentry must retain its
   self-hosted identity, original source files and compiled asset hashes.
   Confirm organization AI opt-out still prevents investigations.
2. With no configured model, open settings from that panel. Choose a provider,
   model and credentials; use **Save and use for this project**. Confirm popup
   save/close refreshes readiness and credential values never return to the UI.
   Check read-only users and project-vs-organization administrator permissions.
3. Link a disposable GitLab repository from project settings. Include a pinned
   private submodule, an in-workspace symlink, a large source file and a
   `skills-lock.json` entry. Confirm source/skill evidence and exact pins appear
   in the brief. An issue-only project must also be usable without repositories.
4. Investigate from that popup. Verify actual native Sentry run records,
   progress polling, Hunch findings and complete `hunch.md`. Check that native
   result and completion-hook callbacks settle the run. No code-change or PR
   claim should appear.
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

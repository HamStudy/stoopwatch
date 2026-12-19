# Acceptance and release checks

This document separates local evidence from an installed Sentry deployment test.
Release **0.3.0a1** replaces the standalone issue workflow with native Sentry
integration. Previous release test counts do not establish acceptance for it.
No production Sentry or Kubernetes deployment is changed by these checks.

## Local checks

The release checks cover:

- Native Autofix dispatch/state/stop/brief contracts and real PostgreSQL queue,
  request identity, revision, mirror correlation, callback delivery and leases.
- Investigation/refinement with real Git and PostgreSQL, recursive submodules,
  symlinks, large source, snapshot restoration and official locked skills.
- PydanticAI tool loops against local HTTP/provider/MCP fixtures, current SDK
  provider discovery, model metadata and structured credentials.
- Django/DRF setup, settings, repository, bridge and download routes, including
  CSRF, current permissions, native run binding and revoked access.
- Configuration JavaScript and an isolated headless browser using real owned
  assets with synthetic API responses. These fixtures make no provider calls.
- The native frontend patch applied to the pinned Sentry source, targeted native
  component tests, TypeScript checking, and production asset compilation.
- Wheel contents and the source/frontend overlay manifest. A successful compile
  is not an OCI image build or deployed-Sentry test.

Local results on **2026-12-19**:

- **461 Python tests passed, zero skipped**, with disposable PostgreSQL and the
  patched Sentry source oracle enabled. This includes eight build-helper checks.
- After the final native run-ID allocation change, **86 affected persistence,
  workflow, configuration and native-contract tests passed** with real
  PostgreSQL, including concurrent initialization, exact numeric representation,
  restart continuity and native lifecycle/callback behavior.
- **32 settings JavaScript tests** and **209 native Sentry frontend tests** passed.
- Sentry TypeScript checking, changed-frontend lint, Python Ruff/undefined-name
  checks and source whitespace checks passed. Unified patch files retain their
  required blank-line context markers and are checked by actual patch application.
- Actual settings assets were exercised in an isolated headless browser: simple
  provider/model/key setup, Save and use, same-origin popup notifications,
  repository link/unlink, read-only permissions and mobile layout. The API was a
  synthetic fixture, not installed Sentry.
- Both **0.3.0a1** wheels built. Shim assets and package separation were verified;
  obsolete issue-page assets are absent.
- A clean Sentry production frontend build and verified overlay export completed
  (six Python runtime files plus compiled assets). The local build used **Node
  22.22.1 / pnpm 12.10.1**, with the explicit development override. The production
  instructions enforce upstream's Node **26.13.1** pin by default.

The OCI image was **not** built or deployed. No running Sentry, Kubernetes cluster,
real provider account or production database was used for these release checks.
Installed-Sentry acceptance below remains outstanding. Native callbacks are
acknowledged at the RPC boundary; Sentry can log/swallow internal hook failures,
and a lost HTTP acknowledgement can repeat native notification effects.

## Reproduce backend checks

Install the locked environment with the `server`, `agent` and `test` extras.
Provide a disposable local PostgreSQL URL ending in `_test`; the fixtures create
and drop uniquely named test databases. Do not use a production database.

```sh
uv sync --locked --extra server --extra agent --extra test
export STOOPWATCH_TEST_DATABASE_URL=postgresql://USER@127.0.0.1:PORT/stoopwatch_test
export STOOPWATCH_SENTRY_SOURCE=/build/sentry-hunch
uv run --no-sync pytest -q
node --test tests/test_settings_page.mjs
uv run --no-sync ruff check src shim tests
uv build --wheel --out-dir dist
uv build --project shim --wheel --out-dir dist/sentry-shim
```

Provider fixture tests bind localhost ports; the skills tests require ICU.
Tests skip database scenarios if the test URL is absent and pinned source
contracts if `STOOPWATCH_SENTRY_SOURCE` is absent, so inspect the skipped count.
The source contract tests execute Sentry's actual serializer, trigger, dispatch,
payload, continuation client, state models and stopping decisions with external
framework/database/HTTP boundaries stubbed. They do not start a Sentry service.
The native frontend build and validation commands are documented in the
[image guide](deploy/sentry/README.md). The source pin and patch input/output hashes
are part of the compatibility contract, not a guarantee for other Sentry releases.

A live provider probe is separate and billable. `stoopwatch probe-model --profile
NAME` validates tool calling without issue/source data. `tests/live_hunch.py`
exercises an investigation against disposable source; `--with-skill` also checks
an official skill load and supporting-file citation. These probes do not contact
Sentry, modify source or execute proposed verification commands.

## Installed-Sentry acceptance

Use an isolated Sentry installation/project, matching **0.3.0a1** backend and shim,
the patched/built **26.11.0** frontend, and a fresh backend database at schema 2.
Use the intended ingress, SSO/session middleware and custom image additions.
There is no automatic migration from earlier Stoopwatch state or settings.

1. Open an issue normally. Confirm its built-in Hunch entry point works on
   self-hosted Sentry without hosted-mode spoofing or the separate issue URL.
   Confirm organization AI opt-out still prevents investigations.
2. With no configured model, open settings from that panel. Choose a provider,
   model and credentials; use **Save and use for this project**. Confirm popup
   save/close refreshes readiness and credential values never return to the UI.
   Check read-only users and project-vs-organization administrator permissions.
3. Link a disposable GitLab repository from project settings. Include a pinned
   private submodule, an in-workspace symlink, a large source file and a
   `skills-lock.json` entry. Confirm source/skill evidence and exact pins appear
   in the brief. An issue-only project must also be usable without repositories.
4. Investigate from the built-in panel. Verify actual native Sentry run records,
   progress polling, root-cause card and complete `hunch.md`. Check that native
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
Until that evidence exists, local native component/protocol checks must not be
reported as a successful test of the running Sentry instance.

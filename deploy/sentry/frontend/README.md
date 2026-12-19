# Native Hunch integration

This source bridge puts Hunch in Sentry's existing issue sidebar, Autofix tab, and legacy drawer entrypoint. It uses the native Autofix start, continuation, state, and completion protocol. It shows native root-cause and solution cards alongside Hunch's saved evidence, proposed verification, and Markdown handoff. It does not expose code editing, test execution, PR creation, or unrelated hosted AI features.

The Python shim wheel **and this compiled overlay** are required. Installing the wheel in an unchanged Sentry image cannot change its compiled interface. No DOM injection or separate issue-page replacement is used.

## Build inputs

The patch is pinned to Sentry **26.11.0**, commit `c54c3cec809a38cc3a72d6a51e303f35b35b8b5e`. Use a clean checkout or extracted archive of that commit. Install Node from its `.node-version` (**26.13.1**) and pnpm from its `packageManager` (**12.10.1**). Git and Python 3.13 or newer are needed for the build helper. No database or running Sentry services are needed to compile the interface.

From the Stoopwatch checkout:

```sh
python deploy/sentry/frontend/apply.py apply --source ../sentry
```

From that Sentry source directory, install its locked dependencies using your normal package approval workflow:

```sh
pnpm install --frozen-lockfile
```

Back in Stoopwatch:

```sh
python deploy/sentry/frontend/apply.py build --source ../sentry
python deploy/sentry/frontend/apply.py export --source ../sentry --output dist/sentry-overlay
python deploy/sentry/frontend/apply.py verify-overlay --overlay dist/sentry-overlay
```

`apply` checks the pinned content of every modified file and build input, then applies the patch without fuzzy matching. It accepts an already completely applied patch and rejects partial patches or changed base files. `build` deletes only Sentry's generated `src/sentry/static/sentry/dist` directory, runs its production build, and records the source patch, tool versions, and every output hash. `export` requires that successful build receipt and unchanged source/output, preventing accidental export of old assets. A failed build leaves no valid receipt.

The exported directory contains the six changed Python runtime files under `src/sentry`, the entire compiled `src/sentry/static/sentry/dist`, and `stoopwatch-overlay.json`. It contains no development dependencies or configuration secrets. The image recipe in the parent directory installs this overlay and the shim wheel over the matching Sentry base. Before copying, a build can also check the runtime Python base:

```sh
python deploy/sentry/frontend/apply.py verify-overlay \
  --overlay dist/sentry-overlay --runtime-root /usr/src/sentry
```

If your custom image changes any of these six Python files, reconcile those changes against the pinned bridge explicitly; the verifier refuses to overwrite them silently. Other customizations are untouched. Build artifacts are version-specific and must be rebuilt when the bridge or Sentry pin changes.

## Interface behavior

`STOOPWATCH_ENABLED` adds an explicit bootstrap flag. Hunch honors the organization's AI opt-out, Sentry's existing session and issue permissions, and the shim's current project readiness. It does not pretend that a self-hosted installation is hosted Sentry. Hunch actions remain disabled until setup is ready; read-only users can view and download authorized findings.

Investigate starts native `root_cause`; Refine uses native `solution` with the existing run and a distinct UUID/revision for each intentional request. Continuation transport retries retain their command identity. Native Hunch artifacts carry canonical status, safe errors, availability, and report data. Polling continues while completion delivery to Sentry is pending. Cancellation and Markdown download use the shim's issue-scoped endpoints, which check native run ownership and issue binding.

Settings opens the same-origin Hunch configuration popup and refreshes readiness after saves or closing. The listener verifies both the origin and popup window. A blocked popup offers an ordinary settings link. Failed or active refinements keep the latest completed brief visible, explicitly labeled as previous completed output.

## Validation

The patch includes colocated React tests using Sentry's real hooks and mocked API boundaries. Run inside the patched Sentry checkout:

```sh
pnpm run typecheck
pnpm test-ci static/app/components/events/autofix/hunch/index.spec.tsx \
  static/app/components/events/autofix/useExplorerAutofix.spec.tsx \
  static/app/views/issueDetails/autofix/utils.spec.tsx
```

Stoopwatch's `tests/test_sentry_frontend_build.py` checks exact application, build failure receipts, stale-output rejection, export contents, and runtime-base checks. These are local validation steps; they do not deploy, start containers, or modify a Kubernetes cluster. A live Sentry acceptance test is still needed before treating a deployment as verified end to end.

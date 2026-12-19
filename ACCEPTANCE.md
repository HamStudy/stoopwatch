# Stoopwatch acceptance evidence

Updated **2026-12-19**. No existing Sentry deployment, Kubernetes workload or
GitLab project was changed. No Docker daemon, container build or VM was started.
PostgreSQL tests used a disposable native localhost process and isolated databases.

## Automated verification

For **0.2.0a3**, **408 Python tests passed, zero skipped**, plus **23 JavaScript UI tests**.
Ruff, Python compilation, JavaScript syntax and Git whitespace checks passed.
Both wheels built; the shim wheel contains its page assets, no backend package,
and no dependency declarations that could upgrade Sentry's environment. The image
recipe/configuration snippet received static checks only.

Coverage includes:

- Actual PydanticAI native provider HTTP/gRPC tool loops (including Google,
  Bedrock/Mantle, Azure, Groq, Mistral, Cohere, Hugging Face, OpenRouter, Cloudflare,
  xAI and gateway adapters), OpenAI Chat/Responses and Anthropic, read-only MCP,
  configurable report correction, validated citations, GLM failure reasons,
  cancellation, safe diagnostics and no hidden 50-request limit.
- PostgreSQL request deduplication, actor/scope binding, revisions, explicit
  retries, concurrent claims, cancellation and lease fencing.
- Chunked snapshots with ordered chunks, length/hash validation, cross-run
  rejection, cleanup, and metadata reads that do not load archive data.
- Four concurrent paused snapshot uploads with successful heartbeat and state
  operations; transfer cancellation rolls back uncommitted chunks.
- Investigate → refine → refine across process/store reconstruction, with one
  immutable source/skills/evidence archive per stage and separate agent state.
- Real recursive Git checkouts, nested and repeated submodules, symlinks, native
  SCM grant verification, fresh grants after spooling, and fetch-only transport.
- Skills-lock v1/v2 integrity, supporting files, Git/local/npm/well-known sources,
  matching installed `.agents/skills` reuse without network, and reuse of verified
  skills after their upstream source changes. Official Skills handles separate
  repository catalogs, untrusted instruction delivery and supporting resources;
  the generic source reader retains access to oversized/binary resources.
- PostgreSQL-backed organization profiles/project choices, cross-pod updates,
  stale revisions including delete/recreate, reference-safe concurrent mutations,
  encrypted organization-bound credentials, redacted responses/logs, and current
  enablement/repository authorization during execution.
- Real Django/DRF requests through the shim with explicit native Sentry boundaries:
  session/CSRF, current access, repository linking, safe preview and authenticated
  Markdown downloads. Settings routes add independent project/organization write
  permissions, current signed authorization, CSRF and immutable route scope.
  JavaScript behavior tests cover issue actions, provider-aware forms, credential
  changes, independent drafts, safe saves, catalog refresh and validation focus.

The independent review identified cancellation during threaded archive restoration
and database-pool starvation during concurrent transfers. Both were fixed and have
regressions. Review also consolidated stage definitions and clarified provenance.
The final targeted recheck found no remaining blocking issue; this is a review
result, not proof that the software has no defects.

The UI/skills review also found cancellation blocked after a project was disabled,
skill alias/canonical-name mismatches, ambiguous optional-name discovery and
recoverable official skill reads terminating at the SDK retry boundary. Each has
a regression. The independent skills reviewer repeated the original failure
cases successfully after the fixes, including binary-read recovery and correct
evidence hashes; the cancellation regression exercises the signed API and actual
PostgreSQL store while retaining current Sentry access and run ownership checks.

The model-setup review covered encrypted structured credentials, legacy envelope
and schema compatibility, immutable deployment-profile tests, current native
permissions, diagnostic deadlines and disconnect cleanup. It found and corrected
stale worker catalog metadata, credential-switch event ordering, save acknowledgment
handling, catalog refresh/source selection and disabled-control races.

An isolated headless Chromium session exercised the real settings assets against
`tests/settings_preview.py`, a localhost fixture with synthetic catalog/test
responses and fake credentials. Checks covered provider search, Coding Plan
endpoint selection, model selection, validation, explicit diagnostic consent,
profile saving, independent project/model drafts, discard guards, read-only
permissions and invalid-field keyboard focus. Desktop and 390-pixel mobile
screenshots were inspected; both model and project mobile views had no horizontal
overflow. Browser testing found native-fetch binding and validation-focus timing
bugs; both were fixed with regressions and rechecked in the browser. The browser
session and fixture servers were closed afterward.

The **0.2.0a4 backend** follow-up adds direct monitoring environment variables.
Its focused run passed **74 tests**: configuration/contracts plus actual stdio
MCP subprocess isolation. These cover both namespaced and standard Sentry names,
file/inline configuration, precedence, explicit disablement, DSN redaction and
service initialization through a mocked reporter. An independent review repeated
the 15 new monitoring tests successfully. No live telemetry or PostgreSQL process
was needed for this follow-up; the full 0.2.0a3 suite was not repeated.

## Large source and storage checks

A real Git fixture contains **2,201 files**, **39,970,090 source bytes** and a
**3,900,000-byte** file. It clones, snapshots and restores under a selected scratch
path, preserving contents and cleaning up normally. Separate recursive fixtures
verify pinned nested submodules and symlinks across restoration.

An explicit real-PostgreSQL check stored and restored **1,073,807,361 bytes** in
**129 chunks**, verifying the complete SHA-256. This exceeds the former single
PostgreSQL-value boundary. Its files and database were removed afterward. It
validates the storage path with a synthetic archive; it is not a performance
benchmark of a production monorepo.

Tool-level memory regressions exercise 32 MiB files and a generated 100,000-entry
directory stream. Small requested windows retain under 4 MiB of traced Python
allocations while preserving total lengths and hashes. Omitted window lengths
still request the complete output; the SDK's active model conversation also
remains in memory.

## Live model

The existing **Z.ai Coding Plan** account and **`glm-5.3-flash`** completed:

- Tool admission: **2 model calls, 1 tool call** with a random local-file value.
- Hunch investigation: **4 model calls, 3 tool calls**, producing a validated
  report and Markdown handoff from a **64,072-byte** disposable source file.
  Source remained unchanged; the report includes observed evidence, a proposed
  fix and acceptance criteria. No verification command was executed.

The first investigation exposed unsupported citation IDs. Citation checks now
return corrective feedback inside the tool loop; exhausted correction attempts
fail as `invalid_report`. The corrected live run passed. Credentials came from
an existing ignored local reference and were not committed or logged.

Model capacities came from models.dev's `zai-coding-plan` metadata: context
1,000,000 and output 131,072. These are observed catalog values, not application
defaults. Fixture/local tests do not call live Sentry or SCM services.

A subsequent **official Skills** live check used a repository-local
`skills-lock.json` to restore a skill and its supporting reference. GLM loaded
the skill through PydanticAI Harness, read and cited the supporting file, and
produced a validated brief: **4 model calls, 6 tool calls, 33,015 input tokens and
956 output tokens**. The **64,072-byte** source file remained unchanged. This
check also used disposable local source and did not contact Sentry or SCM.

The provider-aware settings API was then checked with the same live account:
an organization profile was saved through signed ingress, its credentials were
encrypted in a disposable PostgreSQL database, and a subsequent test used the
retained credential without resubmission. The native **Z.ai Coding Plan** profile
passed the verified tool round trip in **7,751 ms**, with **2 model calls, 1 tool
call, 841 input tokens and 36 output tokens**. The test emitted safe started/passed
activity events, returned no secrets and removed its scratch workspace. Its
database was dropped afterward. Sentry authorization was a fixture for this check;
it does not constitute installed-Sentry acceptance.

## Reproduce

Install the dependencies described in [README.md](README.md). Provide a PostgreSQL
role allowed to create disposable databases and a base database ending in `_test`:

```sh
export STOOPWATCH_TEST_DATABASE_URL='postgresql://USER:PASSWORD@HOST:PORT/stoopwatch_test'
uv run --no-sync pytest -q tests
uv run --no-sync ruff check .
node --test tests/test_shim_page.mjs tests/test_settings_page.mjs
```

Without the database variable, PostgreSQL tests skip; that is incomplete
acceptance. Node is a development-test dependency only.

The optional large-snapshot check uses approximately 2 GiB of temporary files and
removes its test database/files:

```sh
uv run --no-sync python tests/large_snapshot.py
```

Live checks are explicit and billable:

```sh
uv run --no-sync stoopwatch --config config.local.json probe-model --profile zai-coding
uv run --no-sync python tests/live_hunch.py --config config.local.json --profile zai-coding --output hunch.md
uv run --no-sync python tests/live_hunch.py --config config.local.json --profile zai-coding --with-skill --output hunch-with-skill.md
```

## Deployment validation still needed

- Pristine installed Sentry's middleware, SSO, viewer-context propagation and
  navigation. Django boundary tests are not installed-Sentry acceptance.
- Real GitLab/GitHub integration refresh and streamed repository/submodule access
  through the new shim in an installed Sentry instance.
- Building and running the service image and custom Sentry image, then validating
  the Kubernetes deployment. The supplied recipes/manifests were not deployed.
- Any production cutover or migration from the earlier TypeScript implementation.
  Stoopwatch intentionally uses a separate PostgreSQL schema and does not migrate
  existing runs automatically.

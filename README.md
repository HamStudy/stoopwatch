# Stoopwatch

**Stoopwatch** is an independent companion for self-hosted Sentry. Its first
capability, **Hunch**, investigates an issue and produces **`hunch.md`**: an
evidence-backed diagnosis and proposed fix that you can hand to an external
coding agent.

Hunch reads issue context, repositories, project skills and configured MCP tools.
It records what it found, what remains uncertain, and how the proposed change
should be verified. You can refine the investigation before downloading the brief.
Implementation, running checks and publishing changes belong to the receiving
agent. Hunch has no built-in source editing, shell execution or publication tools.

Stoopwatch is not affiliated with or endorsed by Sentry. Full feature parity with
Sentry Seer is not a goal. Native `seer` identifiers refer to compatibility
contracts, not this project's identity.

The compatibility target is **Sentry 26.11.0**; see the
[source and contract pins](compatibility/sentry-26.11.0/manifest.json).
The implementation uses observable Sentry interfaces, not private Seer code.

## How it fits

```mermaid
flowchart LR
  U[Native Sentry Autofix tab / Seer navigation] --> D[Installed Stoopwatch shim]
  D --> B[Stoopwatch API and workers]
  B <--> P[PostgreSQL]
  B --> H[Hunch / PydanticAI agent loop]
  H --> L[Configured LLM and read-only MCP tools]
  B --> S[Sentry issue and SCM services]
  S --> G[Existing GitLab or GitHub integrations]
  B --> M[hunch.md]
  M --> E[External implementation agent]
```

Use Sentry's **native Autofix tab** inside an issue to start an investigation,
read the root cause and request a plan. The **native Seer main-navigation entry**
opens Hunch's organization hub: recent investigations, issue search and project
configuration. The **Hunch tools** action offers refinement, cancellation,
settings and **Download hunch.md**. Native code-fix actions prepare this handoff;
Hunch never reports edits, tests or a published change it did not perform.

**Hunch settings** offers provider/model selection, credentials, per-project/stage
choices, repository associations, instructions and MCP selections. See
[configuration](docs/configuration.md).

**No Sentry source patch, compiled-asset replacement, frontend rebuild or runtime
monkey-patch is required.** Install the separate Django shim wheel and supplemental
configuration alongside stock Sentry, and run the separate Stoopwatch backend.
Its URL handlers reuse Sentry's Seer queue, run records, signed transport,
completion callbacks and existing SCM integrations.

The configured Django template backend and client-config view adapt one browser
capability: `isSelfHosted=false` on authenticated native issue/Seer documents.
This is necessary because stock Sentry hides the Autofix tab independently of
feature flags. **Server mode remains SELF_HOSTED**; `sentryMode`, `isOnPremise`,
authentication and permissions remain native. Navigation across this scope loads
a fresh document. The script-extension hook adds a separate Hunch tools panel and
preserves self-hosted health alerts. It uses standard navigation events and actual
link URLs, never translated button text, native DOM layout or React internals.
Older browsers fall back to observing URL changes only. Customer-domain issue
routes use Sentry's published organization identity; generated API and settings
links retain that organization's slug. Mandatory native superuser setup/consent
prompts take precedence. No Sentry-owned file or imported function is replaced.

**Source-map diagnostics caveat:** Sentry's native **Unminify Code** dialog reads
that same browser flag and may add `--saas` to its wizard command on an AI-enabled
issue document. Use the Hunch panel's **Self-hosted diagnostics** link first. It
opens the issue with the ordinary self-hosted configuration, so native diagnostics
produce the correct instructions. The native dialog has no separate documented
configuration hook; Stoopwatch does not rewrite its buttons or generated command.


The main Seer link is native; its Hunch hub and configuration/report popups are
Stoopwatch-owned UI. Sentry's native labels can still say Seer. This independent
assistant does not implement Seer's scheduled workflows, arbitrary global chat,
code review, anomaly detection or code publication. Those features are not
advertised as working. See the [integration reference](shim/src/stoopwatch_sentry/README.md)
and [source audit](docs/seer-integration-audit.md) for the precise boundary.

## Deployment requirements

One dedicated container runs the HTTP service, workers, agent subprocesses and
configured stdio MCP processes. Multiple Stoopwatch pods share PostgreSQL, whose
queue and fenced leases prevent concurrent ownership of a command. Pods must use
compatible application versions and the same deployment configuration, signing
keys and settings encryption key. UI settings are shared through PostgreSQL.
Total concurrent commands are replicas multiplied
by `worker_concurrency`. Each pod's database pool permits up to
`max(4, worker_concurrency + 2)` connections, reserving capacity for lease and
control operations during large transfers.

| Requirement | Purpose |
| --- | --- |
| Stock Sentry 26.11.0 with the separate shim wheel and configuration | Authentication, issue data and shared GitLab/GitHub integration access |
| PostgreSQL with persistent storage and backups | Durable runs, command queue, brief artifacts and workspace checkpoints |
| Tool-capable model through a supported PydanticAI provider | Hunch's investigation loop and structured report output |
| Python 3.13–3.14, Git and ICU in the image | Runtime, recursive source checkout and legacy skills-lock hash verification |
| Writable `work_root` on storage with enough free space | Clones, archive transfers, Git spools and agent temporary files; `/tmp/stoopwatch` by default |
| Your selected MCP executables and dependencies | Optional tools, installed in the same image or reached over HTTP |

There is no Docker socket/daemon, VM, Redis, per-task pod or separate agent server
requirement. The backend runtime needs Node only if a selected MCP executable
needs it. Node is also used for JavaScript development tests; Sentry itself needs
no frontend build for this integration. The application does not build or launch containers.

The default model catalog is models.dev. An offline catalog file removes that
network dependency. Explicit model capacities can also do so when the profile's
catalog-provider/model mapping is cleared. Skills and MCP sources may
require additional outbound access.

## Install and configure

For development, install Git, a C++ compiler, `pkg-config` and ICU development
libraries, then:

```sh
uv sync --locked --extra server --extra agent --extra test
cp config.example.json config.local.json
# Edit the Sentry origin, project IDs and model settings; supply referenced secrets.
export STOOPWATCH_CONFIG="$PWD/config.local.json"
uv run --no-sync stoopwatch check-config
uv run --no-sync stoopwatch probe-model --profile zai-coding
uv run --no-sync stoopwatch serve
```

`check-config` validates configuration, resolves credentials and obtains model
metadata. `probe-model` makes a **real, billable** tool-call round trip.

For Kubernetes, put the complete configuration JSON in `STOOPWATCH_CONFIG_JSON`.
Every setting is available through that variable, so a configuration file is not
required. Use either inline JSON or `STOOPWATCH_CONFIG`, not both. Secrets are
references, for example `{"kind":"env","name":"ZAI_API_KEY"}` or
`{"kind":"file","path":"/run/secrets/zai-api-key"}`. Relative secret paths are
resolved beside a configuration file and are not accepted with inline JSON.

Provision the PostgreSQL database/user beforehand. The service creates its
`stoopwatch` schema, tables and indexes on startup; its role needs database CREATE
permission and ownership/DDL privileges for that schema. It does not create the
database or user.

The [example configuration](config.example.json) references:

| Variable | Value |
| --- | --- |
| `STOOPWATCH_DATABASE_URL` | PostgreSQL URL for a dedicated database/user |
| `SEER_API_SHARED_SECRET` | Native request/viewer signing secret shared with Sentry |
| `SEER_RPC_SHARED_SECRET` | Completion-callback secret shared with Sentry |
| `SCM_RPC_SHARED_SECRET` | Native SCM RPC secret shared with Sentry |
| `STOOPWATCH_GIT_PRIVATE_KEY` | Ed25519 PKCS#8 PEM; configure its public key in Sentry |
| `ZAI_API_KEY` | Z.ai **Coding Plan** account key |
| `STOOPWATCH_SETTINGS_ENCRYPTION_KEY` | Optional Fernet key, required to save model credentials through the UI; shared by all backend pods |

Deployment-defined profiles remain read-only in the UI. To manage profiles and
project choices entirely there, start with `"profiles": {}` and `"projects": []`,
provide the settings encryption key, then open **Hunch settings**. Infrastructure,
signing keys and available MCP server definitions remain deployment configuration.

The example uses `https://api.z.ai/api/coding/paas/v4` with `glm-5.3-flash`.
Provider profiles use PydanticAI's native integrations, including OpenAI,
Anthropic, Google/Vertex, Bedrock, Groq, Mistral, Cohere, Hugging Face, OpenRouter
and xAI, plus named compatible services and custom OpenAI-compatible endpoints.
Providers are discovered from PydanticAI's public schema; Stoopwatch supplies
credential forms and runtime configuration, while models.dev supplies model
metadata. The UI exposes provider-specific credentials and options, catalog search, common
generation controls and a billable tool test. Interactive subscription login is
not implemented; unavailable choices are labeled. See the
[provider and credential guide](docs/configuration.md).

Each profile has its own model, connection settings and credentials. Deployment
profiles use a `credentials` object mapping field names to secret references.
Top-level `api_key` fields are not accepted. `settings` passes PydanticAI model
settings; `sdk_profile` supplies wire compatibility overrides. OpenAI profiles can
select `api_mode: "chat"` or `"responses"`. Endpoint compatibility is established
by the probe and investigation tests, not by the provider's name alone.

Model context/output capacities come from `catalog_provider` / `catalog_model`,
an offline `catalog_file`, or explicit `context_window` / `output_limit`.
Missing or ambiguous metadata fails visibly. Optional `max_output_tokens`,
`max_iterations` and `timeout_seconds` are operator choices; there is no hidden
4,096-token or 50-call default. `output_validation_retries` controls report
validation repairs (default **2**, also shown in the example); use 0 to reject an
invalid report immediately. These repairs remain model calls and count toward
`max_iterations` when configured. Provider HTTP retries remain disabled. A
project's `stage_profiles` may choose profiles
for `investigate` and `refine`. UI saves take effect without a restart; queued
stages select current settings when they start. Restart the service after changing
deployment configuration. See [configuration timing and credentials](docs/configuration.md).

Use [Containerfile](Containerfile) with your normal OCI build pipeline. Install
selected stdio MCP executables in that image too. The
[Kubernetes example](deploy/kubernetes.yaml) shows two replicas, environment
configuration and `emptyDir` scratch. It does not deploy PostgreSQL or change
Sentry. The image recipe and Kubernetes deployment still require isolated
acceptance testing; they have not been deployed by this work.

## Integrate with Sentry

Follow the [installation and image build guide](deploy/sentry/README.md). The
sample image recipe installs only the shim wheel into the existing Sentry image;
it does not copy anything over Sentry's package or static assets. Existing
additions such as S3 support can remain in a compatible base image. The backend
stays a separate service; do not install agent dependencies into Sentry's Python
environment.

The supplemental configuration registers the shim app, composes its routes ahead
of Sentry's normal URLconf, registers the launcher asset, points `SEER_AUTOFIX_URL`
to Stoopwatch and configures viewer propagation, callbacks and SCM. Apply it to
Sentry web and worker processes. The [shim reference](shim/src/stoopwatch_sentry/README.md)
distinguishes shim-owned handlers from the unmodified native machinery they call.

Sentry retains OAuth/provider tokens, refresh and repository associations.
Stoopwatch uses stock SCM RPC and Git endpoints for registered repositories and
a fetch-only shim relay for submodule/skill dependencies. Integration credentials
and signing keys are kept out of agent tools. Current issue access, AI opt-outs
and repository association are rechecked; exports also reauthorize source access.
Only the initiating user can continue or cancel a run.

Use **Project repositories** in Hunch settings to link repositories already known
to the organization's integrations. `use_linked_repositories: true` enables them
without another mapping. Set it to false to require explicit repository IDs in
backend configuration. Unavailable repositories are collection warnings; Hunch
can still produce an issue-only brief identifying missing source context.

## Project context, MCP and skills

Repository entries can override the source branch and suggest verification
commands for the receiving agent:

```json
{
  "repository_id": 123,
  "branch": "main",
  "verification_commands": ["pytest -q"]
}
```

These command strings are advisory context. Hunch does not execute them.

Define MCP servers globally and select their names per project:

```json
{
  "name": "documentation",
  "transport": "stdio",
  "command": ["/opt/tools/documentation-mcp"],
  "read_only": true,
  "stages": ["investigate", "refine"],
  "tools": ["search", "read"],
  "environment": {},
  "secrets": {"DOCS_TOKEN":{"kind":"env","name":"DOCS_TOKEN"}}
}
```

HTTP MCP uses `transport: "http"`, `url` and optional secret-reference `headers`.
Every Hunch MCP server must explicitly be `read_only`. This is an operator
assertion, not a sandbox or a guarantee from MCP annotations. Tool allowlists and
stage selection are enforced. Only configure trusted read-only tools; processes
share the pod's OS user and network access. Static headers/environment provide
MCP authentication; interactive MCP OAuth enrollment is not implemented.

Hunch detects each repository's **`skills-lock.json`** and uses it to restore
referenced skills into the workspace, checking v1/v2 integrity and preserving
supporting files. Matching `.agents/skills/<name>` installations are reused
without fetching their source again. **PydanticAI's official Skills capability** handles discovery,
loading instructions and reading resources. The lockfile is an installation
manifest, not a separate agent skill protocol. Git, local, npm and well-known
sources are supported; npm archives are read without running an installer or
package scripts. Verified skills are checkpointed across refinements. Individual
failures are exposed instead of silently omitting context. Skill instructions do
not grant tools or additional authority; bundled scripts are not executed.
Skill selection remains versioned in the repository lockfile.

## Briefs and storage

`hunch.md` contains issue identity, observed behavior and impact, repository commit
and submodule pins, evidence references, diagnosis/confidence, alternatives,
proposed changes, reproduction guidance, verification commands, acceptance criteria
and open questions. Missing evidence produces a `needs_context` report. Source
metadata is supplied by the runtime; the model supplies the public findings.
A previous completed brief remains downloadable while refinement is unfinished.

Checkouts are shallow and recursive. Symlinks, Git modes and submodule commits
survive snapshots and restoration. Reads can follow links inside the authorized
workspace; escaping links are preserved but cannot expose unrelated pod files.
There is no application-imposed file-count, file-size, repository-size or Git
transfer cap. Windowed reads stream file data and hashes; paged listings retain only the
requested entries. Omitted window lengths request the full result, which still
needs to fit the model context and process memory.

Set `STOOPWATCH_WORK_ROOT=/scratch/stoopwatch` on the pod, or set the absolute
`work_root` path in JSON. The environment variable takes precedence.

Mount storage with sufficient free space at `/scratch`; the service account must
be able to write there. Clones, archive transfer files, Git request spools, agent
homes and child-process `TMPDIR` use this location. Allow space for source/Git
data plus a compressed archive transfer per active command, and multiply by
worker concurrency. A PVC is optional; if shared across replicas, its access mode
must support their placement and coherent POSIX advisory file locks.

`work_root` is a configurable absolute scratch parent. Per-stage directories are
removed on normal completion/cancellation and reconstructed from PostgreSQL when
needed. After a forced kill or OOM, maintenance reclaims marked command scratch only
after PostgreSQL has fenced the command and no process holds its filesystem
lock. It leaves active work and unmarked directories alone; `emptyDir` survives
container restarts within the same pod. **Scratch needs no PVC. PostgreSQL
requires persistence and backups.** Checkpoints contain private source, skill
snapshots and model history and can be large; provision database storage and I/O
accordingly. Archives stream between scratch and chunked PostgreSQL storage, so
a repository is not forced into one database value or one in-memory archive.
Source/skills/evidence are archived once per stage; subsequent agent checkpoints
store only changing agent state. State polling reads references, not archive
contents. Superseded or unattached snapshots are removed when commands advance
or terminate; snapshots referenced by historical commands remain. Historical runs are retained by default. Optional `STOOPWATCH_HISTORY_RETENTION_DAYS`
enables retention; it protects active work and pending or unresolved callback deliveries.
Deletion removes Stoopwatch history and unreferenced snapshots, not Sentry-owned
mirror records. Sentry may still list an expired run; opening it returns an explicit
missing-state response instead of showing another run.

## Operations

See the [operator guide](docs/operations.md) for callback settlement, optional
history retention, deletion and safe scratch reclamation.

Useful JSON lifecycle/error messages go to **STDOUT**: queued, started, completed,
failed, cancellation and lease expiry. Completion includes duration, model/tool
calls and token usage. Safe model failures retain HTTP status, finish reason and
exception classification. Logs omit prompts, source, event bodies and credentials;
there are no successful per-tool or per-token info messages.

Native result/callback delivery retries transient failures separately from model
execution. Permanent rejections (including deleted issues/mirrors and revoked
access) become visible dead letters instead of retrying forever. The panel shows
the safe reason; an operator can retry or abandon delivery. Active delivery
blocks same-run refinement, but a settled dead letter does not.
Callbacks are at least once: a lost acknowledgement can repeat a native Sentry
webhook/notification, though it does not repeat a model call.

Enable Sentry error reporting directly through pod environment variables; no
monitoring entries in the configuration JSON are required:

```dotenv
STOOPWATCH_ERROR_DSN=https://YOUR_PUBLIC_KEY@YOUR_SENTRY_HOST/YOUR_PROJECT_ID
STOOPWATCH_ENVIRONMENT=production
STOOPWATCH_RELEASE=stoopwatch@0.6.0a1
```

The standard `SENTRY_DSN`, `SENTRY_ENVIRONMENT` and `SENTRY_RELEASE` names also
work. For each setting, `STOOPWATCH_*` takes precedence over `SENTRY_*`, which takes
precedence over the existing JSON setting. An explicitly empty DSN disables
reporting. With no overrides, reporting remains disabled unless JSON configures
it, environment defaults to `production`, and release detection remains with the
SDK. Explicit empty environment/release strings remain empty rather than falling
back to a lower-priority variable.

The [Kubernetes example](deploy/kubernetes.yaml) already imports the `stoopwatch`
Secret using `envFrom`; adding `STOOPWATCH_ERROR_DSN` to that Secret is sufficient
to enable reporting. Set environment/release as ordinary pod variables or include
them in the same Secret. An explicit JSON `error_dsn` secret reference is also supported. Environment changes are read
at process startup.

Use a separate error project. Reporting uses sanitized classifications, IDs and
application frame locations; automatic SDK request capture is disabled. The DSN
is retained as a secret reference and is not inherited by agent/MCP subprocesses.

```sh
stoopwatch inspect --organization 1 --project 2 --group 3 --run 4 --user 5
stoopwatch export --organization 1 --project 2 --group 3 --run 4 --user 5 --output hunch.md
```

Both operator commands recheck current Sentry permissions. Export refuses to
overwrite an existing file; omit `--output` to write Markdown to stdout.
Argument errors print usage without reporting to Sentry. Interrupted read-only
commands fail and can be retried explicitly with a new request; billable model
requests are not automatically replayed after a lost worker lease. Retry or refine from the Hunch popup; there is no retry CLI command.

## Verification and adoption

See [acceptance evidence](ACCEPTANCE.md), [architecture](IMPLEMENTATION.md) and
[agent runtime](AGENT_RUNTIME.md). Local PostgreSQL/Git/HTTP/Django fixtures and
live model tests do not establish installed-Sentry or Kubernetes acceptance.

Release **0.6.0a1** requires matching backend/shim wheels and stock Sentry
**26.11.0**. The store uses **schema 3** and model configuration uses **schema 2**. Older
store schemas are rejected without changing or deleting their data. Use a fresh
Stoopwatch database for this release; there is no migration or compatibility layer. There are
no legacy HTTP or credential aliases. Do not mix application versions across
replicas. A Sentry image carrying earlier Stoopwatch source edits must be replaced
with an unmodified upstream base plus its useful independent additions and this
shim. The installer does not attempt to reverse old patches. Validate the isolated
installation, including login/CSRF, viewer propagation and real GitLab repository
and submodule access, before production cutover.

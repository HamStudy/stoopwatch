# Stoopwatch

**Stoopwatch** is an independent companion for self-hosted Sentry. Its first
capability, **Hunch**, investigates issues and produces **`hunch.md`**: an
evidence-backed diagnosis and proposed fix for an external coding agent.

Hunch reads issue data, source repositories, project skills and configured
read-only MCP tools. It records evidence, uncertainty and suggested verification;
you can refine the investigation before downloading the brief. It has no built-in
source editing, shell execution, test execution or publication tools.

Stoopwatch is not affiliated with or endorsed by Sentry. Full Seer feature parity
is not a goal; native `seer` names identify compatibility interfaces, not this
project. The implementation uses observable Sentry interfaces, not private Seer code.

## Use it from Sentry

- **Native issue Autofix tab:** investigate, read the root cause and request a plan.
- **Native main Seer entry:** open Hunch's hub for recent runs, issue search and
  project configuration.
- **Hunch tools:** refine, cancel, configure the project or copy/download `hunch.md`.
  Native code-fix actions prepare this handoff; they do not edit or publish code.
- **Hunch settings:** choose providers, models and credentials; select models per
  project and stage; manage repository associations, instructions and MCP choices.
  Automatic model chains/fallback sequences are not implemented.

Source access reuses Sentry's GitLab/GitHub integrations; provider credentials stay
in Sentry. Checkouts are shallow and recursive, including submodules. Symlinks
inside the authorized workspace work; escaping links cannot expose pod files.
There are no application-imposed repository/file size or count caps; model
capacity, memory and storage still apply. Missing source can produce an issue-only
brief with explicit evidence gaps.

Repository **`skills-lock.json`** files restore verified skills and supporting
files, reusing matching `.agents/skills` installations. **PydanticAI's official
Skills capability** discovers and loads them. Skill scripts and suggested
verification commands are not executed. See [agent behavior](AGENT_RUNTIME.md).

## Integration and known limitations

**No Sentry source patches, replacement assets, frontend rebuilds or runtime
monkey-patches are required.** Install a separate Django shim alongside Sentry
and run Stoopwatch as a separate service. The shim uses Sentry's native Seer
queue, run records, signed requests, callbacks and SCM services. Its additional
panel uses `INJECTED_SCRIPT_ASSETS`; the hub and configuration/report pages belong
to Stoopwatch. Native labels can still say Seer.

To expose native Seer, the shim sets browser `isSelfHosted=false` on authenticated
issue/Seer pages. **Server mode remains SELF_HOSTED**, and authentication and
permissions remain native. This browser flag and the Seer contracts are internal,
version-sensitive interfaces—not a stable third-party plugin API. Validate
upgrades against the [compatibility pin](compatibility/sentry-26.11.0/manifest.json)
and [integration audit](docs/seer-integration-audit.md).

**Known source-map UI regression:** the normal **Unminify Code** wizard on these
pages reads the same flag, adds `--saas` to its suggested setup command and omits
self-hosted Symbolicator advice. **Server-side source-map processing is unchanged.**
Use **Self-hosted diagnostics** in the Hunch panel to open the issue in a separate
window with the true self-hosted flag and correct instructions. The native Seer
tab is unavailable in that window. This is a workaround; the ordinary wizard on
the AI-enabled page still gives incorrect hosting-specific guidance.

Scheduled workflows, global chat, code review, anomaly detection and code
publication are not implemented. Existing native Seer workflows must be disabled
before enabling the shim; its installation checks detect conflicts. Native
Autofix shows the latest run; exact historical runs open in Hunch tools.
Missing or expired backend history does not block a new investigation or require
deleting Sentry's run records.

## Deployment requirements

Release **0.6.0a3** targets stock **Sentry 26.11.0** and matching backend/shim wheels.

| Requirement | Notes |
| --- | --- |
| Sentry with the separate shim and supplemental configuration | Install in web and worker environments; preserve existing integration credentials. |
| Dedicated PostgreSQL database/user with persistence and backups | Stores settings, runs, briefs and checkpoints, including private source and model history. It can share Sentry's PostgreSQL server, but not its database/schema. |
| Tool-capable model supported by PydanticAI | UI provider/model discovery and models.dev metadata; custom compatible endpoints and offline catalogs are supported. |
| Python 3.13–3.14, Git and ICU | Backend runtime, recursive checkout and skills-lock verification. |
| Writable scratch with enough space | Set `STOOPWATCH_WORK_ROOT` or JSON `work_root`; default `/tmp/stoopwatch`. Size for concurrent clones and archive transfers. |
| Selected MCP executables/dependencies or HTTP endpoints | Optional, explicitly trusted read-only tools. Stdio processes run in the backend container. |

Each backend replica runs its service, workers, agent subprocesses and stdio MCPs
in one dedicated container. **No Docker daemon/socket, VM, Redis, per-task pod or
separate agent server is required.** Node is needed at runtime only if an MCP
requires it. MCP processes share the pod's OS user and network; the read-only
configuration is a trust assertion, not an OS sandbox.

Multiple replicas share PostgreSQL, application versions, configuration and keys.
Scratch can use per-pod `emptyDir`; a PVC is optional. Shared scratch requires
coherent POSIX file locks. Checkpoints restore work after scratch loss. History
is retained by default; optional retention and safe cleanup are documented in
[operations](docs/operations.md).

This release requires store schema **3** and configuration schema **2**. Existing
schema-3 stores can be reused; older schemas require a fresh Stoopwatch database,
with no migration. Replace any
Sentry image carrying earlier source patches with a stock base plus the shim and
compatible independent additions.

## Install and configure

1. Provision PostgreSQL and the backend's writable scratch volume.
2. Build the backend using [Containerfile](Containerfile) and your OCI pipeline.
   Install selected stdio MCPs in that image. The [Kubernetes example](deploy/kubernetes.yaml)
   provides two replicas and `emptyDir`; it does not provision PostgreSQL or modify Sentry.
3. Supply [deployment configuration](docs/configuration.md#deployment-configuration)
   through `STOOPWATCH_CONFIG_JSON` or a file named by `STOOPWATCH_CONFIG`.
   [config.example.json](config.example.json) includes the required secret references
   and a Z.ai Coding Plan profile. Infrastructure/signing keys remain deployment secrets.
4. Follow the [Sentry installation and image guide](deploy/sentry/README.md) to
   install the shim, load its configuration in web/workers and run compatibility checks.
5. Open **Hunch tools → Settings** to select a provider/model and enter credentials.
   For UI-managed profiles, start with `"profiles": {}` and `"projects": []`, and
   provide the same `STOOPWATCH_SETTINGS_ENCRYPTION_KEY` to every backend pod.
   Model credentials are stored encrypted in PostgreSQL; deployment-defined
   profiles remain read-only in the UI. Back up the encryption key separately.

See the [configuration guide](docs/configuration.md) for providers, endpoints,
credential forms, stage choices, repository options and MCP setup. Model
capacities come from metadata or explicit settings, not guessed defaults.
Catalog, skill and MCP sources may require outbound access; an offline catalog
removes the models.dev dependency. Interactive subscription sign-in and MCP OAuth
enrollment are not implemented.

For local development, install Git, a C++ compiler, `pkg-config` and ICU development
libraries, then supply the database and secrets described in the configuration guide:

```sh
uv sync --locked --extra server --extra agent --extra test
cp config.example.json config.local.json
# Edit your Sentry origin, projects and model settings.
export STOOPWATCH_CONFIG="$PWD/config.local.json"
uv run --no-sync stoopwatch check-config
uv run --no-sync stoopwatch serve
```

Configuration checks are nonbillable. The optional `stoopwatch probe-model --profile
zai-coding` and UI tool tests make **real, billable model calls**.

## Operations and validation

Useful lifecycle/error JSON goes to **STDOUT**, including completion usage totals.
Logs omit prompts, source, event bodies and credentials. Enable sanitized Sentry
error reporting with pod environment variables:

```dotenv
STOOPWATCH_ERROR_DSN=https://YOUR_PUBLIC_KEY@YOUR_SENTRY_HOST/YOUR_PROJECT_ID
STOOPWATCH_ENVIRONMENT=production
STOOPWATCH_RELEASE=stoopwatch@0.6.0a3
```

Callbacks retry independently of model execution; permanent failures need operator
settlement. A lost callback acknowledgement can repeat a native notification.
Interrupted model calls are not automatically replayed. See [operations](docs/operations.md)
for monitoring, inspect/export commands, delivery recovery, retention and storage sizing.

**Installed-Sentry and Kubernetes acceptance remains outstanding.** Local tests
against PostgreSQL, Git, model fixtures and unchanged Sentry source/frontend do
not prove a deployed system. Before production use, validate an isolated
installation with real login/CSRF, GitLab/submodules, callbacks and multiple replicas.

See [test evidence and acceptance](ACCEPTANCE.md), [architecture](IMPLEMENTATION.md),
[agent runtime](AGENT_RUNTIME.md) and the [shim reference](shim/src/stoopwatch_sentry/README.md).

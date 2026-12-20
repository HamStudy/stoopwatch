# Configure Hunch from Sentry

Open **Hunch tools → Settings** from Sentry's issue page, or visit
`/stoopwatch/<organization-id-or-slug>/projects/<project-id-or-slug>/settings/`
on your Sentry host. The shim supplies this page using your existing Sentry
session. Both the shim and backend recheck current Sentry permissions for requests.

Project settings use Sentry's native project-settings permissions. Organization
model profile changes require organization write/admin access. Read-only users
can inspect permitted settings without gaining the ability to save them. Sentry's
AI opt-out and source-access checks still apply.

## Model profiles and endpoints

Use **Models & credentials** to create a reusable organization profile:

1. Search for a provider. Its form supplies the appropriate endpoint, API mode,
   credentials and connection options.
2. Browse or search the model list. Detected limits and tool support are shown as
   information; ordinary setup has no editable capacity or catalog-ID fields.
   Use **Use a custom ID** for local models, deployment names,
   inference-profile IDs and other identifiers not listed in the catalog.
3. Enter credentials. Ordinary hosted models need only provider, model and
   credentials; the profile name is suggested automatically. Optional endpoint,
   generation and budget controls are under **Advanced options**. Required cloud
   options remain visible when the selected provider needs them.
4. Use **Check configuration** for nonbillable validation, or explicitly confirm
   **Test connection & tools** for a real, billable tool-calling round trip.
5. For initial setup, choose **Save and use for this project** to save the profile
   and enable the project together. Otherwise save it and select it in **Project
   setup** as a default or stage override. Testing does not save edits or send
   issue/repository data. Saving never makes a model call.

Provider discovery comes from the installed PydanticAI package's public
[`AgentSpec` schema](https://pydantic.dev/docs/ai/agent-spec/#models-with-a-configured-provider).
This lists the installed providers supported by SDK agent specifications; it is
not an exhaustive list of every specialized SDK interface. The form and backend
share that inventory, with aliases grouped by adapter.
Stoopwatch adds credential forms, endpoint presets and runtime configuration;
these are not fully described by the SDK schema. Newly discovered adapters that
still need Hunch support appear as unavailable with an explanation. Missing SDK
dependencies are also identified before a profile can be used. Install the
`agent` extra in the Stoopwatch image; discovery requires no credentials or
network access. Distinct endpoint variants remain separate selectable profiles.

Native model families include
OpenAI Chat/Responses, Anthropic, Google Gemini/Vertex, Amazon Bedrock, Groq,
Mistral, Cohere, Hugging Face, OpenRouter, xAI, Cloudflare Workers AI,
Google Interactions, Bedrock Mantle and Pydantic AI Gateway. Named compatible
services such as Z.ai Coding Plan have endpoint presets; **OpenAI-compatible endpoint** covers
custom gateways. Local Ollama/vLLM and compatible endpoints can explicitly select
no authentication. Every chosen model still needs tool calling; being in a
provider's catalog is not a substitute for the live test.

The provider picker also explains unavailable choices. Decision-only APIs that
cannot generate the brief are incompatible with Hunch; embedding and realtime
APIs are outside its text investigation workflow. Interactive ChatGPT, Codex and
GitHub Copilot subscription sign-in is marked unavailable. This release does not implement their login/token-renewal flows.
Cloud credentials are explicit: Vertex accepts service-account JSON or an API
key; Bedrock and Mantle accept API keys or AWS access keys with an optional
session token; Azure accepts an API key or Entra token. Temporary AWS/Entra credentials need replacement when
they expire. Browser configuration cannot select arbitrary server files, cloud
profiles or environment-variable names.

Model names, tool-calling capability, context and output capacities come from
[models.dev](https://models.dev), or the configured offline catalog file. The SDK
provider inventory and model catalog have separate purposes: a catalog entry does
not prove a runtime adapter or authentication flow is implemented. Saving,
checking and starting a stage resolve fresh metadata, so a saved
model is not stranded behind another pod's old catalog snapshot. Browsing reuses a
local snapshot until refreshed. A custom model can map to a catalog entry or
supply its documented context and output capacities. There is no guessed capacity fallback. Azure's deployment
name remains separate from its underlying catalog model. Catalog failures are
visible, and custom configuration remains available while the catalog is offline.

Custom IDs are looked up automatically when recognized. For an alias or unknown
model, choose its underlying model from the list, or choose **Enter documented
limits** and enter the provider's context/response limits. Manual mode removes
catalog dependencies; these fields describe model capabilities, not Hunch budgets.
The UI never asks you to type catalog provider/model IDs. Azure's request deployment
name is preserved when selecting its underlying model.

Profiles created here belong to the current organization. Profiles supplied in
the deployment JSON are visible but read-only and cannot be shadowed by UI names.
Their tests use the saved configuration; the browser cannot redirect a deployment
credential to a different endpoint. A selected profile cannot be deleted until
project references to it are removed. Saving validates configuration and model
capacity without making a billable model call.

Credentials are write-only. Blank fields retain saved credentials for the same
provider and authentication mode; enter a replacement or explicitly clear an
optional credential. Switching provider or authentication mode requires the new
credentials. Stored values and deployment secret-reference paths never return
to the browser. Unsaved model and project drafts remain separate; switching
profiles, discarding or reloading asks before losing changes.

The diagnostic shows its timeout and model-call allowance before consent. Those
limits apply only to the test, not investigations. It reports safe errors and
usage, never provider response bodies or credentials. The `probe-model --profile`
CLI uses the same tool-test implementation for deployment-defined profiles; it
does not look up organization profiles in PostgreSQL. CLI flags `--timeout-seconds`
and `--max-iterations` override diagnostic limits. Otherwise explicit profile
values apply, with 60 seconds and 3 model calls as diagnostic defaults; the CLI
prints the effective limits. These are not investigation limits.

## Project choices

Each project can set:

- Whether Hunch is enabled and its default model profile.
- Optional model profile overrides for **Investigate** and **Refine**.
- Persistent investigation instructions.
- MCP servers selected from deployment-defined, read-only servers.
- Whether to use all Sentry-linked repositories, or only explicitly selected IDs.
- Per-repository branch overrides and advisory verification commands for the brief.

Repository associations themselves are managed by **Project repositories** in
this settings screen, using Sentry's native repository integration records.
An explicit ID does not grant access to an unlinked or unauthorized repository.
Verification command strings are suggestions for the receiving implementation
agent; Hunch does not execute them. Repository `skills-lock.json` selects skills;
there is no second UI-managed copy of the skill list.

A project without deployment or database configuration starts disabled. To
bootstrap everything in the UI, deployment JSON can contain `"profiles": {}` and
`"projects": []`. Create an organization model profile, then select it and enable
the project. The UI currently selects one model per stage; it does not configure
automatic model chains or fallback sequences.

## Persistence and timing

UI records live in the backend's `stoopwatch` PostgreSQL schema. They override deployment project defaults and survive pod restarts.
Every backend pod reads the shared database; no settings cache or extra service
is needed. Keep deployment defaults consistent across pods.

Saves use revisions. If another administrator saved first, reload and reapply
your changes rather than overwriting theirs. Profile deletion and project
selection are serialized per organization to protect references across pods.

Queued stages use current settings when they start. A running stage keeps its
selected model and instructions; subsequent refinements pick up changes.
Project enablement and repository authorization are rechecked at checkpoints and
export. Disabling a project is therefore more than hiding its start button.
An initiating user with current Sentry access can still cancel an active request
after Hunch is disabled; cancellation does not grant access to saved artifacts.
Deployment configuration changes still require a service restart.

## Credential encryption in Kubernetes

To save model credentials through the UI, give **every Stoopwatch backend pod** the
same `STOOPWATCH_SETTINGS_ENCRYPTION_KEY`. Generate it once in a trusted terminal
with the installed backend environment:

```sh
uv run --no-sync python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Store the result in your secret manager/Kubernetes Secret. The
[deployment example](../deploy/kubernetes.yaml) imports the `stoopwatch` Secret
through `envFrom`, so a key with this environment-variable name reaches each pod.
The Sentry shim does not need the encryption key. Alternatively, set
`settings_encryption_key` to an environment or file secret reference in deployment
JSON. The explicit reference takes precedence over the conventional variable.

The backend uses authenticated Fernet encryption and binds encrypted credentials
to their organization and profile name. Without the encryption key, deployment
profiles and project selection still work, but new UI credentials cannot be saved
and stored credentials cannot be decrypted for execution.

Back up the key separately from the database and retain it for database restores.
Losing it requires re-entering the saved model credentials. **Replacing the variable
alone does not rotate existing ciphertext.** This version has no rotation command;
planned rotation requires re-encrypting existing values or replacing every saved
credential under the new key, coordinated across all pods. Fernet's key-management
requirements are described in the [cryptography documentation](https://cryptography.io/en/latest/fernet/).

Infrastructure secrets, Sentry signing/SCM configuration, database access, scratch
storage and MCP executable/endpoint definitions remain deployment concerns. UI
profile credentials are stored encrypted in PostgreSQL; endpoint and generation
settings are ordinary nonsecret configuration and must not contain credentials.

## Release and popup behavior

Use matching **0.6.0a3** backend and shim wheels with stock Sentry **26.11.0**
and the supplemental configuration. No Sentry source patch or frontend rebuild
is required. Store schema 3 and model-configuration schema 2 are required; existing
schema-3 stores can be reused. Older schemas are rejected without migration and
need a fresh Stoopwatch database. There is no legacy credential envelope or
top-level `api_key` alias. All replicas must use the same release, configuration
and encryption key.

When opened from Hunch, settings runs in a same-origin popup. An acknowledged
save notifies only its opener; no credential values are included. The Hunch
popup rechecks readiness after saves and when the popup closes. If popups are
blocked, the popup offers a normal settings link. Unsaved changes are protected
when closing, reloading or switching profiles. The standalone settings URL above
also works. Investigation runs in the native issue Autofix tab. The main Seer navigation
opens the Hunch hub; no separate bookmark is required.


The Hunch tools panel is separate from Sentry's React layout. Its settings and
report links open ordinary same-origin pages, with a normal navigation fallback
when a popup is blocked. The native Seer navigation loads the Hunch hub through
the composed server route; it does not depend on button wording or page markup.

Selecting a recent investigation opens that exact saved run in Hunch tools. The
native Autofix tab displays the issue's latest run; historical selection is kept
in the owned page and sent as the native run UUID on each state request. Starting
a new investigation changes that selection explicitly. A saved run with missing
backend state is explicitly marked unavailable rather than silently displaying a
different run. **New investigation** remains available when current setup and
permissions allow it. The latest native Autofix view also permits a fresh start
when its backend state is gone; no Sentry row deletion is required.
Permission failures and service outages remain errors, not permission to start
another run.

**Copy Markdown** beside **Latest findings** copies the complete authorized
`hunch.md` export, including evidence and verification details. **Download report**
saves the same Markdown as `hunch.md`. Both can use the previous completed brief
during refinement and recheck current access. If the browser denies clipboard
access, use **Download report**.

For source-map setup, open **Self-hosted diagnostics** in the Hunch panel before
using Sentry's **Unminify Code** action. The AI-enabled document's scoped browser
flag also affects Sentry's wizard command; the diagnostics view restores the
normal self-hosted flag and instructions without rewriting the native dialog.


## Kubernetes storage and maintenance

Infrastructure configuration remains deployment-owned. `STOOPWATCH_WORK_ROOT`
overrides the absolute JSON `work_root` path. Optional
`STOOPWATCH_HISTORY_RETENTION_DAYS` enables history deletion; no history expires
by default, and an empty value disables it. `STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS`
controls the sweep cadence (default 300 seconds). These settings do not limit
repository size or investigation length. See [operations](operations.md) for
protected active runs, callback settlement and scratch filesystem requirements.

Set `sentry.base_url` to an organization-neutral Sentry origin reachable from the
backend, normally its canonical host or internal ingress. Browser customer-domain
routes use organization slugs; service/SCM paths use numeric IDs and must not be
sent through an organization-specific customer-domain host.

## Deployment configuration

Supply the complete configuration through `STOOPWATCH_CONFIG_JSON`, or point
`STOOPWATCH_CONFIG` at a JSON file; use one, not both. Every JSON setting is
available through the inline variable, so Kubernetes does not require a config
file. Start from [config.example.json](../config.example.json).

Deployment secrets use references such as `{"kind":"env","name":"ZAI_API_KEY"}`
or `{"kind":"file","path":"/run/secrets/zai-api-key"}`. Relative secret paths
resolve beside a configuration file and are not accepted with inline JSON.

The example references these backend variables:

| Variable | Value |
| --- | --- |
| `STOOPWATCH_DATABASE_URL` | PostgreSQL URL for a dedicated database/user |
| `SEER_API_SHARED_SECRET` | Native request/viewer signing secret shared with Sentry |
| `SEER_RPC_SHARED_SECRET` | Completion-callback secret shared with Sentry |
| `SCM_RPC_SHARED_SECRET` | Native SCM RPC secret shared with Sentry |
| `STOOPWATCH_GIT_PRIVATE_KEY` | Ed25519 PKCS#8 PEM; configure its public key in Sentry |
| `ZAI_API_KEY` | Z.ai Coding Plan account key for the example profile |

`STOOPWATCH_SETTINGS_ENCRYPTION_KEY` additionally enables UI-managed credentials;
see [credential encryption](#credential-encryption-in-kubernetes). Infrastructure
secrets and available MCP server definitions remain deployment configuration.

Provision the database and user beforehand. The service creates its `stoopwatch`
schema, tables and indexes on startup; its role needs database CREATE permission
and ownership/DDL privileges for that schema. It does not create the database or
user. Use a dedicated database, even if sharing Sentry's PostgreSQL server.

The example's `zai-coding` profile uses `https://api.z.ai/api/coding/paas/v4`
with `glm-5.3-flash`. Each profile has its own model, endpoint and `credentials`
object mapping credential fields to secret references. Top-level `api_key` is not
accepted. `settings` passes PydanticAI generation settings; `sdk_profile` supplies
wire compatibility overrides. OpenAI profiles select `api_mode: "chat"` or
`"responses"`. Use the live probe to establish endpoint/tool compatibility, not
the provider name alone.

Model context/output capacities come from `catalog_provider` / `catalog_model`,
an offline `catalog_file`, or explicit `context_window` / `output_limit`. Clear
the catalog mapping when using explicit capacities to avoid catalog access.
Missing or ambiguous metadata fails visibly. Optional `max_output_tokens`,
`max_iterations` and `timeout_seconds` are operator choices; there is no hidden
4,096-token or 50-call cap. `output_validation_retries` defaults to **2**; set it
to 0 to reject an invalid report immediately. Repairs count toward configured
model-call limits. Provider HTTP retries are disabled. See
[runtime limits](../AGENT_RUNTIME.md#capacity-and-evidence-tools).

`stoopwatch check-config` validates deployment configuration, resolves credentials
and obtains model metadata without a model call. `stoopwatch probe-model --profile
zai-coding` makes a real, billable tool-call round trip. Restart the service after
changing deployment configuration; [UI save timing](#persistence-and-timing)
differs.

## MCP servers

Define servers in the deployment's `mcp_servers` list and select their names per
project in Hunch settings. For example:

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
Static headers/environment provide authentication; interactive MCP OAuth
enrollment is not implemented. Install stdio executables and dependencies in the
backend image. Skills and MCP sources may need additional outbound access.

Every server must explicitly be `read_only`. This is an operator assertion, not
a sandbox or a guarantee from MCP annotations. Tool allowlists and stage choices
are enforced, but processes share the pod's OS user and network. Configure only
trusted read-only tools. See [agent runtime](../AGENT_RUNTIME.md) for process,
credential and tool-namespace boundaries.

## Repository options

`use_linked_repositories: true` uses repositories associated through Sentry
without another mapping. Set it to false to require explicit repository IDs.
Entries may override branches and suggest verification commands:

```json
{
  "repository_id": 123,
  "branch": "main",
  "verification_commands": ["pytest -q"]
}
```

Commands are advisory context for the receiving agent; Hunch does not execute
them. Missing repositories produce collection warnings and can leave an
issue-only brief with explicit evidence gaps. Source access is still authorized
through Sentry; an explicit ID grants no access by itself.

# Configure Hunch from Sentry

Open **Hunch settings** from a Stoopwatch issue page, or visit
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
2. Browse or search the model catalog. Entries show context/output capacities
   and tool support. Use **Custom model ID** for local models, deployment names,
   inference-profile IDs and other identifiers not listed in the catalog.
3. Enter credentials, then adjust optional generation settings or execution
   budgets. Common settings have dedicated controls; additional SDK settings and
   compatibility overrides remain available under advanced settings.
4. Use **Check configuration** for nonbillable validation, or explicitly confirm
   **Test connection & tools** for a real, billable tool-calling round trip.
5. Save the profile, then choose it in **Project setup** as the default or a stage
   override. Testing does not save edits or send issue/repository data.

The form and backend share one provider registry. Native model families include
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

The model catalog comes from the configured models.dev source or offline catalog
file. Saving, checking and starting a stage resolve fresh metadata, so a saved
model is not stranded behind another pod's old catalog snapshot. Browsing reuses a
local snapshot until refreshed. A custom model can map to a catalog entry or
supply its documented context and output capacities. There is no guessed capacity fallback. Azure's deployment
name remains separate from its underlying catalog model. Catalog failures are
visible, and custom configuration remains available while the catalog is offline.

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

Repository associations themselves remain managed by **Project repositories**.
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

UI records live in additive tables in the existing `stoopwatch` PostgreSQL
schema. They override deployment project defaults and survive pod restarts.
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

## Upgrade from the initial settings UI

Install backend **0.2.0a4** and shim **0.2.0a3** wheels (or rebuild their images).
Complete the backend replica upgrade before serving the new shim UI and accepting
configuration changes; do not mix backend versions during configuration writes.
Keep the existing settings encryption key. Existing API-key profiles are read
without re-entering credentials; their next save writes the new structured
credential envelope. PostgreSQL schema additions run at backend startup. Older
backend releases cannot read the new envelope, so downgrading requires restoring
the corresponding database backup.

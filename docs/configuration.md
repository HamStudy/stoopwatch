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

An organization profile defines a tool-capable OpenAI- or Anthropic-compatible
model, endpoint and API key. OpenAI profiles can use Chat Completions or Responses.
Choose the catalog provider/model, or provide explicit context and output
capacities for an endpoint that has no matching metadata. There is no guessed
capacity fallback. Advanced settings expose model options, SDK compatibility
overrides and optional output, iteration and timeout budgets.

Profiles created here belong to the current organization. Profiles supplied in
the deployment JSON are visible but read-only and cannot be shadowed by UI names.
A selected profile cannot be deleted until project references to it are removed.
Saving a profile validates configuration; it does not make a billable model call
or certify that the endpoint implements tool calling. An investigation establishes
runtime compatibility, and errors appear in its state and service logs.
The `probe-model --profile` CLI currently probes deployment-defined profiles;
it does not look up organization profiles in PostgreSQL.

API keys are write-only. Supply a key when creating a profile; leave the field
empty on later edits to retain it. A replacement overwrites the saved key. Keys
and deployment secret-reference paths are never returned to the browser.
For an unauthenticated local model endpoint, supply a nonsecret placeholder key
that the endpoint ignores; the provider client still expects a key value.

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

To save model API keys through the UI, give **every Stoopwatch backend pod** the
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
Losing it requires re-entering the saved model API keys. **Replacing the variable
alone does not rotate existing ciphertext.** This version has no rotation command;
planned rotation requires re-encrypting existing values or replacing every saved
API key under the new key, coordinated across all pods. Fernet's key-management
requirements are described in the [cryptography documentation](https://cryptography.io/en/latest/fernet/).

Infrastructure secrets, Sentry signing/SCM configuration, database access, scratch
storage and MCP executable/endpoint definitions remain deployment concerns. UI
profile credentials are stored encrypted in PostgreSQL; endpoint and generation
settings are ordinary nonsecret configuration and must not contain credentials.

# Stoopwatch architecture

Stoopwatch supplies a small self-hosted Sentry integration boundary. Hunch is its
first capability: collect evidence and produce an actionable Markdown handoff.
The external implementation agent owns edits, check execution and publication.

## Separation of concerns

- **Issue entry point:** the native Autofix tab displays Hunch findings. The
  existing `INJECTED_SCRIPT_ASSETS` hook adds a separate, body-owned Hunch tools
  panel with report/settings popups. The configured template backend and
  client-config view adapt browser `isSelfHosted` on native issue/Seer pages;
  server SELF_HOSTED mode and authorization remain unchanged. No native bundle
  or imported runtime function is replaced. See the documented
  [source-map UI regression](README.md#integration-and-known-limitations).
- **Shim:** a separate Django package supplies URL handlers, popup/settings
  assets and evidence/dependency relays with native session, CSRF and
  authorization checks. Its Autofix adapter calls stock Sentry run queue,
  transport, mirror and state primitives. It adds no Sentry tables.
- **Native protocol adapter:** translates Autofix root-cause/solution requests to
  Hunch investigate/refine, and projects validated reports into native artifacts.
  Hunch metadata carries progress, report and available actions separately from
  native result artifacts. Active stages use the native processing sentinel;
  completed artifacts appear only when that stage is finished. Native code/PR/agent
  requests prepare a deterministic handoff; added
  retry guidance triggers refinement first. They do not edit source, publish a
  change or launch an external agent.
- **Shared service:** validated configuration, signed ingress, activity reporting,
  PostgreSQL jobs/checkpoints and workers. A small capability dispatcher delegates
  workflow and artifact policy; persistence does not import Hunch.
- **Configuration:** deployment defaults plus organization-scoped PostgreSQL
  profiles and project overrides, current Sentry authorization, revision checks
  and authenticated encryption of write-only model credentials. Shared model
  option types and one provider registry serve deployment, provider-aware UI forms,
  validation and native SDK construction. The CLI and UI share a disposable,
  billable tool-calling probe; normal configuration validation is nonbillable.
- **Hunch:** investigation/refinement transitions, evidence collection,
  read-only PydanticAI tool loop, validated public findings and one deterministic
  Markdown renderer. There is no parallel repair or publication implementation.
- **SCM/workspaces:** Sentry integration identities, fetch-only Git grants and
  transport, recursive pinned checkouts, symlink-aware reads and reconstruction.
- **Skills/models:** lock verification and materialization feed the official
  PydanticAI Harness Skills capability for discovery and resource access; provider adapters,
  catalog-backed capacities, configurable MCP definitions and filtered subprocess
  environments that omit signing/integration credentials. Processes still share
  the pod OS user; this is not a sandbox.

The capability boundary permits later supported Sentry use cases without making
Stoopwatch a general plugin platform. A new capability must explicitly define its
transitions, workflow, authorization and output contract; it does not gain source
mutation authority from Hunch's configuration.

## Durable execution

PostgreSQL owns actor/scope-bound runs, request deduplication, revisions, immutable
command inputs, checkpoints and completed artifacts. Transactional claims and
lease fencing support multiple workers/pods. Native Sentry UUIDs bind run mirrors;
command UUIDs deduplicate individual refinements into that same queue. There is
no second agent execution engine.
State reads and actions bind the persisted Sentry UUID and issue scope as well as
the numeric backend ID. Missing or mismatched latest state allows an explicit new
investigation; selecting missing history never substitutes another run.
Fresh databases initialize a randomized JavaScript-safe run-ID sequence instead
of restarting at 1 and colliding with Sentry's retained native run history. The
database owns that sequence; replicas and restarts never reseed it.
A leased callback outbox waits for the Sentry run mirror, delivers the result,
then invokes its completion hook. Transient failures retry without rerunning the
model; permanent rejections become visible dead letters for operator settlement.
Hooks stop at the requested investigation, proposed-fix or handoff milestone.
Callback delivery is at least once: if Sentry handles a hook but its response is
lost, retrying can repeat native webhook/notification effects. It does not repeat
the investigation. Current access revocation or callback credential errors remain
visible delivery failures until access/configuration is corrected.
Sentry's native hook can log and swallow an internal state-fetch failure while
returning HTTP success. Callback acknowledgement therefore confirms RPC
acceptance, not every downstream notification effect; it does not remove the
stored report or native live status. Investigate such failures in Sentry's logs.
Shutdown, cancellation and expired
leases do not silently replay model calls. An interrupted read-only command is a
retryable failure; a new request explicitly starts its retry.

Workspace archives stream through configured scratch into chunked PostgreSQL
snapshots. Run/command rows hold references; ordinary state queries do not load
archive data. Each stage stores immutable source/skills/evidence once, separately
from changing agent state. Completion shares existing snapshot references.

Workspaces are scratch, reconstructed from database snapshots. Normal stage
cleanup removes their directories; after forced kills, maintenance reclaims
marked scratch only once the database has fenced the command and no process holds
its filesystem lock. Source pins and
read provenance come from the runtime. Hunch checks that repository worktrees
remain unchanged before committing a checkpoint or completed report. This catches
accidental source changes by configured MCP processes; it is not an OS sandbox.

Exports and state reads recheck current issue/repository access, including SCM
identity remapping. Native Sentry integration credentials remain behind Sentry's
RPC/Git boundary. Agents receive only their configured model/MCP credentials.

## Compatibility and limits

The backend uses PydanticAI's existing tool loop and provider adapters, with a
validated report as the output contract. Model metadata supplies capacities;
there are no hidden repository/file/output truncation policies. Optional execution
budgets are deployment choices. Skills supply context, not executable permission.

The backend and shim use separate wheels because Sentry's dependencies differ.
The shim uses an existing script setting and Django URLconf composition. Seer
run/SCM functions are pinned internal contracts, not a stable third-party plugin
API. The native hosted client has a product-access gate; the shim's authorized
handlers call its unchanged lower-level run/transport primitives without altering
that gate. UI extensions belong entirely to Stoopwatch and do not change Sentry's
React component implementation. Matching backend/shim artifacts are required.
There is no generic run HTTP API or legacy credential reader. Store schema 3 and configuration schema 2 are required; older stores are rejected without migration or
data deletion. A source-patched Sentry image must be replaced by an unmodified base.
Source pins and auth fixtures document the contracts tested for Sentry 26.11.0.

The project has no production migration/cutover mechanism. Installed-Sentry,
image and Kubernetes validation remain separate acceptance steps documented in
[ACCEPTANCE.md](ACCEPTANCE.md).

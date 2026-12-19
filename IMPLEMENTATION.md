# Stoopwatch architecture

Stoopwatch supplies a small self-hosted Sentry integration boundary. Hunch is its
first capability: collect evidence and produce an actionable Markdown handoff.
The external implementation agent owns edits, check execution and publication.

## Separation of concerns

- **Native UI integration:** a version-pinned Sentry patch adds a narrowly scoped
  self-hosted opt-in and Hunch controls in the existing issue workflow. It reuses
  native Autofix dispatch, polling, result cards and run mirrors; hosted mode is
  unchanged.
- **Shim:** separately packaged Django setup, settings, cancel/download and
  evidence/dependency routes with native session, CSRF and authorization checks.
  It adds no Sentry tables or parallel investigation page.
- **Native protocol adapter:** translates Autofix root-cause/solution requests to
  Hunch investigate/refine, and projects validated reports into native artifacts.
  An additional Hunch artifact carries truthful progress, report and available
  actions. Code-change and PR requests are explicitly unsupported.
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
Fresh databases initialize a randomized JavaScript-safe run-ID sequence instead
of restarting at 1 and colliding with Sentry's retained native run history. The
database owns that sequence; replicas and restarts never reseed it.
A leased callback outbox waits for the Sentry run mirror, delivers the result,
then invokes its completion hook. Delivery failures are visible and retried
without rerunning the model. Hooks stop at investigation/proposed-fix stages.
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

Workspaces are scratch, reconstructed from database snapshots; normal stage cleanup
removes their directories, while forced kills can leave scratch until pod deletion. Source pins and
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
The shim and native source patch are custom integration code, not an official
upstream plugin API. Matching source/frontend/backend artifacts are required.
There is no standalone issue page, generic run HTTP API or legacy credential
reader. Database/configuration schema 2 is a fresh-install contract; schema 1 is
rejected without migration or data deletion.
Source pins and auth fixtures document the contracts tested for Sentry 26.11.0.

The project has no production migration/cutover mechanism. Installed-Sentry,
image and Kubernetes validation remain separate acceptance steps documented in
[ACCEPTANCE.md](ACCEPTANCE.md).

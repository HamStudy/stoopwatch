# Stoopwatch architecture

Stoopwatch supplies a small self-hosted Sentry integration boundary. Hunch is its
first capability: collect evidence and produce an actionable Markdown handoff.
The external implementation agent owns edits, check execution and publication.

## Separation of concerns

- **Shim:** separately packaged Django URLs, session/CSRF handling, owned UI,
  Sentry-native authorization and repository settings, plus dependency fetch.
  Upstream Sentry source and hosted mode remain unchanged.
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
lease fencing support multiple workers/pods. Shutdown, cancellation and expired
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
The shim is configuration-selected custom integration code, not an official
upstream plugin API. Its independent page does not enable native Seer widgets.
Source pins and auth fixtures document the contracts tested for Sentry 26.11.0.

The project has no production migration/cutover mechanism. Installed-Sentry,
image and Kubernetes validation remain separate acceptance steps documented in
[ACCEPTANCE.md](ACCEPTANCE.md).

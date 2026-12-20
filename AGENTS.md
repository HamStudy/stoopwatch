# Stoopwatch requirements

## Sentry integration boundary

**Never patch Sentry.** This is an explicit user requirement, not a preference.
Do not edit or replace Sentry source, templates, compiled frontend assets, imported
functions/classes, or bootstrap identity. Do not add a source overlay, frontend
rebuild, or runtime monkey-patch as an installation requirement.

Integrate through stock Sentry settings, Django app/URLconf composition and the
existing Seer run, signed transport, callback and SCM contracts. Keep adaptations
inside the separately installed `stoopwatch_sentry` namespace. The sample Sentry
image may add that package; it must not replace Sentry-owned files or dependencies.

Hunch must be reachable from the normal issue interface. The stock
`INJECTED_SCRIPT_ASSETS` extension hook may load the owned launcher and open an
owned Hunch/settings popup. Do not describe that popup as Sentry's unchanged React
Seer panel or imply that the script hook is Seer-specific. Native `seer` protocol
names are compatible identifiers; public branding remains Hunch/Stoopwatch.

If an upstream change prevents a capability within this boundary, report the
limitation and adapt the shim. Do not quietly change the requirement.

## Implementation and verification

Keep the durable workflow, protocol adapter, host authorization, UI, SCM and agent
runtime separate. Reuse useful code and established PydanticAI/Skills capabilities;
remove obsolete paths instead of retaining compatibility layers.

Run relevant backend, UI and installation-integrity tests. The compatibility
oracle must use unmodified pinned Sentry source/assets. Distinguish localhost
fixtures from an installed Sentry end-to-end test in all evidence and reporting.
A successful wheel build is not a successful container build or deployment.

Do not start Docker, a VM or per-task containers/pods to run work. Deployment uses
one dedicated container per service replica; selected stdio MCPs run inside the
backend container. Do not change the user's running Sentry/Kubernetes installation
without explicit deployment authorization.

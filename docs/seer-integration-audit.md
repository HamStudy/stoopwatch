# Seer integration audit

Audited against Sentry **26.11.0**, commit
[`c54c3cec809a38cc3a72d6a51e303f35b35b8b5e`](https://github.com/getsentry/sentry/tree/c54c3cec809a38cc3a72d6a51e303f35b35b8b5e),
using files extracted from the unchanged upstream archive. This is a source-contract
review, not evidence of a running Sentry deployment. Backend paths beginning with `seer/`, `tasks/`, `api/` and the other Python
packages below are under `src/sentry/`; frontend paths beginning with `views/`,
`components/` or `utils/` are under `static/app/`. Stoopwatch paths are identified
explicitly.

Hunch implements investigation, a proposed fix, refinement, cancellation, and a
Markdown handoff. Sentry also uses the Seer service for several unrelated products.
Pointing every `SEER_*_URL` at Stoopwatch or enabling every Seer feature flag would
advertise capabilities that Stoopwatch does not implement. Native issue Autofix
and Explorer request/state compatibility have their own implementation and tests;
this audit covers their adjacent dependencies and the other integration points.

## Required integration paths and fixes

| Surface and native contract | What the source does / current Hunch behavior | Action |
| --- | --- | --- |
| Issue summary: `POST /api/0/organizations/{org}/issues/{id}/summarize/`. Frontend `views/issueDetails/hooks/useAiConfig.tsx`, `views/issueList/pages/inbox/issuePreview/issuePreview.tsx`; backend `seer/endpoints/group_ai_summary.py`, `seer/autofix/issue_summary.py`. | Summary visibility follows the shared AI visibility decision and issue type. The stock summary generator explicitly refuses self-hosted installations, independently of the Autofix adapter. Stoopwatch's investigation report contains a real summary. The new `native_summary.py` adapter serves it on the native route, with visible Hunch attribution and no new AI request. | Adapter and stock-schema/consumer tests are implemented. With no report it returns empty summary fields plus explicit `stoopwatch.ready=false`; the native consumer renders no summary and does not poll. Event-specific requests are not misrepresented as issue-level reports: the report records an event ID only after its event evidence was actually read. Matching event requests reuse that saved report; other event IDs return `event_not_available`. Verify the composed native route in the installed acceptance run. |
| Group setup: `.../issues/{id}/autofix/setup/`; organization setup: `.../seer/setup-check/`. Native `seer/endpoints/group_autofix_setup_check.py`, `organization_seer_setup_check.py`. Stoopwatch `native_views.py`. | The shim returns native setup fields and a `stoopwatch` extension with model/project readiness and settings URL. Organization setup uses self-managed availability with no Sentry-credit requirement and no scanner capability. The owned extension exposes project settings and an explicit readiness message; native requests still enforce readiness. | Implemented in `native_views.py`, with native setup/onboarding/repository tests. Retain consent, membership and project authorization. Do not advertise scanner/code-review/coding availability because a default quota backend returns true. Validate configured and unconfigured projects through stock consumers. |
| Onboarding: `.../seer/onboarding-check/`; frontend `components/events/autofix/v3/autofixSetupCard.tsx`; backend `seer/endpoints/organization_seer_onboarding_check.py`. | Stock onboarding requires an active supported SCM integration and a selected repository. Hunch can investigate event evidence without repositories. The native setup component bypasses its mandatory SCM card for the `seer-added` feature; otherwise it directs users to native Seer onboarding. | Implemented optional-repository onboarding, the `seer-added` presentation gate and missing-model settings handoff. Native tests cover configured/unconfigured projects and real SCM presence. Do not claim an integration exists when it does not. |
| Configuration: `/settings/{org}/seer/...`, `/settings/{org}/projects/{project}/seer/`; APIs `/projects/{org}/{project}/seer/preferences/`, `seer/settings/`, `seer/repos/`, `seer/repos/{repoId}/`; organization `seer/projects/`. Frontend `components/seer/projectDetails`, `utils/seer/seerProjectSettings.ts`, `seerProjectRepos.ts`; corresponding `seer/endpoints/project_seer_*` modules. | Repository links/preferences live in Sentry's DB and can be reused. Hunch consumes branch names, event-tag branch overrides and repository instructions. Model profiles, credentials and MCP selections live in Stoopwatch's own configuration UI. Native settings also offer scanner automation, coding-agent handoff and PR iteration, which Hunch does not execute. | Both native project settings routes now delegate to owned configuration, with SPA link handling. Native settings APIs reject unsupported automation/coding enablement before delegating supported SCM preferences to the original serializer/persistence. Keep repository links as one Sentry-owned source of truth. Installed acceptance must still verify a native settings save followed by a Hunch run and an owned save followed by a native read. |
| Native repository state: `.../issues/{id}/autofix/repos/`; `seer/endpoints/group_autofix_repos.py` → `SeerAgentClient.get_repos`. | This endpoint is separate from the project repository membership API. Its stock client enforces hosted Seer access and asks the service for run-specific repository state. | Implemented: `autofix/repos/` returns actual inspected read-only repository context, covered by native Autofix/Explorer tests; do not invent PR or write-capability state. |
| Shared credits: `.../seer/credit-check/`; `utils/seer/useSeerCreditCheck.tsx`, `seer/credits.py`. | The stock frontend queries only when both `seer-credit-checks` and `token-billed-seer-enabled` are enabled. Otherwise both UI and server allow the check without hosted billing. Hunch has its own model/provider usage. | Keep hosted billing flags off. Do not map a local model's cost to invented Sentry credits. Test accidental flag combinations so a billing CTA cannot block supported Hunch operations. |

## Existing integration foundations worth retaining

- **SCM and GitLab:** `seer/seer_setup.py` includes GitLab alongside GitHub and
  GitHub Enterprise. `seer/endpoints/project_seer_preferences.py` and
  `project_seer_repos.py` resolve active repositories in the correct organization.
  Hunch's `shim/.../host.py`, `src/stoopwatch/sentry.py`, `scm.py`, `git_broker.py`
  reuse the installation-credential SCM RPC and native Git relay. Credentials
  remain in Sentry. Recursive submodule fetching uses the shim's signed dependency
  relay; symlink and large-repository behavior belongs to the workspace, not a
  frontend tree listing. Preserve existing tests for these paths.
- **Completion callbacks:** `seer/endpoints/seer_rpc.py` dispatches
  `deliver_feature_result`; `seer/agent/on_completion_hook.py` and
  `seer/autofix/on_completion_hook.py` implement native completion. Stoopwatch's
  `native_delivery.py` persists and retries these callbacks separately from model
  execution. Retain mirror-readiness checks, authorization and idempotent delivery.
  Do not bypass stock signing or import/replace native callbacks.
- **Richer evidence:** `seer/endpoints/organization_seer_rpc.py` already exposes
  authorized read-only methods for issue details, committers, ownership, traces,
  event details, logs/metrics attributes, profiles, replay metadata and table/
  timeseries queries. Hunch wraps ownership, commit context, trace waterfall and
  trace logs through the stock authenticated public RPC. It also reads the
  issue/latest event/preferences and repositories through the small bridge, plus
  configured MCPs. Only the fixed read-only methods are exposed to the model;
  the parent process retains service credentials and enforces current access.
  Saved trace dependencies must remain accessible on subsequent reads. Other
  native RPC products are not advertised as Hunch tools.
- **Run indexes and overviews:** `seer/endpoints/organization_seer_runs.py` and
  `organization_seer_autofix_overview.py` use Sentry run mirrors and service batch
  state. Hunch should appear as its real Autofix-sourced runs. Its lack of PRs must
  be represented as absence, not successful code delivery. Explorer/run-list
  adapters cover pagination, organization scoping and service failures. The stock overview and SCM-info routes need no replacement: unchanged-source tests verify Hunch milestones, empty PR state, scoped repository queries and authenticated batch polling.

## Separate Seer products: leave unadvertised unless implemented

| Product / entry point | Native backend or service contracts | Hunch relevance and decision |
| --- | --- | --- |
| Ask Seer natural-language search in issue lists, Discover, spans, logs and metrics (`components/searchQueryBuilder/askSeerCombobox`, `views/*/*SeerComboBox`). | `/organizations/{org}/search-agent/start/`, `state/{runId}/`, `translate/`; `seer/endpoints/search_agent_*`, `trace_explorer_ai_translate_agentic.py`; service `/v1/assisted-query/{start,state,translate-agentic}`. | Separate query translator, not investigation continuation. No Hunch implementation. Keep its feature gates off; do not route arbitrary search prompts into an issue-scoped run. |
| Issue-view title generation and chat suggestions. | `seer/endpoints/issue_view_title_generate.py`, `organization_seer_chat_suggestions.py`; one-shot/LLM generation through `signed_seer_api.py`. | Optional convenience features. No general `/v1/llm/generate` or `/v1/automation/oneshot/run` service exists in Hunch. Avoid blank-success stubs; only advertise implemented suggestions. |
| Similar-issue grouping and top-issue supergroups. | `seer/similarity/{similar_issues,grouping_records,config}.py`, `seer/supergroups/*`; `/v0/issues/similar-issues/...`, `/v0/issues/supergroups/{cluster-lightweight,get,get-by-group-ids}`; org `seer/supergroups/...`. | Impacts ingestion/grouping correctness. Never send these requests to the investigation adapter. Keep stock grouping or a separately configured grouping service. No embeddings/index parity is claimed. |
| Scheduled workflows, Night Shift/agentic triage, metric-breach investigations. Frontend `views/seerWorkflows/automations`. | Org `seer/workflows/configs/`, `configs/{id}/`, `runs/`; project `seer/night-shift/`; `seer/workflows/definitions.py`, `scheduled.py`, `breached_metrics.py`, `tasks/seer/agentic_triage/cron.py`. Uses feature runs other than `autofix`, service accounts and write grants. | No scheduled Hunch orchestration or these result schemas. The native main-navigation link requires the `seer-automations` flag in this deployment. Its `/seer/automations` destination must be the shim-owned Hunch hub, not native automation forms. Workflow-config and workflow-run HTTP operations are refused, and the scheduled-execution feature is explicitly off. The same navigation flag also admits existing metric-trigger configurations; the deployment DB check rejects enabled native workflow configs so that this cannot be mistaken for a presentation-only flag. Disable conflicts through native Sentry configuration before adopting Stoopwatch. |
| Code review, PR/MR feedback, PR iteration and PR metrics. Frontend `components/seer/repoDetails`/repo settings; GitHub and GitLab webhooks. | `seer/code_review/{preflight,utils}.py`, `webhooks/*`; `/v1/code_review/{review-request,check/rerun,pr-closed}`, `/v1/offboarding/repository`; `seer/autofix/pr_iteration/*`; `pr_metrics/judge.py` → `/v1/pr-metrics/pr-close-judge`. | Hunch prepares a brief; it neither reviews changes nor writes/iterates PRs. Keep these settings/gates off. Native GitLab support does not mean Hunch implements MR review. |
| Replay and user-feedback AI. Frontend replay AI tab and feedback summary. | Project `replays/{id}/summarize/`, org `feedback-summary/`; `replays/lib/seer_api.py` → `/v1/automation/summarize/replay/breadcrumbs/{start,state,delete}`; `feedback/lib/seer_api.py` → spam-detection, labels, title, label-groups, summarize. | Independent summarization workflows. Do not set `SEER_SUMMARIZATION_URL` to Hunch as though these were supported. |
| Anomaly detection, regression breakpoints and cohort comparison. | `seer/anomaly_detection/*`, `seer/breakpoints.py`, `seer/endpoints/compare.py`; `OrganizationEventsAnomaliesEndpoint`, ranked trace-item attributes and profiling-functions callers. Separate time-series/detection and `/v1/workflows/compare/cohort` contracts. | Separate statistical services used by alerts/performance. Leave current Sentry configuration alone; not Hunch functionality. |
| Slack/operator investigations and monitoring-provider connections. | `seer/entrypoints/{operator,slack/*}`, `investigations/seer_client.py` → `/v1/automation/investigations[/{id}[/commands]]`; `organization_seer_monitoring_providers.py`; org `agent/token/`, `agent/approve/`. | Different run/auth/stream contracts and optional external telemetry credentials. Hunch currently starts from an authorized Sentry issue. Do not enable these entry points or mint write grants on its behalf. |
| Smart assignment, monitor cleanup, AI issue detection, telemetry classifiers and small one-shot AI helpers. | `seer/smart_assignment/*` (`smart_assignment`), `seer/monitor_cleanup/*` (`monitor_cleanup`), `tasks/llm_issue_detection/detection.py` (`/v1/automation/issue-detection/{analyze,check-budget}`), `telemetry_classifiers/inference.py`, `ai_monitoring/{conversation_titles,code_explanations}.py`, `integrations/utils/external_issues.py`, `api/endpoints/project_custom_inbound_filter_validate.py`. | These mutate assignments/monitors or produce other output schemas. Keep their feature gates off. Reusing the configured model transport later is reasonable; claiming these products work now is not. |
| Knowledge indexing, context engine and model catalog for native agent experiments. | `tasks/seer/{explorer_index,context_engine_index}.py`; `/v1/automation/explorer/index...`, `export-indexes`, `/v1/explorer/service-map/update`, `/v1/models`. | Hunch clones selected repositories and loads skills; it does not operate Seer's vector/knowledge index. Its model-selection UI uses its own provider/catalog API. Do not start indexing schedules or expose the native experimental model picker as a working Hunch catalog. |

## Acceptance checks

1. The native issue page must load without failed setup, summary, repository or
   run-list requests for configured, unconfigured, event-only and GitLab projects.
2. Every visible Hunch action must work or explain its real missing configuration;
   no action should lead to hosted billing, an unsupported coding worker, or an
   unimplemented endpoint. Exercise direct URLs as well as navigation.
3. Repository membership changes, disabled AI, revoked membership and cross-project
   requests must be enforced on every callback/read, not just the initial POST.
4. Keep a narrow, reviewed feature allowlist in deployment examples. The
   `seer-automations` navigation flag is an explicit exception: its page is the
   owned Hunch hub, native workflow APIs are blocked, scheduled execution is off,
   and deployment checks must confirm there are no enabled conflicting workflows. A feature flag name
   containing “seer” is not sufficient reason to enable it.
5. Contract tests must execute unchanged pinned Sentry serializers/consumers and
   assert negative cases for unsupported capabilities. Browser fixtures and source
   review are not a substitute for an authorized installed-Sentry acceptance run.


## Upgrade-sensitive boundaries

| Boundary | Intended configuration or extension | Remaining coupling |
| --- | --- | --- |
| Package loading and routing | `INSTALLED_APPS`, `ROOT_URLCONF`, Django template backend configuration | The shim composes handlers for the Seer URLs before native routes. Upstream URL and permission contracts require validation. |
| Additional browser UI | Stock `INJECTED_SCRIPT_ASSETS`; body-owned panel and normal browser navigation events | No translated-button matching, native header selectors, React state manipulation, or history/fetch replacement. Older browsers use URL-change observation only. |
| Native Autofix availability | Ordinary feature settings plus scoped browser `isSelfHosted=false` | The bootstrap field is an internal contract, not a public provider switch. Server `SENTRY_MODE`, `sentryMode`, `isOnPremise` and authorization remain truthful. |
| Native coding actions | Seer command/state contracts; a completed handoff contains no file patches | Stock headings still say Code Changes and that Seer could not apply the fix. Hunch's explanation identifies its document-only behavior. Native Markdown rejects unknown routes, so downloads use Hunch tools. |
| Source-map setup | Owned Self-hosted diagnostics link opens the normal self-hosted document | Direct Unminify Code on the AI-enabled document still produces the SaaS wizard flag. No native dialog or renderer is modified. |
| Saved runs | Native run UUID binding through the authorized state API | The stock Autofix tab itself always shows latest; history opens exact selected runs in Hunch tools. Missing state is not silently replaced. |
| Seer/SCM service | Native outbox, mirrors, signed requests, callbacks, SCM RPC/Git | These are pinned internal APIs, not a promised stable third-party plugin interface. No upstream symbol is replaced. |

Normal Django deployment checks (`sentry django check --deploy --tag stoopwatch --database default`)
report changed callable signatures, missing state fields/configuration and untested
versions. The explicit database option also enables a read-only check for enabled
native Seer workflows; without it a warning states that this conflict check was
not performed. Run it for all relevant cell databases. They complement the unchanged-source and unchanged-frontend tests; they
do not certify future Sentry versions. Unknown versions warn instead of being
rejected solely by their version number. Upgrade in an isolated deployment before
changing the production pin.

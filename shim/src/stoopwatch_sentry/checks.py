"""Read-only deployment checks for the Sentry interfaces used by the shim.

Register through Django's normal application hook. Contract checks never query
a database. Workflow checks only read databases explicitly selected by --database.
Neither check changes Sentry or claims an unknown release is compatible.
"""

import inspect
from importlib import import_module

from django.conf import settings
from django.core.checks import Error, Warning, register
from django.db import DatabaseError

TESTED_SENTRY_VERSION = "26.11.0"
TAG = "stoopwatch"
TEMPLATE_BACKEND = "stoopwatch_sentry.template_backend.StoopwatchDjangoTemplates"

# Bind only the call shapes we use. A required argument added upstream is as
# actionable as a removed symbol; optional additions need not break deployment.
CALLS = (
    ("sentry.seer.agent.client_utils", "enqueue_seer_run", (), {
        "organization": None, "run_type": None, "body": {}, "viewer_context": {},
        "user_id": 1, "referrer": "stoopwatch", "on_run_created": None, "flush": True}),
    ("sentry.seer.agent.client_utils", "make_feature_run_request", ({},), {"viewer_context": {}}),
    ("sentry.seer.agent.client_utils", "fetch_run_status", (1, None), {"viewer_context": {}}),
    ("sentry.seer.agent.client_utils", "get_proxy_headers", (), {}),
    ("sentry.seer.endpoints.utils", "resolve_seer_run", (1, None), {"for_continue": True, "user_id": 1}),
    ("sentry.web.client_config", "get_client_config", (None,), {}),
)
MODEL_FIELDS = (
    ("sentry.seer.agent.client_models", "SeerRunState",
     {"run_id", "blocks", "status", "updated_at", "metadata", "failure_reason", "pending_user_input"}),
    ("sentry.seer.autofix.feature.models", "AutofixFeaturePayload",
     {"group_id", "project_id", "step", "step_args", "on_completion_hook", "existing_run_id", "stopping_point"}),
)


@register(TAG, deploy=True)
def integration_checks(app_configs=None, **kwargs):
    if not getattr(settings, "STOOPWATCH_ENABLED", False):
        return []
    messages = []
    if settings.ROOT_URLCONF != "stoopwatch_sentry.urls":
        messages.append(Error("Stoopwatch URL composition is not configured.", id="stoopwatch.E001",
            hint="Load deploy/sentry/stoopwatch.conf.py at the end of the Sentry configuration."))
    if not any(engine.get("BACKEND") == TEMPLATE_BACKEND for engine in settings.TEMPLATES):
        messages.append(Error("The scoped native Seer template backend is missing.", id="stoopwatch.E002"))
    if not any(str(url).split("?", 1)[0] == "/stoopwatch/assets/launcher.js"
               for url in getattr(settings, "INJECTED_SCRIPT_ASSETS", ())):
        messages.append(Error("The Stoopwatch script extension is missing.", id="stoopwatch.E003"))
    if getattr(settings, "SENTRY_FEATURES", {}).get("organizations:seer-scheduled-automations", False):
        messages.append(Error("Native scheduled Seer automation execution is enabled.", id="stoopwatch.E004",
            hint="Set SENTRY_FEATURES['organizations:seer-scheduled-automations'] = False while Stoopwatch owns this service."))
    for module_name, name, args, keywords in CALLS:
        try:
            function = getattr(import_module(module_name), name)
            inspect.signature(function).bind(*args, **keywords)
        except (ImportError, AttributeError, TypeError, ValueError):
            messages.append(Error(f"Sentry's {name} integration contract changed.", id="stoopwatch.E010",
                hint=f"Validate {module_name}.{name} against this shim before deploying the Sentry upgrade."))
    for module_name, name, required in MODEL_FIELDS:
        try:
            model = getattr(import_module(module_name), name)
            fields = getattr(model, "model_fields", None)
            if fields is None:
                fields = model.__fields__
            missing = required.difference(fields)
        except (ImportError, AttributeError, TypeError):
            missing = required
        if missing:
            messages.append(Error(f"Sentry's {name} response contract changed.", id="stoopwatch.E011",
                hint=f"Required fields unavailable: {', '.join(sorted(missing))}. Validate the upgrade before deployment."))
    try:
        # Sentry deliberately keeps package metadata at 0.0.0. Its runtime
        # version is the release; get_version() also appends a build revision.
        installed = getattr(import_module("sentry"), "__version__", None)
    except ImportError:
        installed = None
    if not isinstance(installed, str) or not installed.strip():
        installed = "unknown"
    if installed != TESTED_SENTRY_VERSION:
        messages.append(Warning("This Sentry version has not passed Stoopwatch's compatibility suite.",
            id="stoopwatch.W001", hint=f"Tested: {TESTED_SENTRY_VERSION}; installed: {installed}. Run the native contract and stock-browser checks before upgrading."))
    return messages


@register(TAG, deploy=True)
def workflow_checks(app_configs=None, *, databases=None, **kwargs):
    """The navigation flag also opens native metric-trigger admission.

    HTTP capability refusals cannot suppress work from existing trigger bindings.
    Refuse that deployment conflict without disabling rows or patching handlers.
    """
    if not getattr(settings, "STOOPWATCH_ENABLED", False):
        return []
    if not databases:
        return [Warning("Enabled native Seer automations were not checked.", id="stoopwatch.W002",
            hint="Run sentry django check --deploy --tag stoopwatch --database default before deployment; select every Sentry cell database that stores Seer workflows.")]
    try:
        model = import_module("sentry.seer.models.workflow").SeerWorkflowConfig
    except (ImportError, AttributeError):
        return [Error("Sentry's native workflow configuration model is unavailable.", id="stoopwatch.E012",
            hint="Validate this Sentry version's workflow model before deploying Stoopwatch.")]
    messages = []
    for alias in dict.fromkeys(databases):
        try:
            count = model.objects.using(alias).filter(enabled=True).count()
        except DatabaseError:
            messages.append(Error(f"Native Seer automations could not be checked on database '{alias}'.", id="stoopwatch.E013",
                hint="Check database access and apply Sentry's native migrations, then run the deployment check again."))
            continue
        if count:
            messages.append(Error(f"Database '{alias}' contains {count} enabled native Seer automation configuration(s).",
                id="stoopwatch.E014", hint="Disable these automations through Sentry's native Seer workflow configuration before enabling Stoopwatch, then rerun this check. The seer-automations navigation flag also enables metric-trigger admission; Stoopwatch does not implement background workflows."))
    return messages

"""Hunch's adapter to unmodified Sentry run, outbox and state contracts.

The hosted Seer client has a product-access gate in its constructor. This
adapter uses the same pinned internal transport primitives after the shim's own current
project authorization, rather than altering that client or its access policy.
"""

import logging
from uuid import UUID

from django.utils.timezone import now
from rest_framework.exceptions import APIException, NotAuthenticated, NotFound, ParseError, PermissionDenied
from rest_framework.response import Response

from .security import integer, object_body

logger = logging.getLogger("stoopwatch.shim")


class NativeStateUnavailable(APIException):
    status_code = 502
    default_detail = "The investigation service is temporarily unavailable. Refresh to retry."
    default_code = "backend_unavailable"


def command_body(value):
    body = object_body(value)
    allowed = {"step", "run_id", "sentry_run_id", "user_context", "hunch_request_id", "hunch_expected_revision"}
    if set(body) - allowed:
        raise ParseError("Unexpected investigation fields")
    result = {"step": body.get("step", "root_cause")}
    if not isinstance(result["step"], str) or result["step"] not in {"root_cause", "solution"}:
        raise ParseError("Hunch supports investigation and proposed fixes; code changes and pull requests are unavailable")
    if "user_context" in body:
        if not isinstance(body["user_context"], str):
            raise ParseError("user_context must be text")
        result["user_context"] = body["user_context"]
    if "run_id" in body and "sentry_run_id" in body:
        raise ParseError("Specify run_id or sentry_run_id, not both")
    if "run_id" in body:
        result["run_id"] = integer(body["run_id"], "run_id")
    if "sentry_run_id" in body:
        try:
            result["sentry_run_id"] = str(UUID(body["sentry_run_id"]))
        except (ValueError, TypeError, AttributeError):
            raise ParseError("sentry_run_id must be a UUID") from None
    continuing = "run_id" in result or "sentry_run_id" in result
    if continuing:
        try:
            result["hunch_request_id"] = str(UUID(body["hunch_request_id"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ParseError("Continuation requires a Hunch request UUID") from None
        revision = body.get("hunch_expected_revision")
        if type(revision) is not int or revision < 0:
            raise ParseError("Continuation requires a nonnegative current revision")
        result["hunch_expected_revision"] = revision
    elif result["step"] != "root_cause":
        raise ParseError("Investigate this issue before requesting a proposed fix")
    elif "hunch_request_id" in body or "hunch_expected_revision" in body:
        raise ParseError("New investigations use Sentry's native run reference")
    return result


def feature_payload(group, command, run_id=None):
    from sentry.seer.agent.on_completion_hook import extract_hook_definition
    from sentry.seer.autofix.feature.models import AutofixFeaturePayload, RCAStepArgs, SolutionStepArgs
    from sentry.seer.autofix.on_completion_hook import AutofixOnCompletionHook
    from sentry.seer.autofix.steps import AutofixStep

    step = AutofixStep(command["step"])
    payload = AutofixFeaturePayload(
        group_id=group.id, project_id=group.project_id,
        short_id=group.qualified_short_id or str(group.id),
        title=group.title or "Unknown error", culprit=group.culprit or "unknown",
        on_completion_hook=extract_hook_definition(AutofixOnCompletionHook, call_on_failure=True),
        step=step, step_args=RCAStepArgs() if step == AutofixStep.ROOT_CAUSE else SolutionStepArgs(),
        existing_run_id=run_id, user_context=command.get("user_context"), stopping_point=step.value,
    ).dict()
    # Hunch owns these fields. The native payload model remains untouched.
    if run_id is not None:
        payload.update(hunch_request_id=command["hunch_request_id"],
                       hunch_expected_revision=command["hunch_expected_revision"])
    return payload


def dispatch(request, group, command):
    from sentry.auth.principal import acting_user_id
    from sentry.seer.agent.client_utils import enqueue_seer_run, get_proxy_headers, make_feature_run_request
    from sentry.seer.autofix.feature.dispatch import require_autofix_run_for_group
    from sentry.seer.endpoints.utils import resolve_seer_run
    from sentry.seer.models import SeerPermissionError
    from sentry.seer.models.run import SeerAgentRun, SeerRunType

    user_id = acting_user_id(request.user)
    viewer = {"organization_id": group.organization.id, "user_id": user_id}
    identifier = command.get("sentry_run_id", command.get("run_id"))
    existing = None
    if identifier is not None:
        resolved = resolve_seer_run(identifier, group.organization, for_continue=True, user_id=user_id)
        if isinstance(resolved, Response):
            return resolved.data, resolved.status_code
        try:
            existing = require_autofix_run_for_group(group, resolved.seer_run_state_id, sources=("autofix",))
        except SeerPermissionError:
            raise NotFound("The investigation does not belong to this issue") from None
    body = {"feature_id": "autofix", "referrer": "stoopwatch",
            "payload": feature_payload(group, command, existing.run.seer_run_state_id if existing else None),
            "proxy_headers": get_proxy_headers(),
            "agent_run_options": {"enable_coding": False, "enable_write_pull_request": False,
                                  "enable_pr_context_tools": False, "is_context_engine_enabled": False}}
    if existing is None:
        def create_agent_run(run):
            SeerAgentRun.objects.create(
                run=run, title=f"Hunch — {group.qualified_short_id or group.id}"[:256],
                source="autofix", project=group.project, group=group,
                extras={"referrer": "stoopwatch", "stopping_point": command["step"]},
            )
        run = enqueue_seer_run(organization=group.organization, run_type=SeerRunType.FEATURE_RUN,
                               body=body, viewer_context=viewer, user_id=user_id,
                               referrer="stoopwatch", on_run_created=create_agent_run, flush=True)
    else:
        run = existing.run
        body.update(ref=str(run.uuid), external_idempotency_key=str(run.uuid))
        response = make_feature_run_request(body, viewer_context=viewer)
        if response.status >= 400:
            return response.json(), response.status
        run.update(last_triggered_at=now())
    return {"run_id": run.seer_run_state_id, "sentry_run_id": str(run.uuid), "feature_id": "autofix"}, 202


def mirror_state(mirror, *, failed=False, unavailable=False):
    """Represent native lifecycle without inventing a Hunch report or revision."""
    reason = "native_state_unavailable" if unavailable else "native_dispatch_failed" if failed else None
    if unavailable:
        message = "This saved investigation is unavailable from the configured service. Start a new investigation to continue."
    elif failed:
        message = "Sentry could not start this investigation. Check service logs before retrying."
    else:
        message = "Sentry is creating the investigation. Waiting for the service to acknowledge it."
    return {"autofix": {"run_id": mirror.run.seer_run_state_id, "sentry_run_id": str(mirror.run.uuid),
        "feature_id": "autofix", "status": "error" if failed or unavailable else "processing", "blocks": [],
        "failure_reason": reason,
        "stoopwatch": {"mirror_pending": not (failed or unavailable), "mirror_failed": failed,
                       "mirror_unavailable": unavailable, "owner_user_id": mirror.run.user_id, "message": message}}}


def read(request, group):
    from sentry.auth.principal import acting_user_id
    from sentry.seer.agent.client_utils import fetch_run_status
    from sentry.seer.models.run import SeerAgentRun, SeerRunMirrorStatus

    mirror = (SeerAgentRun.objects.filter(run__organization_id=group.organization.id, run__referrer="stoopwatch",
        source="autofix", group_id=group.id, project_id=group.project_id).select_related("run").order_by("-run__last_triggered_at").first())
    if mirror is None:
        return {"autofix": None}
    failed = mirror.run.mirror_status == SeerRunMirrorStatus.FAILED
    if failed or mirror.run.seer_run_state_id is None:
        return mirror_state(mirror, failed=failed)
    try:
        state = fetch_run_status(mirror.run.seer_run_state_id, group.organization,
            viewer_context={"organization_id": group.organization.id, "user_id": acting_user_id(request.user)})
    except Exception as error:
        from sentry.seer.models import SeerApiError

        if not isinstance(error, SeerApiError):
            raise
        if error.status == 404:
            return mirror_state(mirror, unavailable=True)
        if error.status == 401:
            raise NotAuthenticated("The investigation service could not authenticate this request.") from None
        if error.status == 403:
            raise PermissionDenied("Current access does not permit reading this investigation.") from None
        logger.warning("native_state_failed organization_id=%s project_id=%s group_id=%s run_id=%s upstream_status=%s",
            group.organization.id, group.project_id, group.id, mirror.run.seer_run_state_id, error.status,
            extra={"organization_id": group.organization.id, "project_id": group.project_id, "group_id": group.id,
                   "run_id": mirror.run.seer_run_state_id, "upstream_status": error.status})
        raise NativeStateUnavailable() from None
    return {"autofix": {"run_id": state.run_id, "sentry_run_id": str(mirror.run.uuid), "feature_id": "autofix",
        "status": state.status, "failure_reason": state.failure_reason,
        "blocks": [block.dict() for block in state.blocks], "updated_at": state.updated_at,
        "pending_user_input": state.pending_user_input.dict() if state.pending_user_input else None,
        "repo_pr_states": {}, "coding_agents": {}}}

"""Hunch's adapter to unmodified Sentry run, outbox and state contracts.

The hosted Seer client has a product-access gate in its constructor. This
adapter uses the same pinned internal transport primitives after the shim's own current
project authorization, rather than altering that client or its access policy.
"""

import json
import logging
from uuid import UUID, uuid5

from django.utils.timezone import now
from rest_framework.exceptions import APIException, NotAuthenticated, NotFound, ParseError, PermissionDenied
from rest_framework.response import Response

from .security import integer, object_body

logger = logging.getLogger("stoopwatch.shim")


class NativeStateUnavailable(APIException):
    status_code = 502
    default_detail = "The investigation service is temporarily unavailable. Refresh to retry."
    default_code = "backend_unavailable"


class NativeStateMismatch(NotFound):
    default_detail = "The saved investigation reference does not match this service's run state."
    default_code = "investigation_state_mismatch"


def command_body(value):
    """Accept the stock browser/API contract; extensions belong only to our subclass."""
    from rest_framework import serializers
    from sentry.seer.endpoints.group_ai_autofix import ExplorerAutofixRequestSerializer

    class HunchCommandSerializer(ExplorerAutofixRequestSerializer):
        # Keep full project/user guidance; execution is bounded by model capacity.
        user_context = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
        hunch_request_id = serializers.UUIDField(required=False)
        hunch_expected_revision = serializers.IntegerField(required=False, min_value=0)

    serializer = HunchCommandSerializer(data=object_body(value))
    serializer.is_valid(raise_exception=True)
    result = dict(serializer.validated_data)
    if result["step"] not in {"root_cause", "solution", "code_changes", "open_pr", "coding_agent_handoff"}:
        raise ParseError("Hunch supports investigation, proposed fixes and a Markdown handoff")
    if result.get("stopping_point") not in {None, "root_cause", "solution"}:
        raise ParseError("Hunch stops at investigation or a proposed fix; automatic coding is unavailable")
    if "run_id" in result:
        result["run_id"] = integer(result["run_id"], "run_id")
    for name in ("sentry_run_id", "hunch_request_id"):
        if name in result:
            result[name] = str(result[name])
    # Native Sentry gives the UUID precedence when both identifiers are supplied.
    if "sentry_run_id" in result:
        result.pop("run_id", None)
    if "insert_index" in result and result["insert_index"] < 0:
        raise ParseError("insert_index must be nonnegative")
    continuing = "run_id" in result or "sentry_run_id" in result
    extensions = {"hunch_request_id", "hunch_expected_revision"}.intersection(result)
    if extensions and (not continuing or len(extensions) != 2):
        raise ParseError("Hunch continuation identity requires both a request UUID and current revision")
    if not continuing and (result["step"] != "root_cause" or "insert_index" in result):
        raise ParseError("Investigate this issue before continuing or re-running a step")
    return result


def hunch_state(run, state, user_id):
    """Find the authoritative Hunch revision and verify the initiating user."""
    hunch = state.metadata.get("hunch")
    if not isinstance(hunch, dict) or hunch.get("run_id") != run.seer_run_state_id or type(hunch.get("revision")) is not int:
        raise NativeStateUnavailable("The investigation has no usable current revision. Refresh to retry.")
    if hunch.get("owner_user_id") != user_id:
        raise PermissionDenied("Only the initiating user may continue this investigation.")
    return hunch


def continuation_command(command, run, state, user_id):
    """Bind an ordinary native continuation to its authorized current revision."""
    if "hunch_request_id" in command:
        return command
    if state.status == "processing":
        return Response({"detail": "A step is already running for this investigation", "code": "run_in_flight",
                         "run_id": run.seer_run_state_id, "sentry_run_id": str(run.uuid)}, status=409)
    hunch = hunch_state(run, state, user_id)
    if hunch.get("delivery_pending"):
        return Response({"detail": "Sentry is still receiving the previous result; retry shortly",
                         "code": "run_in_flight", "run_id": run.seer_run_state_id,
                         "sentry_run_id": str(run.uuid)}, status=409)
    if "insert_index" in command:
        index = command["insert_index"]
        if index >= len(state.blocks) or (state.blocks[index].message.metadata or {}).get("step") != command["step"]:
            raise ParseError("The selected block does not belong to the requested investigation step")
    identity = {key: value for key, value in command.items() if key not in {"run_id", "sentry_run_id", "referrer"}}
    identity.update(revision=hunch["revision"], user_id=user_id)
    # Same run/revision/operation produces one command across concurrent requests.
    # A native POST has no client nonce; a later explicit rerun is a new operation.
    return {**command, "hunch_request_id": request_identity(run, identity), "hunch_expected_revision": hunch["revision"]}


def request_identity(run, operation):
    return str(uuid5(UUID(str(run.uuid)), json.dumps(operation, sort_keys=True, separators=(",", ":"))))


def feature_payload(group, command, run_id=None):
    from sentry.seer.agent.on_completion_hook import extract_hook_definition
    from sentry.seer.autofix.feature.models import (
        AutofixFeaturePayload,
        CodeChangesStepArgs,
        RCAStepArgs,
        SolutionStepArgs,
    )
    from sentry.seer.autofix.on_completion_hook import AutofixOnCompletionHook
    from sentry.seer.autofix.steps import AutofixStep

    # Native code/PR/agent actions all prepare the portable handoff. They never
    # invoke a coding agent or manufacture a patch/PR. The result says this in
    # the stock code-changes card, irrespective of which UI launched the action.
    step = AutofixStep("code_changes" if command["step"] in {"open_pr", "coding_agent_handoff"} else command["step"])
    args = {AutofixStep.ROOT_CAUSE: RCAStepArgs, AutofixStep.SOLUTION: SolutionStepArgs,
            AutofixStep.CODE_CHANGES: CodeChangesStepArgs}[step]
    payload = AutofixFeaturePayload(
        group_id=group.id, project_id=group.project_id,
        short_id=group.qualified_short_id or str(group.id),
        title=group.title or "Unknown error", culprit=group.culprit or "unknown",
        on_completion_hook=extract_hook_definition(AutofixOnCompletionHook, call_on_failure=True),
        step=step, step_args=args(),
        existing_run_id=run_id, user_context=command.get("user_context"),
        stopping_point=command.get("stopping_point", step.value),
    ).dict()
    # A selected native block reruns its whole Hunch stage. It does not edit
    # transcript history; completed output is replaced only after success.
    # Hunch owns these identity fields. The native payload model remains untouched.
    if run_id is not None:
        payload.update(hunch_request_id=command["hunch_request_id"],
                       hunch_expected_revision=command["hunch_expected_revision"])
    return payload


def dispatch(request, group, command):
    from sentry.auth.principal import acting_user_id
    from sentry.seer.agent.client_utils import (
        enqueue_seer_run,
        get_proxy_headers,
        make_feature_run_request,
    )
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
        state = fetch_state(group, existing.run, user_id)
        if "hunch_request_id" not in command:
            command = continuation_command(command, existing.run, state, user_id)
            if isinstance(command, Response):
                return command.data, command.status_code
    body = {"feature_id": "autofix", "referrer": command.get("referrer", "stoopwatch"),
            "payload": feature_payload(group, command, existing.run.seer_run_state_id if existing else None),
            "proxy_headers": get_proxy_headers(),
            "agent_run_options": {"enable_coding": False, "enable_write_pull_request": False,
                                  "enable_pr_context_tools": False, "is_context_engine_enabled": False}}
    if existing is None:
        def create_agent_run(run):
            SeerAgentRun.objects.create(
                run=run, title=f"Hunch — {group.qualified_short_id or group.id}"[:256],
                source="autofix", project=group.project, group=group,
                extras={"referrer": body["referrer"], "stopping_point": command.get("stopping_point", command["step"])},
            )
        run = enqueue_seer_run(organization=group.organization, run_type=SeerRunType.FEATURE_RUN,
                               body=body, viewer_context=viewer, user_id=user_id,
                               referrer=body["referrer"], on_run_created=create_agent_run, flush=True)
    else:
        run = existing.run
        body.update(ref=str(run.uuid), external_idempotency_key=str(run.uuid))
        response = make_feature_run_request(body, viewer_context=viewer)
        if response.status >= 400:
            return response.json(), response.status
        run.update(last_triggered_at=now())
    result = {"run_id": run.seer_run_state_id, "sentry_run_id": str(run.uuid), "feature_id": "autofix"}
    if command["step"] == "coding_agent_handoff":
        # This response is also consumed by the command palette. Its stock
        # handoff UI can display a provider explanation without a JS override.
        result.update(successes=[], failures=[{"repo_name": "Hunch", "failure_type": "handoff_only",
            "error_message": "Hunch prepares hunch.md for your external agent. No coding agent was launched. Open Hunch tools, then select Download hunch.md."}])
    return result, 202


def mirror_state(mirror, *, failed=False):
    """Represent native lifecycle without inventing a Hunch report or revision."""
    if failed:
        return unavailable_state(mirror, "mirror_failed",
            "Sentry could not start this investigation. Check service logs, then start a new investigation when ready.")
    return {"autofix": {"run_id": mirror.run.seer_run_state_id, "sentry_run_id": str(mirror.run.uuid),
        "feature_id": "autofix", "status": "processing", "blocks": [], "failure_reason": None,
        "stoopwatch": {"mirror_pending": True, "mirror_failed": False, "owner_user_id": mirror.run.user_id,
                       "message": "Sentry is creating the investigation. Waiting for the service to acknowledge it."}}}


def unavailable_state(mirror, reason, message):
    return {"autofix": None, "stoopwatch": {
        reason: True, "sentry_run_id": str(mirror.run.uuid), "message": message,
    }}


def missing_state(group, mirror, *, mismatch=False):
    """A native mirror is not a usable run when its service state is absent.

    Stock Sentry can start a new analysis from ``autofix: null``. The owned
    client retains the missing identity and explanation instead of silently
    displaying another run or inventing a result/revision for this one.
    """
    run = mirror.run
    reason = "state_mismatch" if mismatch else "state_missing"
    logger.warning("native_%s organization_id=%s project_id=%s group_id=%s run_id=%s sentry_run_id=%s",
        reason, group.organization.id, group.project_id, group.id, run.seer_run_state_id, run.uuid,
        extra={"organization_id": group.organization.id, "project_id": group.project_id,
               "group_id": group.id, "run_id": run.seer_run_state_id, "sentry_run_id": str(run.uuid)})
    message = ("Sentry's saved investigation reference does not match the state in the configured Stoopwatch service. "
               if mismatch else "Sentry lists this investigation, but its saved state is unavailable in the configured Stoopwatch service. ")
    return unavailable_state(mirror, reason, message + "You can start a new investigation; it will make new model calls.")


def fetch_state(group, run, user_id):
    """Read current native state, preserving safe access and dependency errors."""
    from sentry.seer.agent.client_utils import fetch_run_status

    try:
        state = fetch_run_status(run.seer_run_state_id, group.organization,
            viewer_context={"organization_id": group.organization.id, "user_id": user_id})
    except Exception as error:
        from sentry.seer.models import SeerApiError

        if not isinstance(error, SeerApiError):
            raise
        if error.status == 404:
            raise NotFound("The investigation state was not found in the configured service.") from None
        if error.status == 401:
            raise NotAuthenticated("The investigation service could not authenticate this request.") from None
        if error.status == 403:
            raise PermissionDenied("Current access does not permit reading this investigation.") from None
        logger.warning("native_state_failed organization_id=%s project_id=%s group_id=%s run_id=%s upstream_status=%s",
            group.organization.id, group.project_id, group.id, run.seer_run_state_id, error.status,
            extra={"organization_id": group.organization.id, "project_id": group.project_id, "group_id": group.id,
                   "run_id": run.seer_run_state_id, "upstream_status": error.status})
        raise NativeStateUnavailable() from None
    expected = {"organization_id": group.organization.id, "project_id": group.project_id, "group_id": group.id,
                "sentry_run_id": str(run.uuid)}
    metadata = state.metadata
    if state.run_id != run.seer_run_state_id or not isinstance(metadata, dict) or any(
            type(metadata.get(key)) is not type(value) or metadata.get(key) != value for key, value in expected.items()):
        raise NativeStateMismatch()
    return state


def read(request, group):
    from sentry.auth.principal import acting_user_id
    from sentry.seer.models.run import SeerAgentRun, SeerRunMirrorStatus

    filters = {"run__organization_id": group.organization.id, "source": "autofix",
               "group_id": group.id, "project_id": group.project_id}
    selected = request.GET.get("sentry_run_id")
    if selected is not None:
        try:
            filters["run__uuid"] = UUID(selected)
        except (ValueError, TypeError, AttributeError):
            raise ParseError("sentry_run_id must be a run UUID") from None
    mirror = (SeerAgentRun.objects.filter(**filters).select_related("run").order_by("-run__last_triggered_at").first())
    if mirror is None:
        if selected is not None:
            raise NotFound("The selected investigation does not belong to this issue")
        return {"autofix": None}
    failed = mirror.run.mirror_status == SeerRunMirrorStatus.FAILED
    if failed or mirror.run.seer_run_state_id is None:
        return mirror_state(mirror, failed=failed)
    try:
        state = fetch_state(group, mirror.run, acting_user_id(request.user))
    except NotFound as error:
        mismatch = isinstance(error, NativeStateMismatch)
        response = missing_state(group, mirror, mismatch=mismatch)
        if selected is not None:
            raise NotFound({"detail": response["stoopwatch"]["message"],
                            "code": "investigation_state_mismatch" if mismatch else "investigation_state_missing",
                            "sentry_run_id": str(mirror.run.uuid)}) from None
        return response
    return {"autofix": {"run_id": state.run_id, "sentry_run_id": str(mirror.run.uuid), "feature_id": "autofix",
        "status": state.status, "failure_reason": state.failure_reason,
        "stoopwatch": state.metadata.get("hunch"),
        "blocks": [block.dict() for block in state.blocks], "updated_at": state.updated_at,
        "pending_user_input": state.pending_user_input.dict() if state.pending_user_input else None,
        "repo_pr_states": {}, "coding_agents": {}}}


def repository_state(state):
    """Expose repositories actually inspected by the authorized completed stage."""
    run = state.get("autofix")
    if run is None:
        return {"repos": []}
    hunch = run.get("stoopwatch") or {}
    repos = []
    for repository in hunch.get("repositories", []):
        owner, _, name = repository["full_name"].rpartition("/")
        repos.append({"name": name, "owner": owner, "repo_name": repository["full_name"],
            "provider": repository["provider"], "external_id": repository["external_id"],
            "integration_id": repository.get("integration_id"),
            # Hunch records the inspected branch, which need not be the default.
            "default_branch": "",
            "has_read_access": True, "has_write_access": False,
            "stoopwatch": {"checked_out_branch": repository["branch"], "commit": repository["commit"],
                           "access": "read_only"}})
    return {"repos": repos}

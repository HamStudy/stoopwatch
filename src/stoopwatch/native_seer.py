"""Sentry 26.11's native Autofix protocol, backed by the Hunch workflow.

This adapter translates transport contracts only. It does not run agents,
persist a second workflow, or claim code changes that Hunch did not perform.
"""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .domain import Scope, StageRequest, StoopwatchError, StrictModel
from .providers import validate_profile

HOOK = "sentry.seer.autofix.on_completion_hook.AutofixOnCompletionHook"
STEPS = {"root_cause": "investigate", "solution": "refine", "code_changes": "handoff"}
NATIVE_STATUS = {"queued": "processing", "running": "processing", "completed": "completed",
                 "failed": "error", "cancelled": "error"}


class Hook(StrictModel):
    module_path: Literal[HOOK]
    call_on_failure: bool = False


class FeaturePayload(BaseModel):
    # Sentry owns the surrounding issue summary and agent-options envelope.
    # Evidence is fetched afresh under the current principal, not trusted here.
    model_config = ConfigDict(extra="ignore")
    group_id: StrictInt = Field(gt=0)
    project_id: StrictInt = Field(gt=0)
    step: str
    existing_run_id: StrictInt | None = Field(default=None, gt=0)
    user_context: str | None = None
    insert_index: StrictInt | None = Field(default=None, ge=0)
    stopping_point: str | None = None
    step_args: dict[str, Any] = Field(default_factory=dict)
    on_completion_hook: Hook
    hunch_request_id: UUID | None = None
    hunch_expected_revision: StrictInt | None = Field(default=None, ge=0)


class FeatureRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    feature_id: str
    ref: UUID
    external_idempotency_key: UUID
    payload: FeaturePayload


class StateRequest(StrictModel):
    organization_id: StrictInt = Field(gt=0)
    run_id: StrictInt = Field(gt=0)


class BatchRequest(StrictModel):
    run_ids: list[StrictInt]


class BriefRequest(Scope):
    run_id: StrictInt = Field(gt=0)
    sentry_run_id: UUID


class StopPayload(StrictModel):
    type: str
    request_id: UUID
    expected_revision: StrictInt = Field(ge=0)


class UpdateRequest(BriefRequest):
    payload: StopPayload


def artifact(key, data, reason):
    return {"key": key, "data": data, "reason": reason}


def project_state(run, principal, *, can_write):
    """Project validated reports into native blocks and owned Hunch metadata."""
    current_step = next(step for step, stage in STEPS.items() if stage == run["current_stage"])
    latest = run["artifacts"].get(run["completed_stage"], {})
    report = latest.get("report")
    last_command = run["commands"][-1] if run["commands"] else {}
    error = last_command.get("error")
    owner = run["owner_user_id"] == principal.actor.user_id
    delivery_pending = run.get("native_delivery_pending", False)
    hunch = {"run_id": run["id"], "revision": run["revision"],
             "scope": run["scope"], "status": run["status"], "current_stage": run["current_stage"],
             "completed_stage": run["completed_stage"], "owner_user_id": run["owner_user_id"],
             "brief_available": bool(latest.get("brief")), "error": error, "report": report,
             "event_id": latest.get("context", {}).get("event_id"),
             "repositories": [{key: repository[key] for key in ("repository_id", "external_id", "provider", "full_name",
                 "integration_id", "branch", "commit") if key in repository} for repository in latest.get("repositories", [])],
             "can_refine": bool(owner and can_write and run.get("project_enabled", True) and report and run["status"] in {"completed", "failed"}
                                and not delivery_pending),
             "can_cancel": bool(owner and can_write and run["status"] in {"queued", "running"}),
             "delivery_pending": delivery_pending,
             "delivery_status": run.get("native_delivery_status"),
             "delivery_error": ({"kind": run["native_delivery_error"],
                 "message": ({
                     "dead_letter": "Callback delivery paused after a permanent rejection. An operator can retry or abandon delivery.",
                     "abandoned": "An operator abandoned callback delivery for this result.",
                 }.get(run.get("native_delivery_status"),
                       "Hunch could not notify Sentry of this result. Delivery will retry automatically."))}
                 if run.get("native_delivery_error") else None)}
    blocks = []
    reports = dict(run["artifacts"])
    active = run["status"] in {"queued", "running"}
    if active:
        stages = list(STEPS.values())
        for stage in stages[stages.index(run["current_stage"]):]:
            # Prior briefs stay available in Hunch tools, but an active rerun
            # must not present its previous result as the new native completion.
            reports.pop(stage, None)
    # An investigation already produces a validated proposed fix. A native
    # root-cause→solution request can publish both pieces from that same report;
    # it does not invent a second model stage or automatically execute code.
    complete_proposal = (not active and run.get("native_stopping_point") == "solution"
                         and run["completed_stage"] == "investigate")
    if complete_proposal:
        reports["refine"] = reports.get("investigate")
        if run["status"] == "completed":
            current_step = "solution"
    if not active and run.get("native_stopping_point") == "code_changes" and run["completed_stage"] == "refine":
        reports["handoff"] = reports["refine"]
        if run["status"] == "completed":
            current_step = "code_changes"
    for stage, step in STEPS.items():
        result = reports.get(step)
        if result is None:
            continue
        value = result["report"]
        if stage == "root_cause":
            native = artifact("root_cause", {"one_line_description": value["summary"],
                "five_whys": [], "cause": value["diagnosis"],
                "reproduction_steps": value["reproduction_steps"]}, "Hunch investigation")
        elif stage == "solution":
            native = artifact("solution", {"one_line_summary": value["summary"], "steps": [
                {"title": f"Step {index}", "description": text}
                for index, text in enumerate(value["proposed_fix"], 1)]}, "Hunch proposed fix")
        else:
            # The stock code card displays the assistant message when there
            # are no file patches. Hunch's artifact is a document handoff.
            native = artifact("hunch_handoff", {"brief_available": True}, "Hunch Markdown handoff; no source changes")
        content = (f"## Hunch: root cause\n\n{value['diagnosis']}" if stage == "root_cause" else
                   "## Hunch: proposed fix\n\n" + "\n".join(f"{index}. {text}" for index, text in enumerate(value["proposed_fix"], 1)))
        if stage == "code_changes":
            content = handoff_message()
        blocks.append({"id": f"hunch-{run['id']}-{stage}", "timestamp": run["updated_at"], "loading": False,
            "message": {"role": "assistant", "content": content, "metadata": {"step": stage}},
            "artifacts": [native]})
    if active:
        # Stock Sentry recognizes this exact native sentinel as unfinished.
        text = "Thinking..."
    elif error:
        text = error["message"]
    elif not run.get("project_enabled", True):
        text = "Hunch is disabled for this project. Saved evidence is unavailable."
    else:
        text = (handoff_message() if report and current_step == "code_changes" else
                "Hunch's investigation brief is ready." if report else "Hunch was cancelled.")
    blocks.append({"id": f"hunch-{run['id']}-status", "timestamp": run["updated_at"], "loading": active,
        # Stock Sentry treats any artifact, or any assistant message other than
        # this native sentinel, as a completed section even while processing.
        "message": {"role": "assistant", "content": text,
                    "metadata": {"step": current_step}},
        "artifacts": []})
    return {"run_id": run["id"], "blocks": blocks, "status": NATIVE_STATUS[run["status"]],
            "updated_at": run["updated_at"], "owner_user_id": run["owner_user_id"], "repo_pr_states": {},
            "failure_reason": error["kind"] if error else None,
            # Stop the native pipeline at the delivered stage. Handoff contains
            # no patches and must never trigger automatic PR creation.
            "metadata": {**run["scope"], "sentry_run_id": run["sentry_run_id"],
                         "stopping_point": current_step, "hunch": hunch}}


def handoff_message():
    # Stock SeerMarkdown strips links to routes outside its compiled React
    # router. Point to the extension's actual controls without inventing a
    # clickable native route or overriding the Markdown renderer.
    return ("## Hunch: ready for your coding agent\n\n"
            "Hunch collected the evidence and proposed a fix. It has not edited source, run tests, "
            "created a pull request, or launched a coding agent.\n\n"
            "Open **Hunch tools**, then select **Download hunch.md**, and give the document to "
            "your chosen coding agent. It contains the findings, proposed changes and verification plan. "
            "Use Hunch tools to refine the investigation.")


class NativeSeer:
    def __init__(self, services):
        self.services = services

    async def setup(self, scope, principal):
        service = self.services
        await service.bridge.authorize(scope, principal)
        problems = []
        enabled = model_configured = credentials_configured = False
        try:
            policy = await service.configuration.project(scope)
            enabled = True
            names = set(policy.stage_profiles.values()) | {policy.profile}
            profiles = [await service.configuration.model(scope.organization_id, name) for name in sorted(names)]
            model_configured = bool(profiles)
            for profile, credentials in profiles:
                validate_profile(profile, credentials)
                await service.configuration._capabilities(profile)
            credentials_configured = bool(profiles)
        except StoopwatchError as error:
            if not enabled and error.kind == "forbidden":
                problems.append({"code": "project_disabled", "message": "Enable Hunch for this project in settings."})
            elif error.kind in {"configuration", "model_metadata", "settings_encryption_unavailable", "invalid_request"}:
                problems.append({"code": error.kind, "message": "Check the selected model profiles and credentials in settings."})
            else:
                raise
        return {"ready": enabled and model_configured and credentials_configured,
                "enabled": enabled, "model_configured": model_configured,
                "credentials_configured": credentials_configured, "problems": problems,
                "capabilities": ["investigate", "solution", "refine", "cancel", "brief"]}

    async def start(self, request, principal):
        service, payload = self.services, request.payload
        if request.feature_id != "autofix" or payload.step not in STEPS:
            raise StoopwatchError("unsupported", "Hunch supports investigation, proposed fixes and a Markdown handoff; code changes and pull requests are not available")
        if request.ref != request.external_idempotency_key:
            raise StoopwatchError("invalid_request", "The native run reference and idempotency key must match")
        if payload.stopping_point not in {None, "root_cause", "solution"} and not (
                payload.step == "code_changes" and payload.stopping_point == "code_changes"):
            raise StoopwatchError("unsupported", "Hunch stops at investigation or a proposed fix; code changes and publication are unavailable")
        if payload.insert_index is not None:
            raise StoopwatchError("unsupported", "Hunch does not support editing previous conversation blocks")
        # Native repository pins are untrusted suggestions, not access grants
        # or overrides of project policy. Hunch resolves current authorized
        # repositories itself and records the commits it actually inspects.
        scope = Scope(organization_id=principal.organization_id, project_id=payload.project_id, group_id=payload.group_id)
        principal.assert_scope(scope)
        await service.bridge.authorize(scope, principal, write=True)
        await service.configuration.project(scope)
        if payload.existing_run_id is not None:
            if payload.hunch_request_id is None or payload.hunch_expected_revision is None:
                raise StoopwatchError("invalid_request", "Continuation requires a Hunch request ID and current revision")
            stored_scope = await service.store.native.scope(scope.organization_id, payload.existing_run_id)
            if stored_scope != scope:
                raise StoopwatchError("not_found", "The Hunch run was not found for this issue")
        elif payload.step != "root_cause":
            raise StoopwatchError("conflict", "Investigate this issue before requesting a proposed fix")
        elif payload.hunch_request_id is not None or payload.hunch_expected_revision is not None:
            raise StoopwatchError("invalid_request", "New investigations use Sentry's native run reference")
        native = {"feature_id": "autofix", "step": payload.step, "run_uuid": str(request.ref),
                  "stopping_point": payload.stopping_point or payload.step,
                  "hook": payload.on_completion_hook.model_dump(mode="json")}
        stage = STEPS[payload.step]
        if stage == "handoff" and payload.user_context and payload.user_context.strip():
            # Native “add context & retry” must use the feedback, rather than
            # merely downloading the same document again.
            stage = "refine"
        accepted = await service.store.submit(StageRequest(request_id=payload.hunch_request_id or request.ref,
            scope=scope, capability="hunch", stage=stage, run_id=payload.existing_run_id,
            expected_revision=payload.hunch_expected_revision, instruction=payload.user_context), principal, native=native)
        service.activity.emit("command_queued", **scope.model_dump(), run_id=accepted.run_id,
            command_id=str(accepted.command_id), capability="hunch", stage=stage)
        return {"run_id": accepted.run_id}

    async def _read(self, request, principal):
        if request.organization_id != principal.organization_id:
            raise StoopwatchError("forbidden", "The requested organization does not match the caller")
        service = self.services
        scope = await service.store.native.scope(request.organization_id, request.run_id)
        principal.assert_scope(scope)
        access = await service.bridge.authorization(scope, principal)
        reference = await service.store.native.reference(request.organization_id, request.run_id)
        if isinstance(request, BriefRequest) and str(request.sentry_run_id) != reference:
            raise StoopwatchError("not_found", "The native reference does not belong to this Hunch run")
        run = await service.store.read(scope, request.run_id)
        run = {**run, "sentry_run_id": reference}
        try:
            await service.configuration.project(scope)
        except StoopwatchError as error:
            if error.kind != "forbidden":
                raise
            # Turning a project off must not strand cancellation/completion.
            # Expose lifecycle only; saved evidence remains unavailable.
            run = {**run, "artifacts": {}, "project_enabled": False}
        else:
            await service.workflow.authorize_artifacts(scope, principal, run)
        return run, access.get("can_write", False)

    async def state(self, request, principal):
        run, can_write = await self._read(request, principal)
        return {"session": project_state(run, principal, can_write=can_write)}

    async def batch(self, request, principal):
        data = {}
        for identifier in set(request.run_ids):
            if identifier <= 0:
                raise StoopwatchError("invalid_request", "Run IDs must be positive integers")
            try:
                session = (await self.state(StateRequest(organization_id=principal.organization_id, run_id=identifier), principal))["session"]
            except StoopwatchError as error:
                if error.kind in {"not_found", "forbidden"}:
                    continue
                raise
            data[str(identifier)] = {"status": session["status"]}
        return {"data": data}

    async def update(self, request, principal):
        if request.payload.type != "stop":
            raise StoopwatchError("unsupported", "Use the native solution action to refine a Hunch brief; this update is not supported")
        service = self.services
        scope = await service.store.native.scope(request.organization_id, request.run_id)
        if scope != Scope.model_validate(request.model_dump(exclude={"run_id", "sentry_run_id", "payload"})):
            raise StoopwatchError("not_found", "The Hunch run was not found for this issue")
        reference = await service.store.native.reference(request.organization_id, request.run_id)
        if str(request.sentry_run_id) != reference:
            raise StoopwatchError("not_found", "The native reference does not belong to this Hunch run")
        await service.bridge.authorize(scope, principal, write=True)
        result = await service.store.cancel(scope, request.run_id, principal,
            request.payload.expected_revision, request_id=request.payload.request_id)
        service.activity.emit("cancel_requested", **scope.model_dump(), run_id=request.run_id)
        return result

    async def brief(self, request, principal):
        run, _ = await self._read(request, principal)
        scope = Scope.model_validate(request.model_dump(exclude={"run_id", "sentry_run_id"}))
        if run["scope"] != scope.model_dump():
            raise StoopwatchError("not_found", "The Hunch run was not found for this issue")
        if not run.get("project_enabled", True):
            raise StoopwatchError("forbidden", "This Sentry project is not enabled in Stoopwatch")
        return self.services.workflow.export(run)


ROUTES = {"agent/feature/run": (FeatureRequest, "start"), "agent/setup": (Scope, "setup"),
          "explorer/state": (StateRequest, "state"), "explorer/runs/by-ids": (BatchRequest, "batch"),
          "explorer/update": (UpdateRequest, "update"),
          "explorer/brief": (BriefRequest, "brief")}

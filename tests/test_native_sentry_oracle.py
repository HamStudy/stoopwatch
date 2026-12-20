"""Execute pinned Sentry's actual contracts without starting its infrastructure.

Set STOOPWATCH_SENTRY_SOURCE to an unmodified Sentry 26.11 checkout.
Framework/database/HTTP boundaries are stubbed; the native payload model,
outbox enqueue, state model and completion decisions are real.
"""

import ast
import enum
import importlib.util
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Literal, NamedTuple
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import test_shim  # noqa: F401 -- initialize the shared Django/DRF test boundary
from pydantic import BaseModel, Field

from stoopwatch.domain import Actor, Principal
from stoopwatch.native_seer import HOOK, FeatureRequest, project_state

SOURCE = os.getenv("STOOPWATCH_SENTRY_SOURCE")
pytestmark = [pytest.mark.skipif(not SOURCE, reason="Set STOOPWATCH_SENTRY_SOURCE to the pristine pinned Sentry checkout"),
              pytest.mark.filterwarnings("ignore::pydantic.warnings.PydanticDeprecatedSince20"),
              pytest.mark.filterwarnings("ignore:Valid config keys have changed in V2:UserWarning")]


def select(relative, name, namespace, *, member=None):
    path = Path(SOURCE) / "src/sentry/seer" / relative
    tree = ast.parse(path.read_text(), filename=str(path))
    node = next(item for item in tree.body if getattr(item, "name", None) == name)
    if member:
        node = next(item for item in node.body if getattr(item, "name", None) == member)
    if isinstance(node, ast.FunctionDef):
        node.decorator_list = []
    code = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(code), str(path), "exec"), namespace)
    return namespace[member or name]


@pytest.fixture
def native(monkeypatch):
    test_shim.host.reset()
    module = ModuleType("stoopwatch_pinned_native_oracle")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    values = module.__dict__
    values.update(enum=enum, StrEnum=enum.StrEnum, Any=Any, Literal=Literal, UUID=UUID,
        dataclass=dataclass, BaseModel=BaseModel, Field=Field, SeerCommitAuthor=Any,
        logger=logging.getLogger(__name__), metrics=SimpleNamespace(incr=Mock()))
    select("autofix/constants.py", "AutofixReferrer", values)
    select("autofix/utils.py", "AutofixStoppingPoint", values)
    select("autofix/steps.py", "AutofixStep", values)
    # The source enum's operation lookup is used by the billing boundary.
    values["SeerOperation"] = SimpleNamespace(AUTOFIX_ROOT_CAUSE="root_cause", AUTOFIX_SOLUTION="solution")
    from rest_framework import serializers

    utils = ModuleType("sentry.utils")
    utils.metrics = values["metrics"]
    monkeypatch.setitem(sys.modules, utils.__name__, utils)
    path = Path(SOURCE) / "src/sentry/api/serializers/rest_framework/base.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_serializer_oracle", path)
    base = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, base)
    spec.loader.exec_module(base)
    values.update(serializers=serializers, CamelSnakeSerializer=base.CamelSnakeSerializer,
                  USER_CONTEXT_MAX_LENGTH=10000)
    serializer = select("endpoints/group_ai_autofix.py", "ExplorerAutofixRequestSerializer", values)
    endpoint = ModuleType("sentry.seer.endpoints.group_ai_autofix")
    endpoint.ExplorerAutofixRequestSerializer = serializer
    monkeypatch.setitem(sys.modules, endpoint.__name__, endpoint)

    hook = ModuleType("sentry.seer.autofix.on_completion_hook")
    hook.AutofixOnCompletionHook = object
    monkeypatch.setitem(sys.modules, hook.__name__, hook)
    return values


def state_fixture(stage, stopping_point=None):
    report = {"summary": "Observed symptom", "diagnosis": "Supported diagnosis",
              "reproduction_steps": ["Reproduction"], "proposed_fix": ["Proposed change"]}
    run = {"id": 7, "sentry_run_id": "11111111-1111-4111-8111-111111111111",
           "scope": {"organization_id": 41, "project_id": 59, "group_id": 71},
           "revision": 4, "status": "completed", "owner_user_id": 73, "current_stage": stage,
           "completed_stage": stage, "updated_at": "2026-12-19T00:00:00Z", "commands": [],
           "artifacts": {"investigate": {"report": report, "brief": {"content": "Brief"}}}}
    if stage in {"refine", "handoff"}:
        run["artifacts"][stage] = run["artifacts"]["investigate"]
    principal = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)
    return project_state({**run, "native_stopping_point": stopping_point}, principal, can_write=True)


@pytest.mark.parametrize("stage,stopping_point", [("investigate", None), ("refine", None), ("investigate", "solution"), ("handoff", "code_changes")])
def test_actual_state_model_preserves_hunch_artifact_and_hook_stops(native, monkeypatch, stage, stopping_point):
    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_state_oracle", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    state = module.SeerRunState(**state_fixture(stage, stopping_point))
    serialized = state.model_dump()
    assert "metadata" not in serialized
    assert not any(item["key"] == "hunch" for block in serialized["blocks"] for item in block["artifacts"])
    assert state.metadata["hunch"]["can_refine"]
    select("autofix/autofix_agent.py", "get_current_step", native)
    select("autofix/on_completion_hook.py", "get_run_stopping_point", native)
    native["STOPPING_POINT_TO_STEP"] = {value: native["AutofixStep"](value.value)
        for value in native["AutofixStoppingPoint"] if value.value != "open_pr"}
    continuation = select("autofix/on_completion_hook.py", "AutofixOnCompletionHook", native, member="_maybe_continue_pipeline")
    forbidden = Mock(side_effect=AssertionError("Hunch must not automatically dispatch further work"))
    cls = SimpleNamespace(_get_handoff_config_if_applicable=forbidden, _get_next_step=forbidden, _push_changes=forbidden)
    assert native["get_current_step"](state)[0].value == (stopping_point or ("root_cause" if stage == "investigate" else "solution"))
    continuation(cls, SimpleNamespace(id=41), 7, state, SimpleNamespace(id=71))
    forbidden.assert_not_called()


@pytest.mark.parametrize("handoff_step", ["code_changes", "open_pr", "coding_agent_handoff"])
def test_shim_dispatch_uses_unmodified_native_payload_outbox_and_continuation(native, monkeypatch, handoff_step):
    from contextlib import nullcontext

    from stoopwatch_sentry.native_dispatch import command_body, dispatch

    class HookModel(BaseModel):
        module_path: str
        call_on_failure: bool

    native.update(OnCompletionHookDefinition=HookModel)
    for name in ("RepoPin", "RCAStepArgs", "SolutionStepArgs", "CodeChangesStepArgs", "PrIterationStepArgs",
                 "AutofixFeaturePayload"):
        if name == "RCAStepArgs":
            repo_pin = native["RepoPin"]
            native["RepoPins"] = dict[str, repo_pin]
        model = select("autofix/feature/models.py", name, native)
        model.model_rebuild()
    assert "hunch_request_id" not in native["AutofixFeaturePayload"].model_fields
    assert "hunch_expected_revision" not in native["AutofixFeaturePayload"].model_fields

    def install(name, **values):
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)

    run = SimpleNamespace(id=1, uuid=uuid4(), seer_run_state_id=7, mirror_status="live",
                          update=Mock(), refresh_from_db=Mock())
    mirror = SimpleNamespace(run=run, source="autofix")
    mirrors, wires = [], []
    class Outbox:
        def __init__(self, **values):
            self.values = values
        def save(self):
            body = self.values["payload"]["body"]
            wires.append(json.loads(json.dumps({**body, "ref": str(run.uuid),
                "external_idempotency_key": str(run.uuid)})))
    class FlushError(Exception):
        pass
    run_type = SimpleNamespace(FEATURE_RUN=SimpleNamespace(value="feature_run"))
    create_run = Mock(return_value=run)
    native.update(SeerRun=SimpleNamespace(objects=SimpleNamespace(create=create_run)),
        outbox_context=lambda *_a, **_k: nullcontext(), transaction=SimpleNamespace(atomic=lambda **_: nullcontext()),
        router=SimpleNamespace(db_for_write=lambda _: "default"), CellOutbox=Outbox,
        OutboxScope=SimpleNamespace(SEER_SCOPE="seer"), OutboxCategory=SimpleNamespace(SEER_RUN_CREATE="create"),
        _sanitize_json_strings=lambda value: value, OutboxFlushError=FlushError, OutboxDatabaseError=FlushError,
        SeerRunMirrorStatus=SimpleNamespace(LIVE="live", FAILED="failed"), now=lambda: None)
    enqueue = select("agent/client_utils.py", "enqueue_seer_run", native)
    def continue_request(body, **kwargs):
        wires.append(json.loads(json.dumps(body)))
        return SimpleNamespace(status=200)
    install("sentry.auth.principal", acting_user_id=lambda _: 73)
    state_data = state_fixture("investigate")
    state = SimpleNamespace(run_id=7, metadata={**state_data["metadata"], "sentry_run_id": str(run.uuid)},
        status=state_data["status"], blocks=[SimpleNamespace(
        message=SimpleNamespace(**block["message"]), artifacts=[SimpleNamespace(**artifact) for artifact in block["artifacts"]])
        for block in state_data["blocks"]])
    fetch = Mock(return_value=state)
    install("sentry.seer.agent.client_utils", enqueue_seer_run=enqueue, get_proxy_headers=lambda: None,
            make_feature_run_request=continue_request, fetch_run_status=fetch)
    install("sentry.seer.agent.on_completion_hook", extract_hook_definition=lambda *_a, **_k:
            HookModel(module_path=HOOK, call_on_failure=True))
    install("sentry.seer.autofix.feature.models", **{name: native[name] for name in
            ("AutofixFeaturePayload", "RCAStepArgs", "SolutionStepArgs", "CodeChangesStepArgs")})
    install("sentry.seer.autofix.steps", AutofixStep=native["AutofixStep"])
    install("sentry.seer.autofix.feature.dispatch", require_autofix_run_for_group=lambda *_a, **_k: mirror)
    install("sentry.seer.endpoints.utils", resolve_seer_run=lambda *_a, **_k: SimpleNamespace(seer_run_state_id=7))
    install("sentry.seer.models", SeerPermissionError=type("SeerPermissionError", (Exception,), {}))
    install("sentry.seer.models.run", SeerRunType=run_type,
            SeerAgentRun=SimpleNamespace(objects=SimpleNamespace(create=lambda **values: mirrors.append(values))))
    group = SimpleNamespace(id=71, project_id=59, project=SimpleNamespace(id=59), organization=SimpleNamespace(id=41),
                            qualified_short_id="TEST-1", title="Example", culprit="example")
    request = SimpleNamespace(user=SimpleNamespace(id=73))
    result, status = dispatch(request, group, command_body({"step": "root_cause", "referrer": "api.web"}))
    assert status == 202 and result["sentry_run_id"] == str(run.uuid)
    assert create_run.call_args.kwargs["referrer"] == "api.web"
    assert mirrors[0]["source"] == "autofix" and mirrors[0]["group"] is group
    assert mirrors[0]["extras"]["stopping_point"] == "root_cause"
    assert wires[0]["agent_run_options"]["enable_coding"] is False
    initial = FeatureRequest.model_validate(wires[0])
    assert initial.payload.step == initial.payload.stopping_point == "root_cause"
    assert initial.payload.hunch_request_id is None
    request_id = uuid4()
    command = command_body({"step": "solution", "run_id": 7, "user_context": "Consider tests",
                            "hunch_request_id": str(request_id), "hunch_expected_revision": 4})
    result, status = dispatch(request, group, command)
    assert status == 202 and len(mirrors) == 1
    wire = FeatureRequest.model_validate(wires[-1])
    assert wire.ref == wire.external_idempotency_key == run.uuid
    assert wire.payload.hunch_request_id == request_id and wire.payload.hunch_expected_revision == 4
    assert wire.payload.step == wire.payload.stopping_point == "solution"
    assert wire.payload.existing_run_id == 7 and wire.payload.user_context == "Consider tests"
    run.update.assert_called_once()
    fetch.assert_called_once()
    # Ordinary native browser continuations have no Hunch-specific fields.
    for body in ({"step": "solution", "run_id": 7, "referrer": "api.web"},
                 {"step": "root_cause", "sentry_run_id": str(run.uuid), "insert_index": 0,
                  "user_context": "Check the newly observed evidence", "referrer": "api.web"}):
        result, status = dispatch(request, group, command_body(body))
        assert status == 202 and result["sentry_run_id"] == str(run.uuid)
        wire = FeatureRequest.model_validate(wires[-1])
        assert wire.ref == run.uuid and wire.payload.existing_run_id == 7
        assert wire.payload.hunch_request_id is not None and wire.payload.hunch_expected_revision == 4
        assert wire.payload.step == body["step"] and wire.payload.insert_index is None
    fetch.assert_called_with(7, group.organization, viewer_context={"organization_id": 41, "user_id": 73})
    assert len(mirrors) == 1

    # The stock root-cause Re-run action must continue a genuinely failed run
    # with stable request identity, rather than admitting a second investigation.
    state.status = "error"
    failed_retry = command_body({"step": "root_cause", "sentry_run_id": str(run.uuid), "insert_index": 0})
    dispatch(request, group, failed_retry)
    failed_wire = FeatureRequest.model_validate(wires[-1])
    dispatch(request, group, failed_retry)
    assert FeatureRequest.model_validate(wires[-1]).payload.hunch_request_id == failed_wire.payload.hunch_request_id
    assert failed_wire.payload.existing_run_id == 7 and failed_wire.payload.step == "root_cause"
    assert len(mirrors) == 1
    state.status = "completed"

    # A stale continuation never silently turns into new paid work. New native
    # Start Analysis is a separate root_cause request with no old run identity.
    import stoopwatch_sentry.native_dispatch as native_dispatch
    from rest_framework.exceptions import NotFound

    with monkeypatch.context() as missing:
        missing.setattr(native_dispatch, "fetch_state", Mock(side_effect=NotFound("Missing service state")))
        before = len(wires)
        with pytest.raises(NotFound):
            dispatch(request, group, failed_retry)
        assert len(wires) == before and len(mirrors) == 1

    # Each stock API entry reaches the same read-only handoff transport. Native
    # retry feedback survives camel-case normalization and contributes to the
    # idempotency identity without ever enabling coding/publication tools.
    state_data = state_fixture("handoff", "code_changes")
    state.metadata = {**state_data["metadata"], "sentry_run_id": str(run.uuid)}
    state.blocks = [SimpleNamespace(message=SimpleNamespace(**block["message"]),
        artifacts=[SimpleNamespace(**item) for item in block["artifacts"]]) for block in state_data["blocks"]]
    for feedback in ("", "  Check retries against the new evidence.  "):
        body = {"step": handoff_step, "sentryRunId": str(run.uuid), "userContext": feedback, "referrer": "api.web"}
        if handoff_step == "coding_agent_handoff":
            body["integration_id"] = 123
        if handoff_step == "open_pr":
            body["repo_name"] = "team/project"
        if handoff_step == "code_changes":
            body["insert_index"] = next(index for index, block in enumerate(state_data["blocks"])
                                         if block["message"]["metadata"]["step"] == "code_changes")
        result, status = dispatch(request, group, command_body(body))
        assert status == 202 and result["sentry_run_id"] == str(run.uuid)
        wire = FeatureRequest.model_validate(wires[-1])
        assert wire.payload.step == wire.payload.stopping_point == "code_changes"
        assert wire.payload.user_context == feedback and wire.payload.insert_index is None
        assert wire.payload.existing_run_id == 7 and wire.payload.hunch_expected_revision == 4
        assert not any(wires[-1]["agent_run_options"].values())
        if handoff_step == "coding_agent_handoff":
            assert result["successes"] == [] and result["failures"][0]["failure_type"] == "handoff_only"
            assert "No coding agent was launched" in result["failures"][0]["error_message"]
        identity = wire.payload.hunch_request_id
        dispatch(request, group, command_body(body))
        assert FeatureRequest.model_validate(wires[-1]).payload.hunch_request_id == identity
        if not feedback:
            no_feedback_identity = identity
        else:
            assert identity != no_feedback_identity
    assert len(mirrors) == 1, "Continuations must not create another native mirror"



@pytest.mark.parametrize("response_status,changed_identity", [(status, None) for status in (200, 401, 403, 404, 503)] + [
    (200, field) for field in ("run_id", "organization_id", "project_id", "group_id", "sentry_run_id", "absent_uuid",
                              "metadata_none", "metadata_absent")])
def test_shim_read_uses_native_state_transport_and_preserves_hunch_actions(native, monkeypatch, caplog, response_status, changed_identity):
    from rest_framework.exceptions import APIException
    from stoopwatch_sentry.native_dispatch import read

    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_read_oracle", path)
    models = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, models)
    spec.loader.exec_module(models)
    calls = []
    def state_request(body, **kwargs):
        calls.append((body, kwargs))
        session = state_fixture("refine")
        session["metadata"]["sentry_run_id"] = str(run.uuid)
        if changed_identity == "run_id":
            session["run_id"] = 8
        elif changed_identity == "metadata_none":
            session["metadata"] = None
        elif changed_identity == "metadata_absent":
            session.pop("metadata")
        elif changed_identity == "absent_uuid":
            session["metadata"].pop("sentry_run_id")
        elif changed_identity is not None:
            session["metadata"][changed_identity] = str(uuid4()) if changed_identity == "sentry_run_id" else 999
        return SimpleNamespace(status=response_status, json=lambda: {"session": session})
    error = select("models/seer_api_models.py", "SeerApiError", native)
    native.update(AgentStateRequest=dict, SeerRunState=models.SeerRunState, make_agent_state_request=state_request)
    fetch = select("agent/client_utils.py", "fetch_run_status", native)
    run = SimpleNamespace(uuid=uuid4(), seer_run_state_id=7, mirror_status="live", user_id=73)
    query = Mock()
    query.filter.return_value = query.select_related.return_value = query.order_by.return_value = query
    query.first.return_value = SimpleNamespace(run=run)
    for name, attributes in {
        "sentry.auth.principal": {"acting_user_id": lambda _: 73},
        "sentry.seer.models": {"SeerApiError": error},
        "sentry.seer.agent.client_utils": {"fetch_run_status": fetch},
        "sentry.seer.models.run": {"SeerAgentRun": SimpleNamespace(objects=query),
                                   "SeerRunMirrorStatus": SimpleNamespace(FAILED="failed")},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    request, group = SimpleNamespace(user=object(), GET={}), SimpleNamespace(id=71, project_id=59, organization=SimpleNamespace(id=41))
    if response_status in {401, 403, 503}:
        with pytest.raises(APIException) as caught:
            read(request, group)
        assert caught.value.status_code == (502 if response_status == 503 else response_status)
        if response_status == 503:
            assert "native_state_failed" in caplog.text and "upstream_status=503" in caplog.text
        return
    result = read(request, group)
    if response_status == 404 or changed_identity:
        reason = "state_mismatch" if changed_identity else "state_missing"
        assert result["autofix"] is None
        assert result["stoopwatch"][reason] is True
        assert result["stoopwatch"]["sentry_run_id"] == str(run.uuid)
        assert "revision" not in result["stoopwatch"]
        assert "new model calls" in result["stoopwatch"]["message"]
        assert f"native_{reason}" in caplog.text
        assert "Supported diagnosis" not in json.dumps(result)
        request.GET = {"sentry_run_id": str(run.uuid)}
        with pytest.raises(APIException) as selected_missing:
            read(request, group)
        assert selected_missing.value.status_code == 404
        assert selected_missing.value.detail["code"] == f"investigation_{reason}"
        assert selected_missing.value.detail["sentry_run_id"] == str(run.uuid)
        assert query.filter.call_args.kwargs["run__uuid"] == run.uuid
        if changed_identity:
            from stoopwatch_sentry.native_dispatch import NativeStateMismatch, fetch_state
            with pytest.raises(NativeStateMismatch):
                fetch_state(group, run, 73)
        return
    assert result["autofix"]["sentry_run_id"] == str(run.uuid)
    assert result["autofix"]["stoopwatch"]["can_refine"]
    assert calls == [({"run_id": 7, "organization_id": 41},
                      {"viewer_context": {"organization_id": 41, "user_id": 73}})]
    assert query.filter.call_args.kwargs == {"run__organization_id": 41, "source": "autofix", "group_id": 71, "project_id": 59}
    request.GET = {"sentry_run_id": str(run.uuid)}
    assert read(request, group)["autofix"]["sentry_run_id"] == str(run.uuid)
    assert query.filter.call_args.kwargs["run__uuid"] == run.uuid
    request.GET = {"sentry_run_id": "not-a-uuid"}
    with pytest.raises(APIException) as invalid:
        read(request, group)
    assert invalid.value.status_code == 400
    request.GET = {"sentry_run_id": str(uuid4())}
    query.first.return_value = None
    with pytest.raises(APIException) as missing:
        read(request, group)
    assert missing.value.status_code == 404  # Never silently show the latest run.


def test_shim_keeps_stock_analysis_write_scopes_without_hosted_product_permission(native):
    from django.urls import resolve

    native["GroupAiPermission"] = type("HostedPermission", (), {"scope_map": {"GET": ["event:read"]}})
    permission = select("endpoints/group_ai_autofix.py", "GroupAutofixPermission", native)
    route = resolve("/api/0/organizations/4512603652161536/issues/12/autofix/", urlconf=test_shim)
    shim_permission = route.func.cls.permission_classes[0]
    assert shim_permission.scope_map["POST"] == permission.scope_map["POST"]
    assert not issubclass(shim_permission, native["GroupAiPermission"])


@pytest.mark.parametrize("suffix,method", [("issues/12/autofix/setup/", "GET"), ("issues/12/stoopwatch/bridge/", "POST"),
    ("issues/12/stoopwatch/cancel/", "POST"), ("seer/explorer-chat/", "POST"), ("seer/explorer-chat/7/", "GET"),
    ("seer/explorer-update/7/", "POST"), ("seer/runs/", "GET"), ("seer/setup-check/", "GET"), ("seer/onboarding-check/", "GET")])
def test_native_scope_audit_accepts_visibility_query_without_widening_read_admission(monkeypatch, suffix, method):
    from django.test import override_settings
    from django.urls import resolve

    package = ModuleType("sentry")
    package.options = SimpleNamespace(get=lambda _: True)
    monkeypatch.setitem(sys.modules, "sentry", package)
    path = Path(SOURCE) / "src/sentry/auth/scope_declaration.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_scope_oracle", path)
    audit = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, audit)
    spec.loader.exec_module(audit)
    capture = Mock()
    monkeypatch.setattr(audit, "capture_message", capture)
    route = resolve(f"/api/0/organizations/4512603652161536/{suffix}", urlconf=test_shim)
    permissions = route.func.cls.permission_classes
    assert "seer:write" not in permissions[0].scope_map[method]
    with override_settings(SENTRY_SCOPE_HIERARCHY_MAPPING={}):
        # Demonstrate that native auditing really notices the original gap.
        with audit.bind_endpoint_scope_declaration(endpoint="fixture", method=method, permission_classes=permissions[:1]):
            audit.check_scope_declaration("seer:write")
        capture.assert_called_once()
        capture.reset_mock()
        with audit.bind_endpoint_scope_declaration(endpoint="fixture", method=method, permission_classes=permissions):
            audit.check_scope_declaration("seer:write")
        capture.assert_not_called()


@pytest.mark.parametrize("body,expected", [
    ({"step": "root_cause", "referrer": "api.web"}, {"step": "root_cause", "referrer": "api.web"}),
    ({"step": "solution", "run_id": 7, "referrer": "api.web"},
     {"step": "solution", "run_id": 7, "referrer": "api.web"}),
    ({"step": "root_cause", "run_id": 7, "insert_index": 0, "user_context": "Check the resolver", "referrer": "api.web"},
     {"step": "root_cause", "run_id": 7, "insert_index": 0, "user_context": "Check the resolver", "referrer": "api.web"}),
    ({"step": "root_cause", "stopping_point": "root_cause", "referrer": "api.web"},
     {"step": "root_cause", "stopping_point": "root_cause", "referrer": "api.web"}),
    ({"step": "solution", "stopping_point": "solution", "referrer": "api.web"},
     {"step": "root_cause", "stopping_point": "solution", "referrer": "api.web"}),
    ({"step": "solution", "runId": "7", "userContext": "  Preserve guidance  ", "referrer": "api.web"},
     {"step": "solution", "run_id": 7, "user_context": "  Preserve guidance  ", "referrer": "api.web"}),
])
def test_actual_native_serializer_accepts_stock_browser_requests(native, body, expected):
    client, csrf = test_shim.browser()
    response = client.post(test_shim.PAGE.removesuffix("setup/"), json.dumps(body), content_type="application/json",
                           HTTP_X_CSRFTOKEN=csrf)
    assert response.status_code == 202, response.content
    assert test_shim.host.calls[-1] == ("native_dispatch", 12, expected)


def test_native_uuid_precedence_and_extension_validation(native):
    from rest_framework.exceptions import APIException
    from stoopwatch_sentry.native_dispatch import command_body

    run_uuid, request_uuid = str(uuid4()), str(uuid4())
    result = command_body({"step": "solution", "run_id": 99, "sentry_run_id": run_uuid,
                           "hunch_request_id": request_uuid, "hunch_expected_revision": 2})
    assert result == {"step": "solution", "sentry_run_id": run_uuid,
                      "hunch_request_id": request_uuid, "hunch_expected_revision": 2}
    for value in [
        {"step": []}, {"step": "code_changes"}, {"stopping_point": "open_pr"}, {"step": "solution"},
        {"run_id": -1}, {"run_id": 7, "insert_index": -1}, {"run_id": 7, "hunch_request_id": "bad"},
        {"run_id": 7, "hunch_request_id": request_uuid},
        {"run_id": 7, "hunch_request_id": request_uuid, "hunch_expected_revision": True},
        {"hunch_request_id": request_uuid, "hunch_expected_revision": 0},
        {"user_context": {"private": "value"}},
    ]:
        with pytest.raises(APIException) as caught:
            command_body(value)
        assert caught.value.status_code == 400
    assert command_body({"referrer": "api.web", "enable_coding": True}) == {"step": "root_cause", "referrer": "api.web"}
    long_guidance = "Context without an application-imposed character cutoff. " * 1000
    assert command_body({"user_context": long_guidance})["user_context"] == long_guidance


def test_plain_native_continuation_uses_revision_identity_and_checks_actual_blocks(native, monkeypatch):
    from rest_framework.exceptions import ParseError, PermissionDenied
    from rest_framework.response import Response
    from stoopwatch_sentry.native_dispatch import command_body, continuation_command

    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_continue_oracle", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    state = module.SeerRunState(**state_fixture("refine"))
    run = SimpleNamespace(uuid=uuid4(), seer_run_state_id=7)
    command = command_body({"step": "solution", "sentry_run_id": str(run.uuid), "referrer": "api.web"})
    result = continuation_command(command, run, state, 73)
    assert result["hunch_expected_revision"] == 4
    assert UUID(result["hunch_request_id"]).version == 5
    assert continuation_command(command, run, state, 73) == result
    changed = continuation_command({**command, "user_context": "Additional evidence"}, run, state, 73)
    assert changed["hunch_request_id"] != result["hunch_request_id"]
    retry = continuation_command(command_body({"step": "root_cause", "run_id": 7, "insert_index": 0,
                                               "referrer": "api.web"}), run, state, 73)
    assert retry["step"] == "root_cause" and retry["hunch_expected_revision"] == 4
    with pytest.raises(ParseError, match="selected block"):
        continuation_command({**command, "insert_index": 0}, run, state, 73)
    with pytest.raises(ParseError, match="selected block"):
        continuation_command({**command, "insert_index": 99}, run, state, 73)
    with pytest.raises(PermissionDenied):
        continuation_command(command, run, state, 74)
    state.status = "processing"
    blocked = continuation_command(command, run, state, 73)
    assert isinstance(blocked, Response) and blocked.status_code == 409
    assert blocked.data["code"] == "run_in_flight" and blocked.data["sentry_run_id"] == str(run.uuid)
    # Explicit identity remains replayable even after its original acceptance.
    assert continuation_command(result, run, state, 73) == result


@pytest.fixture
def explorer(native, monkeypatch):
    from rest_framework.response import Response

    native["_CODE_MODE_VALUES"] = frozenset({"off", "only"})
    for name in ("CodeModeField", "PageLocationSerializer", "SeerAgentChatSerializer"):
        select("endpoints/organization_seer_agent_chat.py", name, native)
    chat = ModuleType("sentry.seer.endpoints.organization_seer_agent_chat")
    chat.SeerAgentChatSerializer = native["SeerAgentChatSerializer"]
    monkeypatch.setitem(sys.modules, chat.__name__, chat)
    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_explorer_state_oracle", path)
    models = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, models)
    spec.loader.exec_module(models)
    test_shim.host.reset()
    group = test_shim.host.group
    group.organization = SimpleNamespace(id=4512603652161536)
    run = SimpleNamespace(uuid=uuid4(), seer_run_state_id=7, user_id=7)
    mirror = SimpleNamespace(run=run, group=group)
    query = Mock()
    query.filter.return_value = query.select_related.return_value = query
    query.first.return_value = mirror
    state = models.SeerRunState(**state_fixture("investigate"))
    state.metadata.update(organization_id=4512603652161536, project_id=4, group_id=12, sentry_run_id=str(run.uuid))
    state.metadata["hunch"]["owner_user_id"] = 7
    fetch = Mock(return_value=state)
    resolve = Mock(return_value=SimpleNamespace(seer_run_state_id=7, uuid=str(run.uuid)))
    class Group:
        DoesNotExist = type("DoesNotExist", (Exception,), {})
        objects = Mock()
    def get_group(**fields):
        if fields != {"id": 12, "project__organization_id": 4512603652161536}:
            raise Group.DoesNotExist()
        return group
    Group.objects.select_related.return_value.get.side_effect = get_group
    for name, values in {
        "sentry.auth.principal": {"acting_user_id": lambda user: user.id},
        "sentry.models.group": {"Group": Group},
        "sentry.seer.models.run": {"SeerAgentRun": SimpleNamespace(objects=query)},
        "sentry.seer.endpoints.utils": {"resolve_seer_run": resolve},
        "sentry.seer.agent.client_utils": {"fetch_run_status": fetch},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    client, csrf = test_shim.browser()
    test_shim.host.backend = {"run_id": 7, "sentry_run_id": str(run.uuid)}
    prefix = "/api/0/organizations/4512603652161536/seer/"
    def post(path, value, token=csrf):
        return client.post(prefix+path, json.dumps(value), content_type="application/json", HTTP_X_CSRFTOKEN=token)
    return SimpleNamespace(client=client, post=post, prefix=prefix, run=run, group=group,
                           mirror=mirror, state=state, fetch=fetch, resolve=resolve, query=query, Response=Response)


def test_native_explorer_browser_messages_use_issue_scope_current_revision_and_actual_serializer(explorer):
    payload = {"query": "Explain the failing request", "insert_index": 0,
        "page_location": {"name": "/organizations/:orgSlug/issues/:groupId/", "params": {"groupId": "12"},
                          "query": {}, "url": "/organizations/test/issues/12/"},
        "on_page_context": '{"nodes":[]}', "page_name": "/issues/:groupId/",
        "sent_at": ["2026-12-19T00:00:00Z"], "override_bash_mode_enabled": False,
        "override_code_mode_enable": "only"}
    assert explorer.post("explorer-chat/", payload, token="").status_code == 403
    response = explorer.post("explorer-chat/", payload)
    assert response.status_code == 202 and response.json()["sentry_run_id"] == str(explorer.run.uuid)
    operation, issue_id, command = test_shim.host.calls[-1]
    assert operation == "native_dispatch" and issue_id == 12
    assert command["step"] == "root_cause" and command["stopping_point"] == "solution"
    assert "Explain the failing request" in command["user_context"]
    assert "verify against current issue evidence" in command["user_context"]
    assert not command.get("enable_coding")
    path = f"explorer-chat/{explorer.run.uuid}/"
    session = explorer.client.get(explorer.prefix+path).json()["session"]
    assert session["blocks"][0]["artifacts"][0]["key"] == "root_cause"
    assert not any(item["key"] == "hunch" for block in session["blocks"] for item in block["artifacts"])
    response = explorer.post(path, {**payload, "insert_index": len(explorer.state.blocks)})
    assert response.status_code == 202
    command = test_shim.host.calls[-1][2]
    assert command["step"] == "solution" and command["hunch_expected_revision"] == 4
    assert UUID(command["hunch_request_id"])
    assert explorer.post(path, {**payload, "insert_index": 0}).status_code == 202
    assert test_shim.host.calls[-1][2]["step"] == "root_cause"
    explorer.resolve.assert_called_with(str(explorer.run.uuid), explorer.group.organization, for_continue=True, user_id=7)
    assert explorer.query.filter.call_args.kwargs == {"run__organization_id": 4512603652161536,
        "group__project__organization_id": 4512603652161536, "source": "autofix", "run__uuid": explorer.run.uuid}


def test_native_explorer_rejects_unscoped_work_and_enforces_live_project_access(explorer):
    assert explorer.post("explorer-chat/", {"query": "Investigate"}).status_code == 400
    assert explorer.post("explorer-chat/", {"query": "Investigate", "page_location": {"params": {"groupId": "99"}}}).status_code == 404
    assert explorer.post("explorer-chat/", {"query": "Investigate", "override_bash_mode_enabled": True}).status_code == 400
    path = f"explorer-chat/{explorer.run.uuid}/"
    test_shim.host.run_write = False
    assert explorer.post(path, {"query": "Follow up"}).status_code == 403
    explorer.fetch.assert_not_called()
    test_shim.host.read = False
    assert explorer.client.get(explorer.prefix+path).status_code == 403
    explorer.fetch.assert_not_called()
    test_shim.host.read = test_shim.host.run_write = True
    explorer.resolve.return_value = explorer.Response({"session": {"status": "processing"}})
    assert explorer.client.get(explorer.prefix+path).json() == {"session": {"status": "processing"}}
    explorer.fetch.assert_not_called()


def test_native_explorer_interrupt_binds_cancellation_to_owner_and_current_revision(explorer):
    path = f"explorer-update/{explorer.run.uuid}/"
    explorer.state.status = "processing"
    response = explorer.post(path, {"payload": {"type": "interrupt"}})
    assert response.status_code == 202 and response.json()["run_id"] == 7
    operation, cancellation = test_shim.host.calls[-1]
    assert operation == "update" and cancellation["project_id"] == 4 and cancellation["group_id"] == 12
    assert cancellation["payload"]["type"] == "stop" and cancellation["payload"]["expected_revision"] == 4
    first_request_id = cancellation["payload"]["request_id"]
    assert explorer.post(path, {"payload": {"type": "interrupt"}}).status_code == 202
    assert test_shim.host.calls[-1][1]["payload"]["request_id"] == first_request_id
    explorer.state.metadata["hunch"]["owner_user_id"] = 8
    assert explorer.post(path, {"payload": {"type": "interrupt"}}).status_code == 403
    assert explorer.post(path, {"payload": {"type": "create_pr"}}).status_code == 400



@pytest.mark.parametrize("type_filter", ["explorer", "feature_run", "literal-title"])
def test_native_run_list_reuses_search_filters_and_preserves_scope_and_true_run_type(native, monkeypatch, type_filter):
    from django.db.models import Q
    from stoopwatch_sentry.native_explorer import runs_query

    native.update(NamedTuple=NamedTuple, Q=Q, _SEER_RUN_TYPES=frozenset({"explorer", "feature_run"}),
                  ParenExpression=type("Paren", (), {}), AggregateFilter=type("Aggregate", (), {}),
                  _ID_FIELDS={"project": "agent__project_id", "group": "agent__group_id"}, FIELD_MAPPINGS={"source": "agent__source"})
    for name in ("SearchKey", "SearchValue", "SearchFilter"):
        select("../api/event_search.py", name, native)
    select("runs_search.py", "_validate_type", native)
    apply = select("runs_search.py", "apply_filters", native)
    key, value, token = (native[name] for name in ("SearchKey", "SearchValue", "SearchFilter"))
    filters = [token(key("mine"), "=", value(True, use_raw_value=True)),
               token(key("agent"), "=", value(True, use_raw_value=True)),
               token(key("text" if type_filter == "literal-title" else "type"), "=",
                     value("type:explorer" if type_filter == "literal-title" else type_filter, use_raw_value=True))]
    parser = Mock(return_value=filters)
    queryset = Mock()
    queryset.filter.return_value = queryset.distinct.return_value = queryset
    model = SimpleNamespace(objects=SimpleNamespace(filter=Mock(return_value=queryset)))
    for name, values in {
        "sentry.api.event_search": {"SearchFilter": native["SearchFilter"], "parse_search_query": parser},
        "sentry.seer.runs_search": {"apply_filters": apply, "search_config": object()},
        "sentry.seer.models.run": {"SeerRun": model},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    organization = SimpleNamespace(id=41)
    assert runs_query("native search input", organization, 73, [59]) is queryset
    model.objects.filter.assert_called_once_with(organization=organization, agent__source="autofix",
                                               agent__project_id__in=[59], agent__group__isnull=False)
    calls = queryset.filter.call_args_list
    assert calls[0].kwargs == {"user_id": 73} and calls[1].kwargs == {"agent__isnull": False}
    if type_filter == "explorer":
        assert len(calls) == 2
    elif type_filter == "feature_run":
        assert calls[2].args == (Q(type__in=["feature_run"]),)
    else:
        assert calls[2].kwargs == {"agent__title__icontains": "type:explorer"}

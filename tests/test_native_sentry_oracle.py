"""Execute pinned Sentry's actual contracts without starting its infrastructure.

Set STOOPWATCH_SENTRY_SOURCE to a Sentry 26.11 checkout with our source patch.
Only framework/database/HTTP boundaries are stubbed; the serializer, trigger,
dispatch, payload model, continuation client and completion decisions are real.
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
from typing import Any, Literal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, Field
from rest_framework import serializers

from stoopwatch.domain import Actor, Principal
from stoopwatch.native_seer import HOOK, FeatureRequest, project_state

SOURCE = os.getenv("STOOPWATCH_SENTRY_SOURCE")
pytestmark = [pytest.mark.skipif(not SOURCE, reason="Set STOOPWATCH_SENTRY_SOURCE to the patched pinned Sentry checkout"),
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
    hook = ModuleType("sentry.seer.autofix.on_completion_hook")
    hook.AutofixOnCompletionHook = object
    monkeypatch.setitem(sys.modules, hook.__name__, hook)
    return values


def state_fixture(stage):
    report = {"summary": "Observed symptom", "diagnosis": "Supported diagnosis",
              "reproduction_steps": ["Reproduction"], "proposed_fix": ["Proposed change"]}
    run = {"id": 7, "scope": {"organization_id": 41, "project_id": 59, "group_id": 71},
           "revision": 4, "status": "completed", "owner_user_id": 73, "current_stage": stage,
           "completed_stage": stage, "updated_at": "2026-12-19T00:00:00Z", "commands": [],
           "artifacts": {"investigate": {"report": report, "brief": {"content": "Brief"}}}}
    if stage == "refine":
        run["artifacts"][stage] = run["artifacts"]["investigate"]
    principal = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)
    return project_state(run, principal, can_write=True)


@pytest.mark.parametrize("stage", ["investigate", "refine"])
def test_actual_state_model_preserves_hunch_artifact_and_hook_stops(native, monkeypatch, stage):
    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_state_oracle", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    state = module.SeerRunState(**state_fixture(stage))
    serialized = state.model_dump()
    assert "metadata" not in serialized
    assert serialized["blocks"][-1]["artifacts"][0]["key"] == "hunch"
    assert serialized["blocks"][-1]["artifacts"][0]["data"]["can_refine"]
    select("autofix/autofix_agent.py", "get_current_step", native)
    select("autofix/on_completion_hook.py", "get_run_stopping_point", native)
    native["STOPPING_POINT_TO_STEP"] = {value: native["AutofixStep"](value.value)
        for value in native["AutofixStoppingPoint"] if value.value != "open_pr"}
    continuation = select("autofix/on_completion_hook.py", "AutofixOnCompletionHook", native, member="_maybe_continue_pipeline")
    forbidden = Mock(side_effect=AssertionError("Hunch must not automatically dispatch further work"))
    cls = SimpleNamespace(_get_handoff_config_if_applicable=forbidden, _get_next_step=forbidden, _push_changes=forbidden)
    continuation(cls, SimpleNamespace(id=41), 7, state, SimpleNamespace(id=71))
    forbidden.assert_not_called()


def test_actual_serializer_trigger_dispatch_and_continuation_preserve_typed_identity(native):
    class SerializerBase(serializers.Serializer):
        @classmethod
        def __class_getitem__(cls, _):
            return cls

    class HookModel(BaseModel):
        module_path: str
        call_on_failure: bool

    native.update(CamelSnakeSerializer=SerializerBase, serializers=serializers,
        settings=SimpleNamespace(STOOPWATCH_ENABLED=True), USER_CONTEXT_MAX_LENGTH=10000,
        OnCompletionHookDefinition=HookModel)
    serializer_type = select("endpoints/group_ai_autofix.py", "ExplorerAutofixRequestSerializer", native)
    request_id, mirror = uuid4(), uuid4()
    serializer = serializer_type(data={"step": "solution", "run_id": 7, "user_context": "Consider tests",
        "hunch_request_id": str(request_id), "hunch_expected_revision": 4})
    assert serializer.is_valid(), serializer.errors
    data = serializer.validated_data
    assert data["hunch_request_id"] == request_id

    for name in ("RepoPin", "RCAStepArgs", "SolutionStepArgs", "CodeChangesStepArgs", "PrIterationStepArgs",
                 "AutofixFeaturePayload", "AutofixSingleRunPrInternalSettings", "AutofixSingleRunFeaturePayload"):
        if name == "RCAStepArgs":
            repo_pin = native["RepoPin"]
            native["RepoPins"] = dict[str, repo_pin]
        model = select("autofix/feature/models.py", name, native)
        model.model_rebuild()
    select("autofix/feature/dispatch.py", "AutofixFeatureArgs", native)
    select("autofix/feature/dispatch.py", "trigger_autofix_feature", native)
    trigger = select("autofix/autofix_agent.py", "trigger_autofix_agent", native)
    continuation = select("agent/client.py", "SeerAgentClient", native, member="continue_feature_run")
    wires = []
    run = SimpleNamespace(uuid=mirror, seer_run_state_id=7, update=Mock())

    class Client:
        viewer_context = None
        def __init__(self, **_):
            pass
        def _build_agent_run_options(self):
            return {}
        def continue_feature_run(self, **kwargs):
            return continuation(self, **kwargs)
        def start_feature_run(self, *, feature_id, payload, **_):
            capture({"feature_id": feature_id, "payload": payload, "ref": str(mirror),
                     "external_idempotency_key": str(mirror)})
            return run

    def capture(body, **_):
        # The outbox uses a JSON field, so no UUID objects may escape payloads.
        wires.append(json.loads(json.dumps(body)))
        return SimpleNamespace(status=200)

    native.update(SeerAgentClient=Client, SeerFeatureRunWireRequest=dict, AgentRunOptions=dict,
        FEATURE_ID="autofix", SINGLE_RUN_FEATURE_ID="autofix_single_run",
        check_autofix_billing=lambda *_a, **_k: False, should_use_single_run=lambda *_a, **_k: False,
        extract_hook_definition=lambda *_a, **_k: HookModel(module_path=HOOK, call_on_failure=True),
        collect_user_org_context=lambda *_a, **_k: {}, get_event_matched_project_repo_ids=lambda *_: [],
        get_proxy_headers=lambda: None, require_autofix_run_for_group=lambda *_: SimpleNamespace(run=run, source="autofix"),
        _assert_existing_run_belongs_to_group=lambda *_: None, _handle_step_started_events=lambda *_a, **_k: None,
        make_feature_run_request=capture, now=lambda: None,
        NoSeerQuotaException=type("NoSeerQuotaException", (Exception,), {}),
        SeerOutOfCreditsException=type("SeerOutOfCreditsException", (Exception,), {}),
        SeerPermissionError=type("SeerPermissionError", (Exception,), {}),
        PrIterationNoPullRequestException=type("PrIterationNoPullRequestException", (Exception,), {}))
    group = SimpleNamespace(id=71, project_id=59, project=SimpleNamespace(id=59), organization=SimpleNamespace(id=41),
        qualified_short_id="TEST-1", title="Example", culprit="example")
    endpoint_path = Path(SOURCE) / "src/sentry/seer/endpoints/group_ai_autofix.py"
    endpoint = next(node for node in ast.parse(endpoint_path.read_text()).body
                    if isinstance(node, ast.ClassDef) and node.name == "GroupAutofixEndpoint")
    call = next(node for node in ast.walk(endpoint) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name) and node.func.id == "trigger_autofix_agent")
    # Evaluate the actual endpoint expressions, so a serializer-only field that
    # was accidentally omitted or forwarded from the wrong local also fails.
    forwarded = {keyword.arg: eval(compile(ast.Expression(keyword.value), str(endpoint_path), "eval"), {"data": data})
                 for keyword in call.keywords if keyword.arg in {"hunch_request_id", "hunch_expected_revision"}}
    trigger(group, native["AutofixStep"](data["step"]), native["AutofixReferrer"].WEB, run_id=data["run_id"],
        user_context=data["user_context"], **forwarded)
    [wire] = wires
    assert wire["ref"] == wire["external_idempotency_key"] == str(mirror)
    payload = wire["payload"]
    assert payload["hunch_request_id"] == str(request_id) and payload["hunch_expected_revision"] == 4
    assert payload["existing_run_id"] == 7 and payload["step"] == "solution"
    assert FeatureRequest.model_validate(wire).payload.hunch_request_id == request_id
    native["_build_repo_pins"] = lambda *_: {"group/repository": native["RepoPin"](
        sha="a" * 40, base_sha="a" * 40, branch="main", base_branch="main")}
    trigger(group, native["AutofixStep"].ROOT_CAUSE, native["AutofixReferrer"].WEB)
    initial = FeatureRequest.model_validate(wires[-1])
    assert initial.payload.step_args["repo_pins"]["group/repository"]["sha"] == "a" * 40
    assert "hunch_request_id" not in wires[-1]["payload"]

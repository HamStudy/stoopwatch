"""Exercise unchanged native overview/SCM consumers with real Hunch projections."""

import ast
import importlib.util
import sys
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

from django.db import models
from django.http import QueryDict
from rest_framework.response import Response
from test_native_sentry_oracle import SOURCE, pytestmark, select, state_fixture  # noqa: F401
from test_native_sentry_oracle import native as native


def assignment(relative, name, namespace):
    path = Path(SOURCE) / "src/sentry/seer" / relative
    tree = ast.parse(path.read_text())
    node = next(item for item in tree.body if isinstance(item, ast.AnnAssign) and getattr(item.target, "id", None) == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)


def contracts(native, monkeypatch):
    path = Path(SOURCE) / "src/sentry/seer/agent/client_models.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_native_overview_state", path)
    state_models = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, state_models)
    spec.loader.exec_module(state_models)
    native.update(models=models, field=field, defaultdict=defaultdict, Collection=list, Sequence=list,
                  SeerRun=object, Group=object, Project=object, UUID=UUID, Response=Response,
                  RootCauseArtifactExtras=dict, SolutionArtifactExtras=dict, CodeChangesArtifactExtras=dict,
                  SeerRunMilestoneExtras=dict, single_run_root_cause_payload=Mock(return_value=None))
    select("models/run.py", "SeerRunMilestoneType", native)
    for name in ("_has_pull_request", "milestones_from_state"):
        select("milestones.py", name, native)
    assignment("endpoints/organization_seer_autofix_overview.py", "_PIPELINE", native)
    for name in ("_RunMilestones", "_serialize_issue", "_serialize_run"):
        select("endpoints/organization_seer_autofix_overview.py", name, native)
    return state_models


def test_unchanged_overview_consumes_real_hunch_milestones_and_status_without_hosted_access_gate(native, monkeypatch):
    state_models = contracts(native, monkeypatch)
    project = SimpleNamespace(id=59, slug="sample", platform="python")
    group = SimpleNamespace(id=71, project_id=59, project=project, qualified_short_id="TEST-1", title="Observed failure")
    run = SimpleNamespace(id=11, uuid=uuid4(), last_triggered_at=datetime(2026, 12, 19, tzinfo=UTC), seer_run_state_id=7)
    state = state_models.SeerRunState(**state_fixture("refine"))
    milestones = native["milestones_from_state"](state)
    assert set(milestones) == {"autofix_root_cause", "autofix_solution"}
    reached = native["_RunMilestones"](seer_run=run, group_id=71, extras_by_milestone=milestones)
    query = Mock()
    query.filter.return_value = query.select_related.return_value = query
    query.in_bulk.return_value = {71: group}
    request = SimpleNamespace(GET=QueryDict("expand=status&expand=issueStats"), user=SimpleNamespace(id=73))
    organization = SimpleNamespace(id=41)
    transport = Mock(return_value=SimpleNamespace(status=200, json=lambda: {"data": {"7": {"status": "completed"}}}))
    native.update(SeerViewerContext=dict, make_runs_by_ids_request=transport)
    native["fetch_run_statuses"] = select("agent/client_utils.py", "fetch_run_statuses", native)
    native.update(Group=SimpleNamespace(objects=query), _ISSUE_SORT_TO_SEARCH={}, _MAX_RUNS_PER_MILESTONE=100,
                  get_date_range_from_stats_period=lambda _: ("start", "end"),
                  serialize=Mock(return_value=[{"id": "71", "count": "12", "userCount": 3}]),
                  StreamGroupSerializerSnuba=Mock(), _pull_requests_by_seer_run_id=Mock(return_value={}),
                  SeerRunMilestoneType=native["SeerRunMilestoneType"])
    view = SimpleNamespace(get_projects=Mock(return_value=[project]), get_environments=Mock(return_value=[]),
                           _latest_run_per_group=Mock(return_value={71: reached}))
    get = select("endpoints/organization_seer_autofix_overview.py", "OrganizationSeerAutofixOverviewEndpoint", native, member="get")
    response = get(view, request, organization)
    assert response.status_code == 200
    by_milestone = response.data["runsByMilestone"]
    [visible] = by_milestone["autofix_solution"]
    assert visible["seerRunId"] == str(run.uuid) and visible["groupId"] == "71"
    assert visible["rootCause"]["oneLineDescription"] == "Observed symptom"
    assert visible["proposedFix"]["oneLineSummary"] == "Observed symptom"
    assert visible["issue"]["project"]["id"] == "59" and visible["issue"]["count"] == "12"
    assert visible["status"] == "completed" and visible["codeChanges"] == visible["pullRequests"] == []
    assert all(not rows for key, rows in by_milestone.items() if key != "autofix_solution")
    assert response.data["truncatedMilestones"] == []
    view._latest_run_per_group.assert_called_once_with(organization, [59], "start", "end")
    transport.assert_called_once_with({"run_ids": [7]}, viewer_context={"organization_id": 41})
    # A successful root-cause rerun really removes the previous solution milestone.
    new_state = state_models.SeerRunState(**state_fixture("investigate"))
    assert set(native["milestones_from_state"](new_state)) == {"autofix_root_cause"}


def test_unchanged_scm_info_scopes_native_uuids_and_reports_no_invented_pull_requests(native, monkeypatch):
    contracts(native, monkeypatch)
    organization, project = SimpleNamespace(id=41), SimpleNamespace(id=59)
    run = SimpleNamespace(id=11, uuid=uuid4())
    runs = Mock(return_value=[run])
    links = Mock()
    links.filter.return_value = links.select_related.return_value = links
    links.order_by.return_value = []
    native.update(SeerRun=SimpleNamespace(objects=SimpleNamespace(filter=runs)),
                  SeerRunPullRequest=SimpleNamespace(objects=links), _VISIBLE_PULL_REQUEST_FILTER=object(),
                  _AUTOFIX_AGENT_SOURCES=("autofix", "autofix_rca"))
    select("endpoints/organization_seer_autofix_overview.py", "_pull_requests_by_seer_run_id", native)
    get = select("endpoints/organization_seer_autofix_overview.py", "OrganizationSeerAutofixScmInfoEndpoint", native, member="get")
    view = SimpleNamespace(get_projects=Mock(return_value=[project]))
    request = SimpleNamespace(GET=QueryDict(f"runIds={run.uuid}"))
    response = get(view, request, organization)
    assert response.data == {"scmInfoByRunId": {str(run.uuid): {"pullRequests": []}}}
    runs.assert_called_once_with(uuid__in=[run.uuid], organization=organization, agent__project_id__in=[59],
                                 agent__source__in=("autofix", "autofix_rca"))
    assert get(view, SimpleNamespace(GET=QueryDict("runIds=invalid")), organization).status_code == 400


def test_unchanged_status_signer_keeps_human_viewer_when_overview_only_supplies_organization(native):
    @dataclass
    class Actor:
        type: str
        actor_id: int
        superuser: None = None

    @dataclass
    class Viewer:
        actor: Actor
        organization_id: int
        project_id: None = None

    actor_type = SimpleNamespace(USER="user", AGENT="agent", SERVICE_ACCOUNT="service_account")
    viewer = Viewer(Actor("user", 73), 41)
    native.update(Actor=Actor, ActorType=actor_type, replace=replace, get_viewer_context=lambda: viewer,
                  get_acting_user_id=lambda value: value.actor.actor_id)
    resolve = select("signed_seer_api.py", "_resolve_viewer_context", native)
    resolved = resolve({"organization_id": 41}, endpoint="/v1/automation/explorer/runs/by-ids")
    assert resolved == viewer and resolved.actor.actor_id == 73


async def test_hunch_batch_status_matches_native_overview_transport_and_current_read_authorization():
    from test_native_seer import PRINCIPAL, REPORT, SCOPE, service

    from stoopwatch.domain import StoopwatchError
    from stoopwatch.native_seer import BatchRequest

    services = service()
    services.store.read.return_value = {"id": 7, "scope": SCOPE.model_dump(), "revision": 4,
        "status": "completed", "owner_user_id": 73, "current_stage": "investigate", "completed_stage": "investigate",
        "updated_at": "2026-12-19T00:00:00Z", "commands": [], "artifacts": {"investigate": {"report": REPORT}}}
    result = await services.native.batch(BatchRequest(run_ids=[7, 7]), PRINCIPAL)
    assert result == {"data": {"7": {"status": "completed"}}}
    services.store.read.assert_awaited_once_with(SCOPE, 7)
    services.workflow.authorize_artifacts.assert_awaited_once()
    services.store.read.reset_mock()
    services.bridge.authorization.side_effect = StoopwatchError("forbidden", "Project access revoked")
    assert await services.native.batch(BatchRequest(run_ids=[7]), PRINCIPAL) == {"data": {}}
    services.store.read.assert_not_awaited()

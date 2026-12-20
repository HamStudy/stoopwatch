"""Native settings contracts with real serializers and explicit DB/permission boundaries."""

import os
import sys
from collections.abc import Mapping, Sequence
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import test_native_sentry_oracle as oracle
import test_shim_settings as boundary
from test_native_sentry_oracle import select

# isort: split
from django.test import Client, override_settings
from django.urls import clear_url_caches
from rest_framework.response import Response
from stoopwatch_sentry.native_settings import build_native_settings_urlpatterns

native = oracle.native
host = boundary.host
urlpatterns = []
PROJECT = f"/api/0/projects/{boundary.ORG}/4/seer/settings/"
PREFERENCES = f"/api/0/projects/{boundary.ORG}/4/seer/preferences/"
BULK = f"/api/0/organizations/{boundary.ORG}/seer/projects/"
pytestmark = pytest.mark.skipif(not os.getenv("STOOPWATCH_SENTRY_SOURCE"), reason="Set pristine pinned Sentry source")


@pytest.fixture(autouse=True)
def contracts(native, monkeypatch):
    host.reset()
    native.update(Any=Any, Sequence=Sequence, Mapping=Mapping,
        extend_schema_serializer=lambda **kwargs: lambda cls: cls,
        get_supported_scm_providers=lambda org: ["integrations:gitlab", "integrations:github"],
        get_valid_automated_run_stopping_points=lambda org: set(native["AutofixStoppingPoint"]),
        integration_service=SimpleNamespace(get_organization_integrations=lambda **kwargs: [object()]))
    select("autofix/constants.py", "AutofixAutomationTuningSettings", native)
    select("autofix/utils.py", "CodingAgentProviderType", native)
    select("autofix/utils.py", "AutomationCodingAgent", native)
    for name in ("BranchOverrideSerializer", "RepositorySerializer", "SeerAutomationHandoffConfigurationSerializer",
                 "ProjectSeerPreferencesSerializer"):
        select("endpoints/project_seer_preferences.py", name, native)
    for name in ("_BaseProjectSettingsUpdateSerializer", "ProjectSettingsUpdateSerializer",
                 "LegacyProjectSettingsUpdateSerializer", "LegacyBulkProjectSettingsUpdateSerializer"):
        select("endpoints/project_seer_settings.py", name, native)

    class ProjectPermission(boundary.ProjectPermission):
        scope_map = {**boundary.ProjectPermission.scope_map, "PUT": ["project:write"]}

    class OrganizationPermission(boundary.OrganizationPermission):
        scope_map = {**boundary.OrganizationPermission.scope_map, "PUT": ["org:write"]}

    monkeypatch.setattr(host, "project_settings_permission", ProjectPermission)
    monkeypatch.setattr(host, "organization_permission", OrganizationPermission)

    class Preferences(boundary.ProjectEndpoint):
        def get(self, request, project):
            return Response({"preference": {"repositories": [{"repository_id": 9, "instructions": "Use the existing tests"}],
                "automated_run_stopping_point": "code_changes", "automation_handoff": {"target": "claude_code_agent"},
                "autofix_automation_tuning": "always"}, "code_mapping_repos": []})

        def post(self, request, project):
            serializer = native["ProjectSeerPreferencesSerializer"](data=request.data,
                context={"organization": project.organization})
            serializer.is_valid(raise_exception=True)
            host.calls.append(("native_preferences", serializer.validated_data))
            return Response(status=204)

    class ProjectSettings(boundary.ProjectEndpoint):
        def get(self, request, project):
            return Response({"projectId": "4", "projectSlug": "fixture", "reposCount": 1,
                "scannerAutomation": True, "prIteration": True, "stoppingPoint": "open_pr"})

        def put(self, request, project):
            host.calls.append(("native_settings", request.data))
            return self.get(request, project)

    class OrganizationSettings(boundary.OrganizationEndpoint):
        def get(self, request, organization):
            return Response([{"projectId": "4", "projectSlug": "fixture", "reposCount": 1}])

        def put(self, request, organization):
            host.calls.append(("native_bulk_settings", request.data))
            return Response(status=204)

    for module_name, classes in (
        ("project_seer_preferences", {"ProjectSeerPreferencesEndpoint": Preferences,
            "ProjectSeerPreferencesSerializer": native["ProjectSeerPreferencesSerializer"]}),
        ("project_seer_settings", {"ProjectSeerSettingsEndpoint": ProjectSettings,
            "OrganizationSeerProjectSettingsEndpoint": OrganizationSettings,
            **{name: native[name] for name in ("LegacyProjectSettingsUpdateSerializer", "LegacyBulkProjectSettingsUpdateSerializer")}}),
    ):
        module = ModuleType("sentry.seer.endpoints." + module_name)
        module.__dict__.update(classes)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    global urlpatterns
    urlpatterns = build_native_settings_urlpatterns(host)
    with override_settings(ROOT_URLCONF=__name__):
        clear_url_caches()
        yield
    clear_url_caches()


def test_native_repository_preferences_preserve_branch_instructions_and_overrides():
    payload = {"repositories": [{"repositoryId": 9, "branchName": "release/main", "instructions": "Run the repository tests",
        "branchOverrides": [{"tagName": "environment", "tagValue": "production", "branchName": "release/stable"}]}],
        "automationHandoff": None, "automatedRunStoppingPoint": None}
    response = Client().post(PREFERENCES, payload, content_type="application/json")
    assert response.status_code == 204
    repository = host.calls[0][1]["repositories"][0]
    assert repository["repository_id"] == 9 and repository["branch_name"] == "release/main"
    assert repository["instructions"] == "Run the repository tests"
    assert repository["branch_overrides"][0]["branch_name"] == "release/stable"


@pytest.mark.parametrize("field,value", [
    ("automatedRunStoppingPoint", "root_cause"), ("automated_run_stopping_point", "code_changes"),
    ("automationHandoff", {"handoffPoint": "root_cause", "target": "claude_code_agent", "integrationId": 7}),
    ("scannerAutomation", True),
])
def test_preferences_refuse_automation_without_mutating_repositories(field, value):
    response = Client().post(PREFERENCES, {"repositories": [{"repositoryId": 9}], field: value}, content_type="application/json")
    assert response.status_code == 400
    assert not host.calls


@pytest.mark.parametrize("field,value", [
    ("scannerAutomation", True), ("scanner_automation", "true"), ("prIteration", True),
    ("autoCreatePr", True), ("automationTuning", "always"), ("stoppingPoint", "root_cause"),
    ("agent", "claude_code_agent"), ("unknownCapability", True),
])
@pytest.mark.parametrize("route", [PROJECT, BULK])
def test_native_project_and_bulk_settings_cannot_enable_unsupported_workers(route, field, value):
    body = {field: value}
    if field == "agent":
        body["integrationId"] = 7
    response = Client().put(route, body, content_type="application/json")
    assert response.status_code == 400
    assert not host.calls


@pytest.mark.parametrize("route", [PROJECT, BULK])
def test_native_disabling_updates_reuse_native_writes(route):
    response = Client().put(route, {"scannerAutomation": False, "prIteration": False,
        "autoCreatePr": False, "automationTuning": "off", "agent": "seer"}, content_type="application/json")
    assert response.status_code in (200, 204)
    assert len(host.calls) == 1


def test_native_read_responses_keep_repository_data_and_declare_actual_capabilities():
    preference = Client().get(PREFERENCES).json()["preference"]
    assert preference["repositories"][0]["instructions"] == "Use the existing tests"
    assert preference["automation_handoff"] is None and preference["automated_run_stopping_point"] is None
    for route in (PROJECT, BULK):
        response = Client().get(route)
        row = response.json()[0] if route == BULK else response.json()
        assert row["projectId"] == "4" and row["reposCount"] == 1
        assert not row["scannerAutomation"] and not row["prIteration"]
        assert row["stoppingPoint"] == "off"
        assert row["stoopwatch"]["manualInvestigations"]
        assert response["Cache-Control"] == "private, no-store"


def test_native_settings_authorization_csrf_and_case_collisions():
    assert Client(enforce_csrf_checks=True).put(PROJECT, {"scannerAutomation": False}, content_type="application/json").status_code == 403
    assert Client().get(PREFERENCES, HTTP_X_ANONYMOUS="1").status_code == 403
    assert Client().get(PREFERENCES.replace("/4/", "/99/")).status_code == 404
    assert Client().put(PROJECT, {"scannerAutomation": False, "scanner_automation": True}, content_type="application/json").status_code == 400
    host.project_write = False
    assert Client().post(PREFERENCES, {"repositories": []}, content_type="application/json").status_code == 403
    host.ai = False
    assert Client().get(PREFERENCES).status_code == 403
    assert not host.calls

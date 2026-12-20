"""Exercise production policy code with explicit native identity/model boundaries."""

import sys
from types import ModuleType, SimpleNamespace

import pytest
import test_shim  # noqa: F401 -- initialize the shared Django/DRF test boundary
from django.test import override_settings
from rest_framework.exceptions import NotFound, PermissionDenied
from stoopwatch_sentry.host import SentryHost


def module(monkeypatch, name, **attributes):
    value = ModuleType(name)
    value.__dict__.update(attributes)
    monkeypatch.setitem(sys.modules, name, value)


@pytest.fixture
def policy(monkeypatch):
    state = SimpleNamespace(actor_id=7, opted_out=False, coding=True, scope=True, org_write=True)
    context = SimpleNamespace(actor=SimpleNamespace(type="user", user_id=7), organization_id=11, project_id=4)
    module(monkeypatch, "sentry.auth.principal", acting_user_id=lambda user: state.actor_id)
    module(monkeypatch, "sentry.viewer_context", ActorType=SimpleNamespace(SERVICE_ACCOUNT="service_account"),
           viewer_context_from_header=lambda header: context if header == "valid" else None,
           get_acting_user_id=lambda value: getattr(value.actor, "user_id", None) if value else None)
    organization = SimpleNamespace(id=11, get_option=lambda key, default=None: {
        "sentry:hide_ai_features": state.opted_out, "sentry:enable_seer_coding": state.coding,
    }.get(key, default))
    group = SimpleNamespace(project=SimpleNamespace(id=4, organization_id=11, organization=organization),
                            project_id=4, organization=organization)
    request = SimpleNamespace(user=object(), headers={"X-Viewer-Context": "valid"},
                              access=SimpleNamespace(has_any_project_scope=lambda project, scopes: state.scope,
                                                     has_scope=lambda scope: scope == "org:read" or state.org_write))
    return SentryHost.__new__(SentryHost), state, context, request, group


def test_current_policy_denies_disabled_opted_out_or_missing_actor(policy):
    host, state, _, request, group = policy
    with override_settings(STOOPWATCH_ENABLED=True):
        host.authorize(request, group)
        state.opted_out = True
        with pytest.raises(PermissionDenied):
            host.authorize(request, group)
        state.opted_out = False
        state.actor_id = None
        with pytest.raises(PermissionDenied):
            host.authorize(request, group)
    with override_settings(STOOPWATCH_ENABLED=False), pytest.raises(NotFound):
        host.authorize(request, group)


@pytest.mark.parametrize("field,value", [("organization_id", 99), ("project_id", 99), ("actor", SimpleNamespace(type="service_account"))])
def test_viewer_cannot_cross_project_or_replace_human_with_service_account(policy, field, value):
    host, _, context, request, group = policy
    setattr(context, field, value)
    with override_settings(STOOPWATCH_ENABLED=True), pytest.raises(PermissionDenied):
        host.authorize(request, group)


def test_hunch_uses_current_event_read_access_without_coding_opt_in(policy):
    host, state, _, request, group = policy
    scopes_seen = []
    request.access.has_any_project_scope = lambda project, scopes: scopes_seen.append(scopes) or state.scope
    with override_settings(STOOPWATCH_ENABLED=True):
        state.coding = False
        host.authorize(request, group)
        assert scopes_seen[-1] == ["event:read", "event:write", "event:admin"]
        state.scope = False
        with pytest.raises(PermissionDenied, match="read scope"):
            host.authorize(request, group)


def test_settlement_can_bypass_ai_optout_but_never_current_access(policy):
    host, state, context, request, group = policy
    with override_settings(STOOPWATCH_ENABLED=True):
        state.opted_out = True
        host.authorize(request, group, require_ai=False)
        with pytest.raises(PermissionDenied):
            host.authorize(request, group)
        state.scope = False
        with pytest.raises(PermissionDenied):
            host.authorize(request, group, require_ai=False)
        state.scope = True
        context.organization_id = 99
        with pytest.raises(PermissionDenied):
            host.authorize(request, group, require_ai=False)


def test_settings_use_distinct_native_write_scopes_and_bound_actor(policy):
    host, state, context, request, group = policy
    seen = []
    request.access.has_any_project_scope = lambda project, scopes: seen.append(scopes) or state.scope
    with override_settings(STOOPWATCH_ENABLED=True):
        host.authorize_project_settings(request, group.project, write=True)
        assert seen[-1] == ["project:write", "project:admin"]
        host.authorize_organization_settings(request, group.organization, write=True)
        state.org_write = False
        host.authorize_project_settings(request, group.project, write=True)
        host.authorize_organization_settings(request, group.organization, write=False)
        with pytest.raises(PermissionDenied, match="organization settings scope"):
            host.authorize_organization_settings(request, group.organization, write=True)
        context.actor.user_id = 99
        with pytest.raises(PermissionDenied, match="actor does not match"):
            host.authorize_project_settings(request, group.project)
        with pytest.raises(PermissionDenied, match="actor does not match"):
            host.authorize_organization_settings(request, group.organization)


@pytest.mark.parametrize("target", ["organization", "project"])
def test_settings_recheck_organization_binding_optout_and_feature_enabled(policy, target):
    host, state, context, request, group = policy
    def check():
        if target == "organization":
            host.authorize_organization_settings(request, group.organization)
        else:
            host.authorize_project_settings(request, group.project)
    with override_settings(STOOPWATCH_ENABLED=True):
        check()
        context.organization_id = 99
        with pytest.raises(PermissionDenied, match="organization does not match"):
            check()
        context.organization_id = 11
        state.opted_out = True
        with pytest.raises(PermissionDenied, match="AI features are disabled"):
            check()
    with override_settings(STOOPWATCH_ENABLED=False), pytest.raises(NotFound):
        check()


def test_issue_bridge_converts_native_pydantic_response_before_json_render(monkeypatch):
    module(monkeypatch, "sentry.api.serializers", EventSerializer=object, serialize=lambda *args, **kwargs: None)
    module(monkeypatch, "sentry.seer.agent.tools", get_issue_details=lambda **kwargs: SimpleNamespace(
        dict=lambda: {"issue": {"id": "12"}, "issue_url": "https://untrusted.test/", "organization_slug": "wrong"}))
    module(monkeypatch, "sentry.seer.autofix.utils", read_preference_from_sentry_db=lambda project: None)
    group = SimpleNamespace(id=12, project_id=4, project=SimpleNamespace(organization_id=11, slug="actual-project"),
                            organization=SimpleNamespace(slug="actual-org"),
                            get_absolute_url=lambda: "https://actual-org.sentry.test/prefix/issues/12/")
    assert SentryHost.__new__(SentryHost).evidence(group, "issue") == {
        "issue": {"id": "12"}, "issue_url": "https://actual-org.sentry.test/prefix/issues/12/",
        "organization_slug": "actual-org", "project_id": 4, "project_slug": "actual-project", "details_available": True}


def test_issue_permalink_survives_missing_native_details(monkeypatch):
    module(monkeypatch, "sentry.api.serializers", EventSerializer=object, serialize=lambda *args, **kwargs: None)
    module(monkeypatch, "sentry.seer.agent.tools", get_issue_details=lambda **kwargs: None)
    module(monkeypatch, "sentry.seer.autofix.utils", read_preference_from_sentry_db=lambda project: None)
    group = SimpleNamespace(id=12, project_id=4, project=SimpleNamespace(organization_id=11, slug="actual-project"),
                            organization=SimpleNamespace(slug="actual-org"),
                            get_absolute_url=lambda: "https://sentry.test/organizations/actual-org/issues/12/")
    assert SentryHost.__new__(SentryHost).evidence(group, "issue") == {
        "issue_url": "https://sentry.test/organizations/actual-org/issues/12/",
        "organization_slug": "actual-org", "project_id": 4, "project_slug": "actual-project", "details_available": False}


def test_probe_proxy_uses_explicit_budget_while_regular_requests_keep_deployment_timeout(monkeypatch):
    calls = []
    module(monkeypatch, "sentry.net.http", connection_from_url=lambda url: object())
    def signed_request(connection, path, **kwargs):
        calls.append((path, kwargs))
        return SimpleNamespace(status=200, json=lambda: {"status": "passed"})
    module(monkeypatch, "sentry.seer.signed_seer_api", make_signed_seer_api_request=signed_request)
    host = SentryHost.__new__(SentryHost)
    with override_settings(STOOPWATCH_URL="http://backend:8090", STOOPWATCH_TIMEOUT=30):
        host.proxy_settings("profile_test", {"name": "team"}, timeout=100)
        host.proxy_settings("profiles_read", {"organization_id": 11})
    assert calls[0][0] == "/api/settings/profile_test"
    assert calls[0][1]["timeout"] == 100
    assert calls[1][1]["timeout"] == 30
    assert calls[0][1]["retries"] == 0


@pytest.mark.parametrize("failed,state_id", [(False, None), (True, None), (True, 19)])
def test_native_read_reports_unacknowledged_mirror_instead_of_losing_run(monkeypatch, failed, state_id):
    from unittest.mock import Mock
    from uuid import uuid4

    from stoopwatch_sentry.native_dispatch import read

    run = SimpleNamespace(uuid=uuid4(), seer_run_state_id=state_id, mirror_status="failed" if failed else "pending", user_id=7)
    query = Mock()
    query.filter.return_value = query.select_related.return_value = query.order_by.return_value = query
    query.first.return_value = SimpleNamespace(run=run)
    fetch = Mock(side_effect=AssertionError("Pending native mirrors have no backend state ID"))
    module(monkeypatch, "sentry.auth.principal", acting_user_id=lambda _: 7)
    module(monkeypatch, "sentry.seer.agent.client_utils", fetch_run_status=fetch)
    module(monkeypatch, "sentry.seer.models.run", SeerAgentRun=SimpleNamespace(objects=query),
           SeerRunMirrorStatus=SimpleNamespace(FAILED="failed"))
    result = read(SimpleNamespace(user=object(), GET={}), SimpleNamespace(id=12, project_id=4, organization=SimpleNamespace(id=11)))
    if failed:
        # Stock Sentry renders its new-analysis action only when no usable run
        # is returned. The owned client preserves the exact failure identity.
        assert result["autofix"] is None
        assert result["stoopwatch"]["sentry_run_id"] == str(run.uuid)
        assert result["stoopwatch"]["mirror_failed"] is True
        assert "revision" not in result["stoopwatch"]
    else:
        assert result["autofix"]["sentry_run_id"] == str(run.uuid)
        assert result["autofix"]["run_id"] == state_id
        assert result["autofix"]["status"] == "processing"
        assert result["autofix"]["stoopwatch"]["mirror_pending"] is True
    assert "run__seer_run_state_id__isnull" not in query.filter.call_args.kwargs
    fetch.assert_not_called()


def test_native_read_includes_native_callers_without_a_service_discriminator(monkeypatch):
    from unittest.mock import Mock

    from stoopwatch_sentry.native_dispatch import read

    run = SimpleNamespace(referrer="api.web", seer_run_state_id=None, uuid="fixture", mirror_status="pending", user_id=7)
    query = Mock()
    query.filter.return_value = query.select_related.return_value = query.order_by.return_value = query
    query.first.return_value = SimpleNamespace(run=run)
    fetch = Mock(side_effect=AssertionError("Pending native outbox has no state to fetch"))
    module(monkeypatch, "sentry.auth.principal", acting_user_id=lambda _: 7)
    module(monkeypatch, "sentry.seer.agent.client_utils", fetch_run_status=fetch)
    module(monkeypatch, "sentry.seer.models.run", SeerAgentRun=SimpleNamespace(objects=query),
           SeerRunMirrorStatus=SimpleNamespace(FAILED="failed"))
    result = read(SimpleNamespace(user=object(), GET={}), SimpleNamespace(id=12, project_id=4, organization=SimpleNamespace(id=11)))
    assert result["autofix"]["stoopwatch"]["mirror_pending"]
    assert query.filter.call_args.kwargs == {"run__organization_id": 11, "source": "autofix", "group_id": 12, "project_id": 4}
    fetch.assert_not_called()


def test_run_export_and_cancel_use_authorized_mirror_uuid_without_reading_saved_evidence(monkeypatch):
    from unittest.mock import Mock
    from uuid import uuid4

    from rest_framework.exceptions import NotFound, PermissionDenied

    permission_error = type("SeerPermissionError", (Exception,), {})
    native_uuid = uuid4()
    require = Mock(return_value=SimpleNamespace(run=SimpleNamespace(uuid=native_uuid)))
    module(monkeypatch, "sentry.seer.models", SeerPermissionError=permission_error)
    module(monkeypatch, "sentry.seer.autofix.feature.dispatch", require_autofix_run_for_group=require)
    host = SentryHost.__new__(SentryHost)
    host.can_write_issue = Mock(return_value=True)
    request, group = SimpleNamespace(), SimpleNamespace()
    assert host.authorize_native_run(request, group, 19) == str(native_uuid)
    assert host.authorize_native_run(request, group, 19, write=True) == str(native_uuid)
    require.assert_called_with(group, 19, sources=("autofix",))
    host.can_write_issue.return_value = False
    with pytest.raises(PermissionDenied):
        host.authorize_native_run(request, group, 19, write=True)
    require.side_effect = permission_error()
    with pytest.raises(NotFound):
        host.authorize_native_run(request, group, 19)

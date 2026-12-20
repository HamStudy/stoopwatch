"""Distinguish the genuine native outbox race from permanently missing mirrors."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from rest_framework.exceptions import NotFound
from stoopwatch_sentry.host import NativeMirrorConflict, SentryHost


@pytest.mark.parametrize("state_id,mirror_status,expected", [
    (None, "pending", False), (23, "synced", True),
    (None, "failed", NativeMirrorConflict), (24, "synced", NativeMirrorConflict),
    (None, "missing", NotFound),
])
def test_native_mirror_errors_are_permanent_but_pending_id_remains_retryable(monkeypatch, state_id, mirror_status, expected):
    mirror = None if mirror_status == "missing" else SimpleNamespace(
        run=SimpleNamespace(seer_run_state_id=state_id, mirror_status=mirror_status))
    manager = Mock()
    manager.filter.return_value.select_related.return_value.first.return_value = mirror
    module = ModuleType("sentry.seer.models.run")
    module.SeerAgentRun = SimpleNamespace(objects=manager)
    module.SeerRunMirrorStatus = SimpleNamespace(FAILED="failed")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    host = SentryHost.__new__(SentryHost)
    group = SimpleNamespace(id=71, project_id=59, project=SimpleNamespace(organization_id=41))
    if isinstance(expected, type):
        with pytest.raises(expected) as failure:
            host.native_mirror_ready(group, 23, "mirror-uuid")
        assert failure.value.status_code in {404, 409}
    else:
        assert host.native_mirror_ready(group, 23, "mirror-uuid") is expected
    manager.filter.assert_called_once_with(run__organization_id=41, run__uuid="mirror-uuid", group_id=71, project_id=59)


@pytest.mark.parametrize("details", [None, {}, {"project_id": 999, "project_slug": "wrong-project"}])
def test_issue_metadata_always_uses_authorized_native_project(monkeypatch, details):
    result = None if details is None else SimpleNamespace(dict=lambda: details)
    for name, values in {
        "sentry.api.serializers": {"EventSerializer": object, "serialize": Mock()},
        "sentry.seer.agent.tools": {"get_issue_details": Mock(return_value=result)},
        "sentry.seer.autofix.utils": {"read_preference_from_sentry_db": Mock()},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    group = SimpleNamespace(id=71, project_id=59, project=SimpleNamespace(organization_id=41, slug="authorized-project"),
        organization=SimpleNamespace(slug="authorized-org"), get_absolute_url=lambda: "https://fixture.invalid/issues/71/")
    evidence = SentryHost.__new__(SentryHost).evidence(group, "issue")
    assert evidence["project_id"] == 59 and evidence["project_slug"] == "authorized-project"
    assert evidence["organization_slug"] == "authorized-org" and evidence["issue_url"].endswith("/71/")
    assert evidence["details_available"] == (details is not None)

"""Deployment checks detect drift without mutating Sentry or touching its DB."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import DatabaseError
from django.test import override_settings
from stoopwatch_sentry import checks


def contracts(monkeypatch, *, changed=None):
    modules = {}
    for module, name, _, _ in checks.CALLS:
        modules.setdefault(module, {})[name] = lambda *args, **kwargs: None
    for module, name, fields in checks.MODEL_FIELDS:
        modules.setdefault(module, {})[name] = SimpleNamespace(model_fields=dict.fromkeys(fields))
    if changed == "required_argument":
        modules["sentry.seer.agent.client_utils"]["fetch_run_status"] = lambda run, org, new_required, *, viewer_context: None
    elif changed == "missing_field":
        del modules["sentry.seer.agent.client_models"]["SeerRunState"].model_fields["blocks"]
    monkeypatch.setattr(checks, "import_module", lambda name: SimpleNamespace(**modules[name]))
    monkeypatch.setattr(checks, "version", lambda _: checks.TESTED_SENTRY_VERSION)


CONFIG = {"STOOPWATCH_ENABLED": True, "ROOT_URLCONF": "stoopwatch_sentry.urls",
          "TEMPLATES": [{"BACKEND": checks.TEMPLATE_BACKEND}],
          "INJECTED_SCRIPT_ASSETS": ["/stoopwatch/assets/launcher.js?v=test"]}


def test_expected_contracts_and_disabled_install(monkeypatch):
    contracts(monkeypatch)
    with override_settings(**CONFIG):
        assert checks.integration_checks() == []
    with override_settings(STOOPWATCH_ENABLED=False):
        monkeypatch.setattr(checks, "import_module", lambda _: (_ for _ in ()).throw(AssertionError("No imports")))
        assert checks.integration_checks() == []


def test_added_required_argument_detected(monkeypatch):
    contracts(monkeypatch, changed="required_argument")
    with override_settings(**CONFIG):
        result = checks.integration_checks()
    assert len(result) == 1 and result[0].id == "stoopwatch.E010"
    assert "fetch_run_status" in result[0].msg


def test_missing_response_field_detected(monkeypatch):
    contracts(monkeypatch, changed="missing_field")
    with override_settings(**CONFIG):
        result = checks.integration_checks()
    assert len(result) == 1 and result[0].id == "stoopwatch.E011"


def test_unknown_version_warns_without_arbitrary_rejection(monkeypatch):
    contracts(monkeypatch)
    monkeypatch.setattr(checks, "version", lambda _: "27.1.0")
    with override_settings(**CONFIG):
        result = checks.integration_checks()
    assert len(result) == 1 and result[0].id == "stoopwatch.W001"
    assert not result[0].is_serious()


def test_scheduled_execution_cannot_be_enabled_alongside_manual_hunch(monkeypatch):
    contracts(monkeypatch)
    with override_settings(**CONFIG, SENTRY_FEATURES={"organizations:seer-scheduled-automations": True}):
        result = checks.integration_checks()
    assert [message.id for message in result] == ["stoopwatch.E004"]


@pytest.mark.parametrize("databases", [None, []])
def test_workflow_check_never_imports_models_or_queries_without_explicit_database(monkeypatch, databases):
    load = Mock(side_effect=AssertionError("No model access without an explicit database"))
    monkeypatch.setattr(checks, "import_module", load)
    with override_settings(STOOPWATCH_ENABLED=True):
        result = checks.workflow_checks(databases=databases)
    assert [message.id for message in result] == ["stoopwatch.W002"]
    assert "--database default" in result[0].hint
    load.assert_not_called()
    with override_settings(STOOPWATCH_ENABLED=False):
        assert checks.workflow_checks(databases=["default"]) == []
    load.assert_not_called()


@pytest.mark.parametrize("count,expected", [(0, []), (2, ["stoopwatch.E014"])])
def test_workflow_check_reads_only_enabled_native_configs_from_selected_database(monkeypatch, count, expected):
    manager = Mock()
    manager.using.return_value.filter.return_value.count.return_value = count
    monkeypatch.setattr(checks, "import_module", lambda _: SimpleNamespace(SeerWorkflowConfig=SimpleNamespace(objects=manager)))
    with override_settings(STOOPWATCH_ENABLED=True):
        result = checks.workflow_checks(databases=["cell", "cell"])
    assert [message.id for message in result] == expected
    manager.using.assert_called_once_with("cell")
    manager.using.return_value.filter.assert_called_once_with(enabled=True)
    manager.using.return_value.filter.return_value.count.assert_called_once_with()
    assert [call[0] for call in manager.mock_calls] == ["using", "using().filter", "using().filter().count"]


def test_workflow_database_failure_is_actionable_and_does_not_expose_driver_details(monkeypatch):
    manager = Mock()
    manager.using.return_value.filter.return_value.count.side_effect = DatabaseError("private connection details")
    monkeypatch.setattr(checks, "import_module", lambda _: SimpleNamespace(SeerWorkflowConfig=SimpleNamespace(objects=manager)))
    with override_settings(STOOPWATCH_ENABLED=True):
        result = checks.workflow_checks(databases=["default"])
    assert [message.id for message in result] == ["stoopwatch.E013"]
    assert "private connection" not in str(result)

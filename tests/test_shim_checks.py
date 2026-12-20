"""Deployment checks detect drift without mutating Sentry or touching its DB."""

import ast
import importlib.metadata
import os
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import DatabaseError
from django.test import override_settings
from stoopwatch_sentry import checks


def contracts(monkeypatch, *, changed=None):
    modules = {"sentry": {"__version__": checks.TESTED_SENTRY_VERSION}}
    for module, name, _, _ in checks.CALLS:
        modules.setdefault(module, {})[name] = lambda *args, **kwargs: None
    for module, name, fields in checks.MODEL_FIELDS:
        modules.setdefault(module, {})[name] = SimpleNamespace(model_fields=dict.fromkeys(fields))
    if changed == "required_argument":
        modules["sentry.seer.agent.client_utils"]["fetch_run_status"] = lambda run, org, new_required, *, viewer_context: None
    elif changed == "missing_field":
        del modules["sentry.seer.agent.client_models"]["SeerRunState"].model_fields["blocks"]
    monkeypatch.setattr(checks, "import_module", lambda name: SimpleNamespace(**modules[name]))
    return modules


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
    modules = contracts(monkeypatch)
    modules["sentry"]["__version__"] = "27.1.0"
    with override_settings(**CONFIG):
        result = checks.integration_checks()
    assert len(result) == 1 and result[0].id == "stoopwatch.W001"
    assert "installed: 27.1.0" in result[0].hint
    assert not result[0].is_serious()


@pytest.mark.parametrize("runtime", [{}, {"__version__": None}, {"__version__": ""},
                                     {"__version__": "  "}, {"__version__": 26}])
def test_unavailable_runtime_version_warns_as_unknown(monkeypatch, runtime):
    modules = contracts(monkeypatch)
    modules["sentry"] = runtime
    with override_settings(**CONFIG):
        result = checks.integration_checks()
    assert [message.id for message in result] == ["stoopwatch.W001"]
    assert "installed: unknown" in result[0].hint


def test_runtime_version_wins_over_placeholder_package_metadata(monkeypatch):
    contracts(monkeypatch)
    metadata_version = Mock(return_value="0.0.0")
    monkeypatch.setattr(importlib.metadata, "version", metadata_version)
    with override_settings(**CONFIG):
        assert checks.integration_checks() == []
    metadata_version.assert_not_called()


@pytest.mark.skipif(not os.getenv("STOOPWATCH_SENTRY_SOURCE"), reason="Set STOOPWATCH_SENTRY_SOURCE to pinned Sentry")
def test_pinned_sentry_declares_runtime_version_separately_from_package_metadata(monkeypatch):
    root = Path(os.environ["STOOPWATCH_SENTRY_SOURCE"])
    assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == "0.0.0"
    path = root / "src/sentry/__init__.py"
    tree = ast.parse(path.read_text(), filename=str(path))
    # Evaluate only the actual upstream version declarations, without starting
    # Sentry or running its initialization hooks.
    declarations = [node for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id in {"VERSION", "__version__"}
                            for target in node.targets)]
    namespace = {}
    exec(compile(ast.Module(body=declarations, type_ignores=[]), str(path), "exec"), namespace)
    assert namespace["__version__"] == checks.TESTED_SENTRY_VERSION
    modules = contracts(monkeypatch)
    modules["sentry"] = {"__version__": namespace["__version__"]}
    with override_settings(**CONFIG):
        assert checks.integration_checks() == []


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

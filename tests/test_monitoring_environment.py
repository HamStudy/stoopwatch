"""Direct pod environment configuration reaches the existing sanitized reporter."""

import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from test_contracts import configuration

from stoopwatch.capabilities.hunch.agent import _environment
from stoopwatch.config import EnvironmentSecret, load_settings, resolve_secret
from stoopwatch.server import Services

ENVIRONMENT_NAMES = (
    "STOOPWATCH_ERROR_DSN", "STOOPWATCH_ENVIRONMENT", "STOOPWATCH_RELEASE",
    "SENTRY_DSN", "SENTRY_ENVIRONMENT", "SENTRY_RELEASE",
)
LIFECYCLE_ENVIRONMENT_NAMES = ("STOOPWATCH_HISTORY_RETENTION_DAYS", "STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS", "STOOPWATCH_WORK_ROOT")
DSN = "https://fixture-public-key@sentry.example.invalid/123"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (*ENVIRONMENT_NAMES, *LIFECYCLE_ENVIRONMENT_NAMES, "STOOPWATCH_CONFIG", "STOOPWATCH_CONFIG_JSON",
                 "STOOPWATCH_SETTINGS_ENCRYPTION_KEY"):
        monkeypatch.delenv(name, raising=False)


def configured_source(monkeypatch, tmp_path, source="inline", **overrides):
    value = {**configuration().model_dump(mode="json"), **overrides}
    if source == "inline":
        monkeypatch.setenv("STOOPWATCH_CONFIG_JSON", json.dumps(value))
    else:
        path = tmp_path / "config.json"
        path.write_text(json.dumps(value))
        monkeypatch.setenv("STOOPWATCH_CONFIG", str(path))


@pytest.mark.parametrize("source", ["inline", "file"])
@pytest.mark.parametrize("names", [ENVIRONMENT_NAMES[:3], ENVIRONMENT_NAMES[3:]])
def test_environment_enables_reporting_without_json_references(monkeypatch, tmp_path, source, names):
    configured_source(monkeypatch, tmp_path, source)
    for name, value in zip(names, (DSN, "staging", "stoopwatch@test"), strict=True):
        monkeypatch.setenv(name, value)
    settings, base = load_settings()
    assert settings.error_dsn == EnvironmentSecret(kind="env", name=names[0])
    assert resolve_secret(settings.error_dsn, base).get_secret_value() == DSN
    assert settings.environment == "staging" and settings.release == "stoopwatch@test"
    assert DSN not in settings.model_dump_json() and DSN not in repr(settings)
    assert base == (tmp_path if source == "file" else None)


def test_namespaced_environment_overrides_standard_environment_and_json(monkeypatch, tmp_path):
    configured_source(monkeypatch, tmp_path, error_dsn={"kind": "file", "path": "unused-dsn"},
                      environment="json-environment", release="json-release")
    for name, value in zip(ENVIRONMENT_NAMES[3:], ("https://other@example.invalid/1", "standard", "standard"), strict=True):
        monkeypatch.setenv(name, value)
    for name, value in zip(ENVIRONMENT_NAMES[:3], (DSN, "namespaced", "namespaced"), strict=True):
        monkeypatch.setenv(name, value)
    settings, _ = load_settings()
    assert settings.error_dsn.name == "STOOPWATCH_ERROR_DSN"
    assert settings.environment == settings.release == "namespaced"


def test_existing_file_credentials_and_json_values_still_work(monkeypatch, tmp_path):
    (tmp_path / "dsn").write_text(DSN)
    configured_source(monkeypatch, tmp_path, "file", error_dsn={"kind": "file", "path": "dsn"},
                      environment="json-environment", release="json-release")
    settings, base = load_settings()
    assert resolve_secret(settings.error_dsn, base).get_secret_value() == DSN
    assert settings.environment == "json-environment" and settings.release == "json-release"


@pytest.mark.parametrize("name", ["STOOPWATCH_ERROR_DSN", "SENTRY_DSN"])
def test_empty_dsn_disables_reporting_even_with_lower_priority_values(monkeypatch, tmp_path, name):
    configured_source(monkeypatch, tmp_path, error_dsn={"kind": "file", "path": "unused-dsn"})
    monkeypatch.setenv("SENTRY_DSN", DSN)
    monkeypatch.setenv(name, "")
    settings, _ = load_settings()
    assert settings.error_dsn is None


def test_empty_metadata_does_not_reenable_sdk_environment_fallback(monkeypatch, tmp_path):
    configured_source(monkeypatch, tmp_path)
    monkeypatch.setenv("SENTRY_RELEASE", "lower-priority-release")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "lower-priority-environment")
    monkeypatch.setenv("STOOPWATCH_RELEASE", "")
    monkeypatch.setenv("STOOPWATCH_ENVIRONMENT", "")
    settings, _ = load_settings()
    assert settings.release == settings.environment == ""


@pytest.mark.parametrize("invalid", ["invalid-json", "[]", "null"])
def test_environment_does_not_bypass_configuration_validation(monkeypatch, invalid):
    monkeypatch.setenv("STOOPWATCH_CONFIG_JSON", invalid)
    monkeypatch.setenv("STOOPWATCH_ERROR_DSN", DSN)
    with pytest.raises(ValidationError):
        load_settings()


def test_monitoring_environment_stays_out_of_agent_and_mcp_processes(monkeypatch):
    for name in ENVIRONMENT_NAMES:
        monkeypatch.setenv(name, "private-monitoring-value")
    inherited = _environment()
    assert not set(ENVIRONMENT_NAMES) & inherited.keys()
    assert "private-monitoring-value" not in inherited.values()


def test_retention_is_disabled_until_configured_and_pod_environment_is_validated(monkeypatch, tmp_path):
    configured_source(monkeypatch, tmp_path)
    assert load_settings()[0].history_retention_days is None
    monkeypatch.setenv("STOOPWATCH_HISTORY_RETENTION_DAYS", "12.5")
    monkeypatch.setenv("STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("STOOPWATCH_WORK_ROOT", str(tmp_path))
    settings, _ = load_settings()
    assert settings.history_retention_days == 12.5 and settings.maintenance_interval_seconds == 60
    assert settings.work_root == tmp_path
    monkeypatch.setenv("STOOPWATCH_HISTORY_RETENTION_DAYS", "")
    assert load_settings()[0].history_retention_days is None


@pytest.mark.parametrize("value", [True, False])
def test_boolean_cannot_accidentally_enable_one_day_retention(monkeypatch, tmp_path, value):
    configured_source(monkeypatch, tmp_path, history_retention_days=value)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.parametrize("name,value", [("STOOPWATCH_HISTORY_RETENTION_DAYS", "nan"),
    ("STOOPWATCH_HISTORY_RETENTION_DAYS", "-1"), ("STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS", "inf"),
    ("STOOPWATCH_WORK_ROOT", "relative/path")])
def test_invalid_lifecycle_environment_does_not_bypass_validation(monkeypatch, tmp_path, name, value):
    configured_source(monkeypatch, tmp_path)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.parametrize("unexpected", [True, False])
def test_operator_failures_use_configured_sentry_and_flush_without_reporting_usage_errors(monkeypatch, tmp_path, capsys, unexpected):
    from stoopwatch import cli
    from stoopwatch.domain import StoopwatchError

    configured_source(monkeypatch, tmp_path)
    monkeypatch.setenv("STOOPWATCH_ERROR_DSN", DSN)
    reporter = SimpleNamespace(init=Mock(), capture_event=Mock(), flush=Mock())
    monkeypatch.setitem(sys.modules, "sentry_sdk", reporter)
    error = RuntimeError("private database detail") if unexpected else StoopwatchError("conflict", "The callback is active")
    monkeypatch.setattr(cli, "operator", AsyncMock(side_effect=error))
    assert cli.main(["deliveries"]) == 1
    assert reporter.init.call_args.kwargs["dsn"] == DSN
    if unexpected:
        reporter.capture_event.assert_called_once()
        assert "private database detail" not in json.dumps(reporter.capture_event.call_args.args)
    else:
        reporter.capture_event.assert_not_called()
    reporter.flush.assert_called_once()
    assert DSN not in capsys.readouterr().out


@pytest.mark.parametrize("disabled", [False, True])
async def test_service_uses_environment_settings_with_existing_safe_reporting(monkeypatch, tmp_path, disabled):
    configured_source(monkeypatch, tmp_path)
    monkeypatch.setenv("STOOPWATCH_ERROR_DSN", "" if disabled else DSN)
    monkeypatch.setenv("STOOPWATCH_ENVIRONMENT", "test")
    monkeypatch.setenv("STOOPWATCH_RELEASE", "stoopwatch@test")
    monkeypatch.setenv("SENTRY_DSN", "https://unused@example.invalid/1")
    monkeypatch.setenv("STOOPWATCH_DATABASE_URL", "postgresql://unused@127.0.0.1/unused")
    for name in ("SEER_API_SHARED_SECRET", "SEER_RPC_SHARED_SECRET", "SCM_RPC_SHARED_SECRET", "STOOPWATCH_GIT_PRIVATE_KEY"):
        monkeypatch.setenv(name, "fixture-infrastructure-secret")
    monkeypatch.setattr("stoopwatch.server.GitSigner", lambda _: object())
    reporter = SimpleNamespace(init=Mock(), capture_event=Mock(), flush=Mock())
    monkeypatch.setitem(sys.modules, "sentry_sdk", reporter)
    settings, base = load_settings()
    service = Services(settings, base)
    service.activity.stream = io.StringIO()
    try:
        service.activity.failure("command_failed", RuntimeError("private exception text"), run_id=17)
        if disabled:
            reporter.init.assert_not_called()
            reporter.capture_event.assert_not_called()
        else:
            assert reporter.init.call_args.kwargs.items() >= {
                "dsn": DSN, "environment": "test", "release": "stoopwatch@test",
                "send_default_pii": False, "include_local_variables": False,
            }.items()
            event = reporter.capture_event.call_args.args[0]
            assert event["tags"]["run_id"] == "17"
            assert "private exception text" not in json.dumps(event)
        assert DSN not in service.activity.stream.getvalue()
    finally:
        await service.close()

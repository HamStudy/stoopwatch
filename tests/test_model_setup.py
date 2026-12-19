"""Model setup uses live authorization, identity-bound secrets and production runtime."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.fernet import Fernet
from database_fixtures import database as database
from test_configuration import MODEL, create_profile, dispatch
from test_configuration import backend as backend
from test_contracts import PRINCIPAL, SCOPE, SECRET, configuration

from stoopwatch.auth import sign_headers
from stoopwatch.config import ModelOptions
from stoopwatch.configuration import Configuration, SettingsCipher
from stoopwatch.domain import StoopwatchError
from stoopwatch.models import ModelCatalog
from stoopwatch.server import create_app

USAGE = {"model_calls": 2, "tool_calls": 1, "input_tokens": 50, "output_tokens": 10}
AWS_MODEL = {"provider": "bedrock", "model": "fixture", "auth_mode": "aws_keys",
             "provider_options": {"region_name": "us-east-1"}, "context_window": 32000, "output_limit": 8000}


@asynccontextmanager
async def client_for(backend):
    app = create_app(backend.settings, services=backend)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        async def post(action, **values):
            body = json.dumps({"organization_id": SCOPE.organization_id, **values}).encode()
            return await client.post("/api/settings/" + action, content=body, headers=sign_headers(body, PRINCIPAL, SECRET))
        yield post


def test_legacy_encrypted_keys_remain_readable_and_new_envelopes_bind_identity(monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", key.decode())
    cipher = SettingsCipher(configuration())
    old = Fernet(key).encrypt(json.dumps({"organization_id": 41, "name": "old", "api_key": "legacy-secret"}).encode())
    assert cipher.decrypt(41, "old", old) == {"api_key": "legacy-secret"}
    credentials = {"aws_access_key_id": "access-secret", "aws_secret_access_key": "secret-key"}
    encrypted = cipher.encrypt(41, "new", credentials)
    assert cipher.decrypt(41, "new", encrypted) == credentials
    for org, name in ((42, "new"), (41, "old")):
        with pytest.raises(StoopwatchError, match="could not be decrypted"):
            cipher.decrypt(org, name, encrypted)
    assert "secret-key" not in encrypted


async def test_catalog_provider_defaults_search_tool_facts_and_unlimited_results(tmp_path):
    path = tmp_path / "catalog.json"
    models = {f"model-{i}": {"name": f"Fixture {i}", "tool_call": i != 1, "reasoning": True,
               "limit": {"context": 32000, "output": 8000}, "modalities": {"input": ["text"], "output": ["text"]},
               "cost": {"input": 1, "output": 2}} for i in range(1200)}
    path.write_text(json.dumps({"google": {"name": "Google", "models": models},
                                "anthropic": {"models": {"model-1": {"tool_call": True, "limit": {"context": 64000, "output": 16000}}}}}))
    catalog = ModelCatalog("unused", path)
    browse = await catalog.browse("google")
    assert browse["available"] and len(browse["models"]) == 1200
    row = (await catalog.browse("google", "Fixture 1199"))["models"][0]
    assert row["catalog_provider"] == "google" and row["context_window"] == 32000
    assert row["input_modalities"] == ["text"] and row["reasoning"] and row["cost"]["input"] == 1
    all_models = await catalog.browse("openai-compatible", "model-1")
    assert {model["catalog_provider"] for model in all_models["models"]} == {"google", "anthropic"}
    facts = await catalog.resolve(ModelOptions(provider="google", model="model-2"))
    assert facts["catalog_provider"] == "google" and facts["tool_call"] is True
    with pytest.raises(StoopwatchError, match="does not support tool"):
        await catalog.resolve(ModelOptions(provider="google", model="model-1", catalog_provider="google",
                                           context_window=32000, output_limit=8000))


async def test_catalog_unavailability_still_allows_custom_model_and_refresh(tmp_path):
    path = tmp_path / "absent.json"
    catalog = ModelCatalog("unused", path)
    unavailable = await catalog.browse("openai-compatible")
    assert not unavailable["available"] and unavailable["warning"] and unavailable["models"] == []
    custom = await catalog.resolve(ModelOptions(**MODEL))
    assert custom["source"] == "operator" and custom["tool_call"] is None
    path.write_text(json.dumps({"google": {"models": {"first": {}}}}))
    assert len((await catalog.browse("google"))["models"]) == 1
    path.write_text(json.dumps({"google": {"models": {"second": {}, "third": {}}}}))
    assert len((await catalog.browse("google", refresh=True))["models"]) == 2


async def test_model_admission_refreshes_metadata_across_existing_pods(tmp_path):
    path = tmp_path / "catalog.json"
    first = {"tool_call": True, "limit": {"context": 32000, "output": 8000}}
    path.write_text(json.dumps({"google": {"models": {"first": first}}}))
    ui, worker = ModelCatalog("unused", path), ModelCatalog("unused", path)
    await ui.browse("google")
    await worker.resolve(ModelOptions(provider="google", model="first"))
    updated = {"tool_call": True, "limit": {"context": 64000, "output": 16000}}
    path.write_text(json.dumps({"google": {"models": {"first": updated, "new-model": updated}}}))
    await ui.browse("google", refresh=True)
    new_profile = ModelOptions(provider="google", model="new-model", catalog_provider="google")
    assert (await ui.resolve(new_profile))["context_window"] == 64000
    assert (await worker.resolve(new_profile))["context_window"] == 64000
    # Existing IDs also refresh changed capacities, not just previously missing IDs.
    assert (await worker.resolve(ModelOptions(provider="google", model="first")))["output_limit"] == 16000


async def test_structured_credentials_retain_replace_clear_and_are_write_only(backend):
    initial = {"aws_access_key_id": "fixture-access", "aws_secret_access_key": "fixture-secret", "aws_session_token": "fixture-session"}
    saved = await dispatch(backend, "profile_save", name="aws", profile=AWS_MODEL, credentials=initial)
    assert saved["profile"]["credential_fields"] == sorted(initial)
    assert not saved["profile"]["api_key_configured"]
    assert all(value not in json.dumps(saved) for value in initial.values())
    changed = await dispatch(backend, "profile_save", name="aws", expected_revision=saved["profile"]["revision"],
        profile=AWS_MODEL, credentials={"aws_access_key_id": "replacement-access", "aws_secret_access_key": ""},
        clear_credentials=["aws_session_token"])
    _, credentials = await backend.configuration.model(41, "aws")
    assert credentials == {"aws_access_key_id": "replacement-access", "aws_secret_access_key": "fixture-secret"}
    assert changed["profile"]["credential_fields"] == sorted(credentials)
    with pytest.raises(StoopwatchError) as missing:
        await dispatch(backend, "profile_save", name="aws", expected_revision=changed["profile"]["revision"],
                       profile=AWS_MODEL, clear_credentials=["aws_secret_access_key"])
    assert "credentials.aws_secret_access_key" in missing.value.details["field_errors"]
    # A provider change never silently sends a prior provider's credentials.
    with pytest.raises(StoopwatchError):
        await dispatch(backend, "profile_validate", name="aws", expected_revision=changed["profile"]["revision"], profile=MODEL)


async def test_unauthenticated_profile_needs_no_encryption_or_environment_secret(backend, monkeypatch):
    monkeypatch.delenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY")
    backend.configuration = Configuration(backend.settings, backend.store)
    model = {**MODEL, "provider": "openai-compatible", "auth_mode": "none"}
    saved = await dispatch(backend, "profile_save", name="local", profile=model)
    assert saved["profile"]["credential_fields"] == []
    assert (await backend.configuration.model(41, "local"))[1] == {}
    with pytest.raises(StoopwatchError):
        await dispatch(backend, "profile_save", name="other", profile=model, credentials={"api_key": "not-for-none"})


async def test_nonbillable_validation_and_save_resolve_real_capacity_before_persistence(backend, tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"openai": {"models": {"fixture": {"tool_call": True,
        "limit": {"context": 12000, "output": 3000}}}}}))
    backend.configuration.catalog = ModelCatalog("unused", path)
    backend.configuration.probe = AsyncMock()
    model = {"provider": "openai", "model": "fixture", "catalog_provider": "openai"}
    checked = await dispatch(backend, "profile_validate", profile=model, credentials={"api_key": "fixture-key"})
    assert checked["capabilities"]["output_limit"] == 3000
    saved = await dispatch(backend, "profile_save", name="catalog", profile=model, credentials={"api_key": "fixture-key"})
    assert saved["capabilities"]["context_window"] == 12000
    with pytest.raises(StoopwatchError) as error:
        await dispatch(backend, "profile_save", name="bad", profile={**model, "max_output_tokens": 3001}, credentials={"api_key": "fixture-key"})
    assert "profile.max_output_tokens" in error.value.details["field_errors"]
    backend.configuration.probe.assert_not_awaited()
    async with backend.store.configuration.session(41) as session:
        assert await session.profile("bad") is None


async def test_probe_retains_only_matching_org_profile_revision_and_requires_admin(backend):
    saved = await create_profile(backend)
    backend.configuration.probe = AsyncMock(return_value={"usage": USAGE})
    result = await dispatch(backend, "profile_test", name="custom", expected_revision=saved["profile"]["revision"],
                            profile=MODEL, credentials={"api_key": ""}, confirm_billable=True, timeout_seconds=42, max_iterations=4)
    assert result["status"] == "passed" and result["usage"] == USAGE
    args = backend.configuration.probe.call_args
    assert args.args[1] == {"api_key": "private-test-model-key"}
    assert args.kwargs == {"timeout_seconds": 42, "max_iterations": 4}
    backend.bridge.authorize_settings.assert_awaited_with(PRINCIPAL, 41, project_id=None, write=True)
    backend.configuration.probe.reset_mock()
    with pytest.raises(StoopwatchError, match="reload"):
        await dispatch(backend, "profile_test", name="custom", expected_revision=0, profile=MODEL, confirm_billable=True)
    with pytest.raises(StoopwatchError):
        await dispatch(backend, "profile_test", name="different", profile=MODEL, confirm_billable=True)
    backend.bridge.authorize_settings.side_effect = StoopwatchError("forbidden", "Permission revoked")
    with pytest.raises(StoopwatchError, match="revoked"):
        await dispatch(backend, "profile_test", name="custom", expected_revision=1, confirm_billable=True)
    backend.configuration.probe.assert_not_awaited()


async def test_deployment_probe_allows_only_unchanged_profile(backend, monkeypatch):
    name = next(iter(backend.settings.profiles))
    deployment = backend.settings.profiles[name]
    monkeypatch.setenv(deployment.api_key.name, "deployment-secret")
    backend.configuration.catalog = SimpleNamespace(resolve=AsyncMock(return_value={"context_window": 32000, "output_limit": 8000}))
    backend.configuration.probe = AsyncMock(return_value={"usage": USAGE})
    result = await dispatch(backend, "profile_test", name=name, confirm_billable=True)
    assert result["status"] == "passed"
    assert backend.configuration.probe.call_args.args[1] == {"api_key": "deployment-secret"}
    backend.configuration.probe.reset_mock()
    for changes in ({"profile": MODEL}, {"credentials": {"api_key": "new-key"}}, {"clear_credentials": ["api_key"]},
                    {"api_key": "new-key"}, {"expected_revision": 1}):
        with pytest.raises(StoopwatchError, match="unchanged deployment"):
            await dispatch(backend, "profile_test", name=name, confirm_billable=True, **changes)
    backend.configuration.probe.assert_not_awaited()


async def test_setup_catalog_authorization_and_safe_field_errors(backend):
    backend.configuration.catalog = SimpleNamespace(browse=AsyncMock(return_value={"models": [], "available": True}))
    async with client_for(backend) as post:
        setup = await post("setup_read")
        assert setup.status_code == 200 and setup.json()["probe_defaults"] == {"timeout_seconds": 60, "max_iterations": 3}
        assert any(provider["id"] == "bedrock" for provider in setup.json()["providers"])
        backend.bridge.authorize_settings.assert_awaited_with(PRINCIPAL, 41, project_id=None, write=False)
        assert (await post("catalog_read", provider="google", query="gemini")).status_code == 200
        backend.configuration.catalog.browse.assert_awaited_once_with("google", "gemini", None, refresh=False)
        invalid = await post("profile_validate", profile={**MODEL, "provider": "unknown-secret"}, credentials={"api_key": "never-echo-key"})
        assert invalid.status_code == 400 and "profile.provider" in invalid.json()["field_errors"]
        assert "never-echo-key" not in invalid.text and "unknown-secret" not in invalid.text
        missing = await post("profile_validate", profile=MODEL)
        assert missing.status_code == 400 and "credentials.api_key" in missing.json()["field_errors"]
        malformed = await post("profile_validate", profile=MODEL, credentials={"api_key": {"secret": "never-echo-key"}})
        assert malformed.status_code == 400 and "never-echo-key" not in malformed.text
        backend.bridge.authorize_settings.side_effect = StoopwatchError("forbidden", "Permission revoked")
        assert (await post("setup_read")).status_code == 403
        assert (await post("catalog_read", provider="google")).status_code == 403
    assert "request_failed" not in backend.activity.stream.getvalue()


async def test_probe_requires_explicit_consent_and_reports_safe_progress_and_failure(backend):
    await create_profile(backend)
    backend.configuration.probe = AsyncMock(return_value={"usage": USAGE})
    backend.activity.reporter = SimpleNamespace(capture_event=Mock())
    async with client_for(backend) as post:
        for confirmation in ({}, {"confirm_billable": False}, {"confirm_billable": 1}):
            invalid = await post("profile_test", name="custom", expected_revision=1, **confirmation)
            assert invalid.status_code == 400
        backend.configuration.probe.assert_not_awaited()
        passed = await post("profile_test", name="custom", expected_revision=1, confirm_billable=True)
        assert passed.status_code == 200 and passed.json()["usage"] == USAGE
        error = StoopwatchError("model_http_error", "The model endpoint rejected the request")
        error.details = {"http_status": 401, "exception_type": "ModelHTTPError", "body": "never-echo-key"}
        backend.configuration.probe.side_effect = error
        failed = await post("profile_test", name="custom", expected_revision=1, confirm_billable=True)
        assert failed.status_code == 422 and failed.json()["details"] == {"http_status": 401, "exception_type": "ModelHTTPError"}
        assert "never-echo-key" not in failed.text
        backend.activity.reporter.capture_event.assert_not_called()
        backend.configuration.probe.side_effect = RuntimeError("never-echo-key")
        internal = await post("profile_test", name="custom", expected_revision=1, confirm_billable=True)
        assert internal.status_code == 500 and "never-echo-key" not in internal.text
        backend.activity.reporter.capture_event.assert_called_once()
    logs = backend.activity.stream.getvalue()
    assert "model_profile_test_started" in logs and "model_profile_test_passed" in logs and "model_profile_test_failed" in logs
    assert '"http_status":401' in logs and '"level":"warn"' in logs
    assert "never-echo-key" not in logs and "private-test-model-key" not in logs


async def test_disconnect_cancels_probe_before_releasing_request(backend):
    entered, cancelled = asyncio.Event(), asyncio.Event()
    async def blocked_probe(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    backend.configuration.probe = blocked_probe
    app = create_app(backend.settings, services=backend)
    body = json.dumps({"organization_id": 41, "profile": MODEL, "credentials": {"api_key": "fake"}, "confirm_billable": True}).encode()
    messages = asyncio.Queue()
    await messages.put({"type": "http.request", "body": body})
    output = []
    async def send(message):
        output.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/api/settings/profile_test", "raw_path": b"/api/settings/profile_test", "query_string": b"",
             "headers": [(key.lower().encode(), value.encode()) for key, value in sign_headers(body, PRINCIPAL, SECRET).items()]}
    async with LifespanManager(app):
        task = asyncio.create_task(app(scope, messages.get, send))
        await asyncio.wait_for(entered.wait(), 2)
        await messages.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, 2)
    assert cancelled.is_set()
    assert next(message["status"] for message in output if message["type"] == "http.response.start") == 499
    assert "model_profile_test_cancelled" in backend.activity.stream.getvalue()


async def test_total_diagnostic_deadline_cancels_metadata_before_any_model_call(backend):
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def slow_catalog(profile):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    backend.configuration.catalog = SimpleNamespace(resolve=slow_catalog)
    backend.configuration.probe = AsyncMock()
    async with client_for(backend) as post:
        response = await post("profile_test", profile=MODEL, credentials={"api_key": "fixture-key"},
                              confirm_billable=True, timeout_seconds=0.02)
    assert response.status_code == 422 and response.json()["error"] == "agent_timeout"
    assert started.is_set() and cancelled.is_set()
    backend.configuration.probe.assert_not_awaited()


async def test_existing_profile_table_migrates_without_reencrypting_legacy_key(backend):
    from psycopg.types.json import Jsonb

    from stoopwatch.configuration_store import SCHEMA

    encrypted = backend.configuration.cipher.require().encrypt(json.dumps({
        "organization_id": 41, "name": "legacy", "api_key": "old-persisted-key"}).encode()).decode()
    async with backend.store.pool.connection() as connection:
        await connection.execute("ALTER TABLE stoopwatch.model_profiles DROP COLUMN credential_fields")
        await connection.execute("""INSERT INTO stoopwatch.model_profiles
            (organization_id,name,revision,profile,encrypted_api_key,updated_by)
            VALUES (%s,%s,nextval('stoopwatch.model_profile_revision'),%s,%s,%s)""",
            (41, "legacy", Jsonb(MODEL), encrypted, PRINCIPAL.actor.user_id))
        await connection.execute(SCHEMA)
    listed = await dispatch(backend, "profiles_read")
    legacy = next(row for row in listed["profiles"] if row["name"] == "legacy")
    assert legacy["credential_fields"] == ["api_key"] and legacy["api_key_configured"]
    assert (await backend.configuration.model(41, "legacy"))[1] == {"api_key": "old-persisted-key"}
    async with backend.store.configuration.session(41) as session:
        assert (await session.profile("legacy"))["encrypted_api_key"] == encrypted

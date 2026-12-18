"""Durable UI configuration: authorization, optimistic edits, secrets and live policy."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.fernet import Fernet
from database_fixtures import database as database
from pydantic import SecretStr
from test_contracts import PRINCIPAL, SCOPE, SECRET, configuration

from stoopwatch.activity import Activity
from stoopwatch.auth import sign_headers, verify_headers
from stoopwatch.capabilities.hunch import DEFINITION
from stoopwatch.config import ModelOptions
from stoopwatch.configuration import REQUESTS, Configuration, SettingsCipher
from stoopwatch.domain import StoopwatchError
from stoopwatch.sentry import SentryBridge
from stoopwatch.server import create_app
from stoopwatch.store import Store

MODEL = {"provider": "openai", "model": "fixture", "base_url": "https://llm.fixture.invalid/v1",
         "context_window": 32000, "output_limit": 16000}


@pytest.fixture
async def backend(database, monkeypatch):
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    settings = configuration()
    store = Store(database, {"hunch": DEFINITION})
    await store.open()
    service = SimpleNamespace(settings=settings, store=store, configuration=Configuration(settings, store),
        secrets=[SECRET], bridge=SimpleNamespace(authorize_settings=AsyncMock()),
        activity=Activity(stream=io.StringIO()), open=AsyncMock(), close=AsyncMock())
    try:
        yield service
    finally:
        await store.close()


async def dispatch(service, action, **values):
    payload = REQUESTS[action].model_validate({"organization_id": SCOPE.organization_id, **values})
    return await service.configuration.handle(action, payload, PRINCIPAL, service.bridge)


async def create_profile(service, name="custom", key="private-test-model-key", **values):
    return await dispatch(service, "profile_save", name=name, expected_revision=0, profile=MODEL,
                          api_key=key, **values)


async def test_fallback_then_enable_new_project_and_cross_pod_edits(backend):
    initial = await dispatch(backend, "project_read", project_id=SCOPE.project_id)
    assert initial["source"] == "deployment" and initial["revision"] == 0
    assert '"api_key"' not in json.dumps(initial)
    assert '"kind": "env"' not in json.dumps(initial)
    new = await dispatch(backend, "project_read", project_id=999)
    assert new["source"] == "unconfigured" and not new["settings"]["enabled"]
    await create_profile(backend)
    changed = {**new["settings"], "enabled": True, "profile": "custom", "instructions": "Check retries first.",
               "stage_profiles": {"refine": next(iter(backend.settings.profiles))}}
    saved = await dispatch(backend, "project_save", project_id=999, expected_revision=0, settings=changed)
    assert saved["revision"] == 1 and saved["source"] == "database"
    other_store = Store(backend.store.pool.conninfo, {"hunch": DEFINITION})
    await other_store.open()
    try:
        other = Configuration(backend.settings, other_store)
        scope = SCOPE.model_copy(update={"project_id": 999})
        assert (await other.project(scope)).instructions == "Check retries first."
        with pytest.raises(StoopwatchError, match="reload"):
            await dispatch(backend, "project_save", project_id=999, expected_revision=0, settings=changed)
        await dispatch(backend, "project_save", project_id=999, expected_revision=1,
                       settings={**changed, "enabled": False})
        with pytest.raises(StoopwatchError, match="not enabled"):
            await other.project(scope)
    finally:
        await other_store.close()


async def test_keys_are_write_only_encrypted_identity_bound_and_blank_preserves(backend):
    saved = await create_profile(backend)
    text = json.dumps(saved)
    assert "private-test-model-key" not in text and "encrypted" not in text and '"api_key"' not in text
    assert saved["profile"]["api_key_configured"]
    async with backend.store.configuration.session(SCOPE.organization_id) as session:
        row = await session.profile("custom")
    assert "private-test-model-key" not in row["encrypted_api_key"]
    options, key = await backend.configuration.model(SCOPE.organization_id, "custom")
    assert isinstance(options, ModelOptions) and key.get_secret_value() == "private-test-model-key"
    await dispatch(backend, "profile_save", name="custom", expected_revision=1,
                   profile={**MODEL, "model": "changed"}, api_key="  ")
    options, key = await backend.configuration.model(SCOPE.organization_id, "custom")
    assert options.model == "changed" and key.get_secret_value() == "private-test-model-key"
    cipher = backend.configuration.cipher
    for org, name in ((42, "custom"), (41, "different")):
        with pytest.raises(StoopwatchError, match="could not be decrypted"):
            cipher.decrypt(org, name, row["encrypted_api_key"])
    with pytest.raises(StoopwatchError, match="no longer available"):
        await backend.configuration.model(42, "custom")
    isolated = await backend.configuration.handle("profiles_read", REQUESTS["profiles_read"](organization_id=42),
        PRINCIPAL.model_copy(update={"organization_id": 42}), backend.bridge)
    assert all(profile["name"] != "custom" for profile in isolated["profiles"])
    with pytest.raises(StoopwatchError, match="requires an API key"):
        await create_profile(backend, "blank", key="")


async def test_deployment_profiles_and_references_cannot_be_replaced_or_deleted(backend):
    name = next(iter(backend.settings.profiles))
    with pytest.raises(StoopwatchError, match="read-only"):
        await create_profile(backend, name)
    await create_profile(backend)
    project = (await dispatch(backend, "project_read", project_id=SCOPE.project_id))["settings"]
    with pytest.raises(StoopwatchError, match="unavailable model"):
        await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                       settings={**project, "profile": "another-org-profile"})
    with pytest.raises(StoopwatchError, match="unavailable MCP"):
        await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                       settings={**project, "mcp_servers": ["unconfigured"]})
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                   settings={**project, "stage_profiles": {"refine": "custom"}})
    with pytest.raises(StoopwatchError, match="still references"):
        await dispatch(backend, "profile_delete", name="custom", expected_revision=1)
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=1, settings=project)
    assert await dispatch(backend, "profile_delete", name="custom", expected_revision=1) == {"deleted": "custom"}


async def test_concurrent_profile_delete_and_project_selection_preserve_reference_integrity(backend):
    await create_profile(backend)
    project = (await dispatch(backend, "project_read", project_id=99))["settings"]
    results = await asyncio.gather(
        dispatch(backend, "project_save", project_id=99, expected_revision=0,
                 settings={**project, "enabled": True, "profile": "custom"}),
        dispatch(backend, "profile_delete", name="custom", expected_revision=1), return_exceptions=True)
    assert sum(isinstance(result, StoopwatchError) for result in results) == 1
    async with backend.store.configuration.session(SCOPE.organization_id) as session:
        project, profile = await session.project(99), await session.profile("custom")
    assert project is None or profile is not None


async def test_profile_recreation_does_not_accept_stale_editor_revision(backend):
    original = await create_profile(backend)
    revision = original["profile"]["revision"]
    await dispatch(backend, "profile_delete", name="custom", expected_revision=revision)
    replacement = await create_profile(backend, key="replacement-key")
    assert replacement["profile"]["revision"] > revision
    with pytest.raises(StoopwatchError, match="reload"):
        await dispatch(backend, "profile_save", name="custom", expected_revision=revision, profile=MODEL,
                       api_key="stale-editor-key")
    _, key = await backend.configuration.model(SCOPE.organization_id, "custom")
    assert key.get_secret_value() == "replacement-key"


async def test_missing_encryption_allows_project_choices_but_refuses_new_credentials(backend, monkeypatch):
    monkeypatch.delenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY")
    backend.configuration = Configuration(backend.settings, backend.store)
    initial = await dispatch(backend, "project_read", project_id=SCOPE.project_id)
    assert not initial["encryption_available"]
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                   settings=initial["settings"])
    with pytest.raises(StoopwatchError) as error:
        await create_profile(backend)
    assert error.value.kind == "settings_encryption_unavailable"


async def test_signed_settings_api_rechecks_permissions_and_never_echoes_invalid_keys(backend):
    app = create_app(backend.settings, services=backend)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        async def post(action, value, *, signed=True):
            body = json.dumps({"organization_id": SCOPE.organization_id, **value}).encode()
            return await client.post("/api/settings/" + action, content=body,
                                     headers=sign_headers(body, PRINCIPAL, SECRET) if signed else {})
        assert (await post("profiles_read", {}, signed=False)).status_code == 401
        invalid = await post("profile_save", {"name": "custom", "expected_revision": 0, "profile": MODEL,
                                              "api_key": {"secret": "never-log-this-key"}})
        assert invalid.status_code == 400 and "never-log-this-key" not in invalid.text
        nested_secret = await post("profile_save", {"name": "custom", "expected_revision": 0,
            "profile": {**MODEL, "settings": {"extra_headers": {"Authorization": "never-log-this-key"}}},
            "api_key": "valid-key"})
        assert nested_secret.status_code == 400 and "never-log-this-key" not in nested_secret.text
        backend.bridge.authorize_settings.side_effect = StoopwatchError("forbidden", "Settings permission revoked")
        denied = await post("project_save", {"project_id": SCOPE.project_id, "expected_revision": 0,
                                             "settings": {"enabled": True, "profile": "default"}})
        assert denied.status_code == 403
        backend.bridge.authorize_settings.side_effect = None
        saved = await post("profile_save", {"name": "custom", "expected_revision": 0, "profile": MODEL,
                                            "api_key": "never-log-this-key"})
        assert saved.status_code == 200 and "never-log-this-key" not in saved.text
        backend.bridge.authorize_settings.assert_awaited_with(PRINCIPAL, SCOPE.organization_id,
                                                               project_id=None, write=True)
        logs = backend.activity.stream.getvalue()
        assert "settings_profile_save" in logs and "never-log-this-key" not in logs
        assert "request_failed" not in logs


async def test_native_settings_bridge_binds_current_ids_and_signatures():
    calls = []
    expected = {"organization_id": 41, "project_id": 59}

    def respond(request):
        principal = verify_headers(request.content, request.headers, [SECRET])
        assert principal == PRINCIPAL
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=expected)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bridge = SentryBridge("https://sentry.fixture.invalid", SECRET, SECRET, client)
        await bridge.authorize_settings(PRINCIPAL, 41, project_id=59, write=True)
        assert calls[-1] == ("/api/0/projects/41/59/stoopwatch/settings/bridge/", {"operation": "authorize", "write": True})
        expected["project_id"] = 60
        with pytest.raises(StoopwatchError, match="different settings scope"):
            await bridge.authorize_settings(PRINCIPAL, 41, project_id=59)
        with pytest.raises(StoopwatchError, match="does not match"):
            await bridge.authorize_settings(PRINCIPAL, 42)
        expected.clear()
        expected["organization_id"] = 41
        await bridge.authorize_settings(PRINCIPAL, 41, write=True)
        assert calls[-1][0] == "/api/0/organizations/41/stoopwatch/settings/bridge/"


def test_wrong_encryption_key_is_safe(monkeypatch):
    settings = configuration()
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    cipher = SettingsCipher(settings)
    encrypted = cipher.encrypt(41, "custom", SecretStr("private-test-model-key"))
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(StoopwatchError, match="could not be decrypted"):
        SettingsCipher(settings).decrypt(41, "custom", encrypted)


async def test_queued_stage_uses_current_profile_and_disable_fences_its_checkpoint(backend, tmp_path):
    from uuid import uuid4

    from stoopwatch.capabilities.hunch.workflow import Workflow
    from stoopwatch.domain import StageRequest

    accepted = await backend.store.submit(StageRequest(request_id=uuid4(), scope=SCOPE,
        capability="hunch", stage="investigate"), PRINCIPAL)
    await create_profile(backend)
    project = (await dispatch(backend, "project_read", project_id=SCOPE.project_id))["settings"]
    selected = {**project, "stage_profiles": {"investigate": "custom"}, "repositories": [],
                "use_linked_repositories": False, "instructions": "Investigate retry timing first."}
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0, settings=selected)
    await dispatch(backend, "profile_save", name="custom", expected_revision=1,
                   profile={**MODEL, "model": "selected-after-queue", "max_output_tokens": 12000})
    job = await backend.store.claim("settings-fixture", 60)
    assert job.run_id == accepted.run_id
    backend.bridge.authorize = AsyncMock()
    backend.bridge.call = AsyncMock(side_effect=lambda scope, principal, operation:
        {"issue": {}, "event": {}, "repositories": {"repositories": []}}[operation])
    observed = []

    class Runner:
        async def run(self, request, *, on_checkpoint, on_activity):
            observed.append(request)
            assert request.model["model"] == "selected-after-queue"
            assert request.model["api_key"] == "private-test-model-key"
            assert request.model["max_output_tokens"] == 12000
            assert "Investigate retry timing first." in request.prompt
            await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=1,
                           settings={**selected, "enabled": False})
            await on_checkpoint(b"private history")
            pytest.fail("A disabled project must not continue or save a new checkpoint")

    settings = backend.settings.model_copy(update={"work_root": tmp_path / "scratch"})
    workflow = Workflow(settings, backend.store, backend.bridge, None, backend.activity,
                        runner=Runner(), configuration=backend.configuration)
    with pytest.raises(StoopwatchError, match="not enabled"):
        await workflow.run(job)
    assert len(observed) == 1
    assert (await backend.store.read_private(job))["command_checkpoint"] is None
    assert not list(settings.work_root.iterdir())


async def test_saved_artifacts_obey_current_database_repository_policy(backend):
    from stoopwatch.capabilities.hunch.workflow import Workflow

    settings = (await dispatch(backend, "project_read", project_id=SCOPE.project_id))["settings"]
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                   settings={**settings, "use_linked_repositories": False, "repositories": [{"repository_id": 91}]})
    identity = {"repository_id": 91, "provider": "gitlab", "external_id": "194", "full_name": "team/project",
                "integration_id": 13}
    backend.bridge.call = AsyncMock(return_value={"repositories": []})
    backend.bridge.repository = AsyncMock(return_value=identity)
    workflow = Workflow(backend.settings, backend.store, backend.bridge, None, backend.activity,
                        configuration=backend.configuration)
    artifacts = {"investigate": {"repositories": [identity]}}
    await workflow.authorize_artifacts(SCOPE, PRINCIPAL, artifacts)
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=1,
                   settings={**settings, "use_linked_repositories": False, "repositories": []})
    with pytest.raises(StoopwatchError, match="no longer linked or enabled"):
        await workflow.authorize_artifacts(SCOPE, PRINCIPAL, artifacts)


async def test_signed_cancel_still_stops_active_run_after_project_disabled(backend):
    from uuid import UUID, uuid4

    from stoopwatch.domain import Actor, StageRequest

    accepted = await backend.store.submit(StageRequest(request_id=uuid4(), scope=SCOPE,
        capability="hunch", stage="investigate"), PRINCIPAL)
    await backend.store.claim("settings-cancellation-fixture", 60)
    running = await backend.store.read(SCOPE, accepted.run_id)
    assert running["status"] == "running"
    project = (await dispatch(backend, "project_read", project_id=SCOPE.project_id))["settings"]
    await dispatch(backend, "project_save", project_id=SCOPE.project_id, expected_revision=0,
                   settings={**project, "enabled": False})
    backend.bridge.authorize = AsyncMock()
    backend.store.cancel = AsyncMock(wraps=backend.store.cancel)
    value = {"scope": SCOPE.model_dump(), "run_id": accepted.run_id, "expected_revision": running["revision"],
             "request_id": str(uuid4())}
    body = json.dumps(value).encode()
    app = create_app(backend.settings, services=backend)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        assert (await client.post("/api/runs/cancel", content=body)).status_code == 401
        wrong_scope = PRINCIPAL.model_copy(update={"organization_id": 42})
        assert (await client.post("/api/runs/cancel", content=body,
            headers=sign_headers(body, wrong_scope, SECRET))).status_code == 403
        backend.bridge.authorize.side_effect = StoopwatchError("forbidden", "Current Sentry permission revoked")
        assert (await client.post("/api/runs/cancel", content=body,
            headers=sign_headers(body, PRINCIPAL, SECRET))).status_code == 403
        backend.store.cancel.assert_not_awaited()
        backend.bridge.authorize.side_effect = None
        other_actor = PRINCIPAL.model_copy(update={"actor": Actor(type="user", id=74)})
        assert (await client.post("/api/runs/cancel", content=body,
            headers=sign_headers(body, other_actor, SECRET))).status_code == 403
        assert (await backend.store.read(SCOPE, accepted.run_id))["status"] == "running"
        backend.store.cancel.reset_mock()
        # Read/export/start/continue remain disabled; only stopping work bypasses
        # the project-enabled gate, while identity and current access still apply.
        for action in ("state", "brief", "start", "continue"):
            request_value = {"scope": SCOPE.model_dump(), "run_id": accepted.run_id} if action in {"state", "brief"} else {
                "scope": SCOPE.model_dump(), "capability": "hunch", "stage": "investigate" if action == "start" else "refine",
                "request_id": str(uuid4()), **({"run_id": accepted.run_id, "expected_revision": running["revision"]}
                                             if action == "continue" else {})}
            request_body = json.dumps(request_value).encode()
            assert (await client.post("/api/runs/" + action, content=request_body,
                headers=sign_headers(request_body, PRINCIPAL, SECRET))).status_code == 403
        response = await client.post("/api/runs/cancel", content=body, headers=sign_headers(body, PRINCIPAL, SECRET))
        assert response.status_code == 200 and response.json()["status"] == "cancelled"
    backend.store.cancel.assert_awaited_once_with(SCOPE, accepted.run_id, PRINCIPAL, running["revision"],
                                                request_id=UUID(value["request_id"]))
    backend.bridge.authorize.assert_awaited_with(SCOPE, PRINCIPAL)
    assert (await backend.store.read(SCOPE, accepted.run_id))["status"] == "cancelled"

import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from asgi_lifespan import LifespanManager
from pydantic import ValidationError

from stoopwatch.activity import Activity, sanitized_event
from stoopwatch.auth import (
    body_signature,
    key_id,
    sign_headers,
    verify_signature,
    verify_viewer,
    viewer_token,
)
from stoopwatch.config import FileSecret, ModelProfile, Settings, load_settings, resolve_secret
from stoopwatch.domain import Accepted, Actor, Principal, Scope, StoopwatchError
from stoopwatch.models import ModelCatalog
from stoopwatch.server import create_app

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = json.loads((ROOT / "compatibility/sentry-26.11.0/auth-fixtures.json").read_text())
SECRET = FIXTURES["test_secret"]
NOW = FIXTURES["oracle"]["clock_unix_seconds"]
SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)


def configuration():
    value = json.loads((ROOT / "config.example.json").read_text())
    value["projects"][0].update(organization_id=41, project_id=59)
    return Settings.model_validate(value)


@pytest.mark.parametrize("fixture", FIXTURES["viewer_context"], ids=lambda value: value["name"])
def test_native_viewer_oracles(fixture):
    if fixture["accepted"]:
        actual = verify_viewer(fixture["token"], ["rotated-other-key", SECRET], now=NOW)
        assert actual.organization_id == fixture["context"]["organization_id"]
        assert actual.actor.type == fixture["context"]["actor"]["type"]
    else:
        with pytest.raises(StoopwatchError):
            verify_viewer(fixture["token"], [SECRET], now=NOW)


def test_native_exact_byte_signatures_rotation_and_non_elevated_renewal():
    assert key_id(SECRET) == FIXTURES["expected_kid"]
    for fixture in FIXTURES["body_signatures"]:
        body = base64.b64decode(fixture["body_base64"])
        assert body_signature(body, SECRET) == fixture["authorization"]
        verify_signature(body, fixture["authorization"], ["rotated-other-key", SECRET])
        with pytest.raises(StoopwatchError):
            verify_signature(body + b" ", fixture["authorization"], [SECRET])
    actor = verify_viewer(FIXTURES["renewal"]["elevated_token"], [SECRET], now=NOW)
    def claims(token):
        return jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims(viewer_token(actor, SECRET, now=NOW)) == claims(FIXTURES["renewal"]["identity_only_token"])


def test_environment_and_file_configuration_does_not_disclose_secrets(monkeypatch, tmp_path):
    for name in ("STOOPWATCH_ERROR_DSN", "STOOPWATCH_ENVIRONMENT", "STOOPWATCH_RELEASE",
                 "SENTRY_DSN", "SENTRY_ENVIRONMENT", "SENTRY_RELEASE"):
        monkeypatch.delenv(name, raising=False)
    value = configuration().model_dump(mode="json")
    monkeypatch.setenv("STOOPWATCH_CONFIG_JSON", json.dumps(value))
    actual, base = load_settings()
    assert actual == configuration() and base is None
    monkeypatch.setenv("STOOPWATCH_CONFIG", "anything.json")
    with pytest.raises(StoopwatchError, match="Choose JSON"):
        load_settings()
    (tmp_path / "key").write_text("private-test-value")
    secret = resolve_secret(FileSecret(kind="file", path=Path("key")), tmp_path)
    assert "private-test-value" not in repr(secret)
    with pytest.raises(StoopwatchError):
        resolve_secret(FileSecret(kind="file", path=Path("key")))
    with pytest.raises(ValidationError):
        Scope(organization_id=True, project_id=59, group_id=71)


async def test_catalog_exact_endpoint_and_no_fallback_capacities(tmp_path):
    catalog = {"standard": {"api": "https://model.example/v1", "models": {"m": {"tool_call": True,
        "limit": {"context": 10000, "output": 2000}}}},
        "coding": {"api": "https://model.example/coding/v1", "models": {"m": {"tool_call": True,
        "limit": {"context": 30000, "output": 12000}}}}}
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog))
    profile = ModelProfile(provider="openai", model="m", base_url="https://model.example/coding/v1",
                           api_key={"kind": "env", "name": "TEST_KEY"})
    facts = await ModelCatalog("unused", path).resolve(profile)
    assert facts["catalog_provider"] == "coding" and facts["max_output_tokens"] == 12000
    capped = await ModelCatalog("unused", path).resolve(profile.model_copy(update={"max_output_tokens": 9000}))
    assert capped["max_output_tokens"] == 9000
    with pytest.raises(StoopwatchError, match="exceed"):
        await ModelCatalog("unused", path).resolve(profile.model_copy(update={"max_output_tokens": 12001}))
    with pytest.raises(StoopwatchError, match="ambiguous"):
        await ModelCatalog("unused", path).resolve(profile.model_copy(update={"base_url": "https://other.example"}))
    offline = await ModelCatalog("unreachable").resolve(profile.model_copy(update={"context_window": 40000, "output_limit": 20000}))
    assert offline["source"] == "operator"


async def test_signed_ingress_binds_actor_and_scope_and_current_permissions():
    service = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), secrets=[SECRET],
        configuration=SimpleNamespace(project=AsyncMock(return_value=configuration().projects[0])),
        bridge=SimpleNamespace(authorize=AsyncMock(), call=AsyncMock()),
        store=SimpleNamespace(submit=AsyncMock(return_value=Accepted(1, uuid4(), 1)), read=AsyncMock(), cancel=AsyncMock()),
        activity=Activity(stream=io.StringIO()))
    app = create_app(configuration(), services=service)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        value = {"scope": SCOPE.model_dump(), "capability": "hunch", "stage": "investigate", "request_id": str(uuid4())}
        body = json.dumps(value).encode()
        headers = sign_headers(body, PRINCIPAL, SECRET)
        assert (await client.post("/api/runs/start", content=body, headers=headers)).status_code == 200
        service.store.submit.assert_awaited_once()
        assert service.store.submit.call_args.args[1] == PRINCIPAL
        assert (await client.post("/api/runs/start", content=body + b" ", headers=headers)).status_code == 401
        changed = {**value, "scope": {**SCOPE.model_dump(), "project_id": 60}}
        changed_body = json.dumps(changed).encode()
        assert (await client.post("/api/runs/start", content=changed_body,
            headers=sign_headers(changed_body, PRINCIPAL, SECRET))).status_code == 403
        service.bridge.authorize.side_effect = StoopwatchError("forbidden", "Current access revoked")
        assert (await client.post("/api/runs/start", content=body, headers=headers)).status_code == 403
        service.store.submit.assert_awaited_once()


@pytest.mark.parametrize("status,cancelled", [("cancelled", True)])
async def test_cancel_ingress_preserves_receipt_status_and_idempotency_key(status, cancelled):
    receipt = {"cancelled": cancelled, "status": status, "revision": 4}
    output = io.StringIO()
    service = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), secrets=[SECRET],
        configuration=SimpleNamespace(project=AsyncMock(return_value=configuration().projects[0])),
        bridge=SimpleNamespace(authorize=AsyncMock()),
        store=SimpleNamespace(cancel=AsyncMock(return_value=receipt)), activity=Activity(stream=output))
    app = create_app(configuration(), services=service)
    value = {"scope": SCOPE.model_dump(), "run_id": 1, "expected_revision": 3, "request_id": str(uuid4())}
    body = json.dumps(value).encode()
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        response = await client.post("/api/runs/cancel", content=body, headers=sign_headers(body, PRINCIPAL, SECRET))
    assert response.status_code == 200 and response.json() == receipt
    service.store.cancel.assert_awaited_once_with(SCOPE, 1, PRINCIPAL, 3, request_id=UUID(value["request_id"]))
    assert json.loads(output.getvalue())["event"] == "cancel_requested"


@pytest.mark.parametrize("case", ["typo", "publish", "duplicate_repository", "removed_check"])
def test_configuration_rejects_silently_ignored_or_overridden_settings(case):
    value = configuration().model_dump(mode="json")
    project = value["projects"][0]
    if case in {"typo", "publish"}:
        project["stage_profiles"] = {"investgate" if case == "typo" else "publish": project["profile"]}
    elif case == "duplicate_repository":
        project["repositories"] = [{"repository_id": 91}, {"repository_id": 91}]
    else:
        project["repositories"] = [{"repository_id": 91, "checks": [
            {"name": "test", "argv": ["true"]}, {"name": "test", "argv": ["false"]}]}]
    with pytest.raises(ValidationError):
        Settings.model_validate(value)


def test_stdout_error_is_useful_and_never_contains_exception_data():
    output = io.StringIO()
    activity = Activity(stream=output)
    error = StoopwatchError("model_response_error", "The model returned an unusable response")
    error.details = {"http_status": 503, "finish_reason": "network_error", "prompt": "DO-NOT-LOG"}
    activity.failure("command_failed", error, run_id=17, command_id="command", code="DO-NOT-LOG")
    activity.failure("unexpected_failure", RuntimeError("DO-NOT-LOG"))
    values = [json.loads(line) for line in output.getvalue().splitlines()]
    assert values[0]["http_status"] == 503 and values[0]["level"] == "error"
    assert values[1]["exception_type"] == "RuntimeError"
    assert "DO-NOT-LOG" not in output.getvalue()
    assert sanitized_event({"event_id": "id", "request": "DO-NOT-LOG", "breadcrumbs": "DO-NOT-LOG", "user": {}}, {}) == {"event_id": "id"}


def test_diagnostics_failures_never_change_workflow_outcomes():
    class BrokenStream:
        def write(self, _):
            raise BrokenPipeError("closed output")
    class BrokenReporter:
        def capture_event(self, _):
            raise RuntimeError("reporter unavailable")
        def flush(self):
            raise RuntimeError("reporter unavailable")
    activity = Activity(stream=BrokenStream())
    activity.reporter = BrokenReporter()
    activity.emit("command_completed", run_id=1)
    activity.failure("command_failed", RuntimeError("private details"))
    activity.close()


async def test_unavailable_http_skill_does_not_hide_other_locked_skills(tmp_path, monkeypatch):
    from stoopwatch.capabilities.hunch.workflow import Workflow
    from stoopwatch.skills import SkillsResolver, content_hash

    workspace = tmp_path / "repo"
    (workspace / "guidance").mkdir(parents=True)
    guidance = b"---\nname: good\ndescription: Working guidance\n---\nUse the verified source.\n"
    (workspace / "guidance/SKILL.md").write_bytes(guidance)
    (workspace / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {
        "good": {"sourceType": "local", "source": "guidance", "computedHash": content_hash({"SKILL.md": guidance}, 2)},
        "missing": {"sourceType": "download", "source": "https://missing.example/SKILL.md", "computedHash": "0" * 64},
    }}))
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    # Patch only the workflow's client factory, not HTTPX's public class used
    # by SDK runtime type annotations during lazy imports.
    monkeypatch.setattr("stoopwatch.capabilities.hunch.workflow.httpx",
                        SimpleNamespace(AsyncClient=lambda **_: client, HTTPError=httpx.HTTPError))
    workflow = Workflow(configuration(), None, None, None, Activity(stream=io.StringIO()))
    values = await SkillsResolver(tmp_path / "sources", AsyncMock(), workflow._fetch_skill).restore(workspace, tmp_path / "skills")
    assert {item["name"]: item["status"] for item in values} == {"good": "ready", "missing": "error"}
    assert values[1]["code"] == "source_unavailable"


@pytest.mark.parametrize("arguments,code", [(["inspect", "--help"], 0), (["inspect", "--id", "bad"], 2)])
def test_cli_usage_never_initializes_error_reporting(arguments, code):
    environment = {**os.environ, "STOOPWATCH_CONFIG_JSON": "invalid-json"}
    result = subprocess.run([sys.executable, "-m", "stoopwatch.cli", *arguments], text=True,
                            capture_output=True, env=environment)
    assert result.returncode == code
    assert "usage:" in result.stdout + result.stderr
    assert "operation_failed" not in result.stdout + result.stderr


def readonly_service(*, artifacts=None, completed_stage="investigate", run_status="completed"):
    """Use the real read/export boundary with only database and Sentry I/O stubbed."""
    from stoopwatch.capabilities import Capabilities
    from stoopwatch.capabilities.hunch.workflow import Workflow
    from stoopwatch.server import Services

    settings = configuration()
    project = settings.projects[0].model_copy(update={"repositories": [], "use_linked_repositories": True})
    settings = settings.model_copy(update={"projects": [project]})
    identity = {"repository_id": 91, "provider": "gitlab", "external_id": "194", "full_name": "team/project",
                "integration_id": 13}
    brief = {"filename": "hunch.md", "media_type": "text/markdown; charset=utf-8", "content": "# Hunch\nSaved evidence.\n"}
    run = {"id": 7, "scope": SCOPE.model_dump(), "revision": 3, "status": run_status, "capability": "hunch",
           "current_stage": "refine" if run_status == "running" else "investigate", "completed_stage": completed_stage,
           "artifacts": artifacts if artifacts is not None else {"investigate": {"brief": brief, "repositories": [identity]}},
           "commands": []}
    service = Services.__new__(Services)
    service.settings, service.secrets = settings, [SECRET]
    service.open, service.close = AsyncMock(), AsyncMock()
    service.activity = Activity(stream=io.StringIO())
    service.store = SimpleNamespace(read=AsyncMock(return_value=run), open=AsyncMock(), close=AsyncMock())
    service.bridge = SimpleNamespace(authorize=AsyncMock(), repository=AsyncMock(return_value=identity),
        call=AsyncMock(return_value={"repositories": [{"repository_id": 91}]}))
    service.client = SimpleNamespace(aclose=AsyncMock())
    service.configuration = SimpleNamespace(project=AsyncMock(return_value=project),
        catalog=ModelCatalog(settings.catalog_url, settings.catalog_file))
    workflow = Workflow(settings, service.store, service.bridge, None, service.activity,
                        configuration=service.configuration)
    service.workflow = Capabilities({"hunch": workflow})
    return service, brief


@pytest.mark.parametrize("action", ["state", "brief"])
async def test_completed_artifacts_are_reauthorized_before_state_or_download(action):
    service, brief = readonly_service(run_status="running")
    app = create_app(service.settings, services=service)
    body = json.dumps({"scope": SCOPE.model_dump(), "run_id": 7}).encode()
    headers = sign_headers(body, PRINCIPAL, SECRET)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        response = await client.post(f"/api/runs/{action}", content=body, headers=headers)
        assert response.status_code == 200 and brief["content"] in response.text.replace("\\n", "\n")
        if action == "brief":
            assert response.json() == brief, "Export the completed investigation even while refinement runs"
        service.bridge.repository.assert_awaited_once_with(SCOPE, PRINCIPAL, 91)
        service.bridge.call.return_value = {"repositories": []}
        revoked = await client.post(f"/api/runs/{action}", content=body, headers=headers)
        assert revoked.status_code == 403 and "Saved evidence" not in revoked.text
        service.bridge.authorize.side_effect = StoopwatchError("forbidden", "Project access revoked")
        service.store.read.reset_mock()
        revoked_project = await client.post(f"/api/runs/{action}", content=body, headers=headers)
        assert revoked_project.status_code == 403 and "Saved evidence" not in revoked_project.text
        service.store.read.assert_not_awaited()


@pytest.mark.parametrize("case,status", [("no_run", 404), ("no_completed_brief", 409), ("wrong_scope", 403),
                                         ("changed_repository", 409), ("unknown_capability", 400)])
async def test_brief_download_errors_do_not_return_saved_content(case, status):
    service, _ = readonly_service()
    if case == "no_run":
        service.store.read.side_effect = StoopwatchError("not_found", "Run not found")
    elif case == "no_completed_brief":
        service.store.read.return_value["completed_stage"] = None
    elif case == "changed_repository":
        service.bridge.repository.return_value = {**service.bridge.repository.return_value, "external_id": "new-project"}
    elif case == "unknown_capability":
        service.store.read.return_value["capability"] = "unregistered"
    scope = SCOPE.model_copy(update={"organization_id": 42}) if case == "wrong_scope" else SCOPE
    body = json.dumps({"scope": scope.model_dump(), "run_id": 7}).encode()
    app = create_app(service.settings, services=service)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://service") as client:
        response = await client.post("/api/runs/brief", content=body, headers=sign_headers(body, PRINCIPAL, SECRET))
    assert response.status_code == status and "Saved evidence" not in response.text


def export_arguments(*extra):
    return ["export", "--organization", "41", "--project", "59", "--group", "71", "--run", "7", "--user", "73", *extra]


@pytest.mark.parametrize("to_file", [True, False])
def test_cli_exports_only_completed_markdown_after_permission_checks(to_file, tmp_path, monkeypatch, capsys):
    from stoopwatch import cli

    service, brief = readonly_service()
    monkeypatch.setattr(cli, "load_settings", lambda _: (service.settings, None))
    monkeypatch.setattr(cli, "Services", lambda *_: service)
    path = tmp_path / "hunch.md"
    assert cli.main(export_arguments(*(["--output", str(path)] if to_file else []))) == 0
    captured = capsys.readouterr()
    assert (path.read_text() if to_file else captured.out) == brief["content"]
    if to_file:
        assert captured.out == ""
    service.bridge.authorize.assert_awaited_once_with(SCOPE, PRINCIPAL)
    service.bridge.repository.assert_awaited_once_with(SCOPE, PRINCIPAL, 91)
    service.store.close.assert_awaited_once()
    service.client.aclose.assert_awaited_once()


def test_cli_denied_export_does_not_create_file_and_existing_file_is_not_replaced(tmp_path, monkeypatch, capsys):
    from stoopwatch import cli

    service, _ = readonly_service()
    monkeypatch.setattr(cli, "load_settings", lambda _: (service.settings, None))
    monkeypatch.setattr(cli, "Services", lambda *_: service)
    service.bridge.authorize.side_effect = StoopwatchError("forbidden", "Current access revoked")
    path = tmp_path / "hunch.md"
    assert cli.main(export_arguments("--output", str(path))) == 1
    assert not path.exists() and "Saved evidence" not in capsys.readouterr().out
    service.bridge.authorize.side_effect = None
    path.write_text("existing handoff")
    assert cli.main(export_arguments("--output", str(path))) == 2
    assert path.read_text() == "existing handoff"

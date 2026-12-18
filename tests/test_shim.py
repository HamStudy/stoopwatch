"""Real Django/DRF requests; native Sentry models/auth are explicit boundaries.

These tests do not claim an installed Sentry acceptance run.
"""

import hashlib
import hmac
import json
from importlib.resources import files
from types import SimpleNamespace
from uuid import uuid4

import django
import pytest
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="test-only", ROOT_URLCONF=__name__, ALLOWED_HOSTS=["testserver"],
        STOOPWATCH_ENABLED=True, SEER_API_SHARED_SECRET="fixture-signing-key",
        INSTALLED_APPS=[], MIDDLEWARE=[__name__ + ".UserMiddleware", "django.middleware.csrf.CsrfViewMiddleware"],
        TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates"}],
        REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
    )
    django.setup()

from django.test import Client  # noqa: E402
from rest_framework.authentication import BaseAuthentication, SessionAuthentication  # noqa: E402
from rest_framework.exceptions import NotFound, ParseError, PermissionDenied  # noqa: E402
from rest_framework.permissions import BasePermission  # noqa: E402
from rest_framework.response import Response  # noqa: E402
from rest_framework.views import APIView  # noqa: E402
from stoopwatch_sentry.security import request_payload  # noqa: E402
from stoopwatch_sentry.views import build_repository_urlpatterns, build_urlpatterns  # noqa: E402


class UserMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.user = SimpleNamespace(id=7, is_authenticated=request.headers.get("X-Anonymous") != "1", is_active=True)
        return self.get_response(request)


class ViewerBoundary(BaseAuthentication):
    def authenticate(self, request):
        if request.headers.get("X-Viewer-Context") != "signed-viewer-fixture":
            raise PermissionDenied("A viewer context is required")
        return request._request.user, "verified-fixture"


class GroupPermissionBoundary(BasePermission):
    scope_map = {"GET": ["event:read"], "POST": ["event:write"]}

    def has_permission(self, request, view):
        return request.user is not None and request.user.is_authenticated


class GroupBoundary(APIView):
    authentication_classes = (SessionAuthentication,)

    def dispatch(self, request, *args, **kwargs):
        org = kwargs.pop("organization_id_or_slug")
        issue = kwargs.pop("issue_id")
        self.matches = org == "4512603652161536" and issue == "12"
        kwargs["group"] = host.group
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.matches:
            raise NotFound()
        if not host.access:
            raise PermissionDenied("Project access was revoked")


class ProjectSettingsPermissionBoundary(BasePermission):
    def has_permission(self, request, view):
        return (request.user is not None and request.user.is_authenticated and host.access
                and (request.method == "GET" or host.project_write))


class RepositoryListBoundary(APIView):
    authentication_classes = (SessionAuthentication,)

    def dispatch(self, request, *args, **kwargs):
        org = kwargs.pop("organization_id_or_slug")
        project_id = kwargs.pop("project_id_or_slug")
        self.matches = org == "4512603652161536" and project_id == "4"
        kwargs["project"] = host.group.project
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.matches:
            raise NotFound()

    def get(self, request, project):
        return Response([{"repositoryId": "90", "owner": "HamStudy", "name": "test"}] if host.linked else [])

    def post(self, request, project):
        host.calls.append(("repository_add", request.data))
        host.linked = True
        return Response(status=204)


class RepositoryItemBoundary(RepositoryListBoundary):
    def delete(self, request, project, repo_id):
        host.calls.append(("repository_delete", repo_id))
        host.linked = False
        return Response(status=204)


class HostBoundary:
    group_endpoint = GroupBoundary
    group_permission = GroupPermissionBoundary
    viewer_authentication = ViewerBoundary
    decorate = staticmethod(lambda cls: cls)
    repository_list_endpoint = RepositoryListBoundary
    repository_item_endpoint = RepositoryItemBoundary
    project_settings_permission = ProjectSettingsPermissionBoundary

    def reset(self):
        self.group = SimpleNamespace(id=12, project_id=4, title='<script>alert("bad")</script>',
                                     project=SimpleNamespace(organization_id=4512603652161536))
        self.calls = []
        self.access = True
        self.ai = True
        self.read = True
        self.project_write = True
        self.linked = True
        self.backend = {"run_id": 19, "command_id": str(uuid4()), "revision": 1}

    def authorize(self, request, group):
        if not self.ai or not self.read:
            raise PermissionDenied("Policy refused")
        self.calls.append(("authorize",))

    def authorize_project(self, request, project):
        if not self.ai:
            raise PermissionDenied("AI features are disabled")

    def proxy(self, action, payload):
        self.calls.append((action, payload))
        return self.backend, 200

    def evidence(self, group, operation):
        self.calls.append((operation, group.id))
        return {"value": operation}

    def describe_repository(self, group, repository_id):
        if not self.linked:
            raise PermissionDenied("Repository was unlinked")
        return {"repository_id": repository_id, "external_id": "gitlab.test:90"}


host = HostBoundary()
host.reset()
urlpatterns = [*build_urlpatterns(host), *build_repository_urlpatterns(host)]
API = "/api/0/organizations/4512603652161536/issues/12/stoopwatch/"
PAGE = "/stoopwatch/4512603652161536/12/"
REPOSITORIES = "/api/0/projects/4512603652161536/4/stoopwatch/repositories/"


@pytest.fixture(autouse=True)
def reset_host():
    host.reset()


def browser():
    client = Client(enforce_csrf_checks=True)
    assert client.get(PAGE).status_code == 200
    return client, client.cookies["csrftoken"].value


def post(client, csrf, action, **data):
    return client.post(API + action + "/", json.dumps(data), content_type="application/json", HTTP_X_CSRFTOKEN=csrf)


def test_authenticated_page_escapes_issue_data_and_uses_external_assets():
    client, _ = browser()
    response = client.get(PAGE)
    assert b"<script>alert" not in response.content
    assert b"&lt;script&gt;" in response.content
    assert response["Cache-Control"] == "private, no-store"
    assert client.get("/stoopwatch/assets/page.js").status_code == 200
    assert client.get(PAGE, HTTP_X_ANONYMOUS="1").status_code == 403
    assert client.get(PAGE.replace("/12/", "/99/")).status_code == 404


def test_start_requires_csrf_and_owns_scope_not_client_input():
    client, csrf = browser()
    body = {"request_id": str(uuid4()), "instruction": "investigate"}
    assert post(client, "", "start", **body).status_code == 403
    assert post(client, csrf, "start", **body, scope={"organization_id": 1}).status_code == 400
    assert post(client, csrf, "start", **body).status_code == 200
    action, payload = host.calls[-1]
    assert action == "start"
    assert payload["scope"] == {"organization_id": 4512603652161536, "project_id": 4, "group_id": 12}
    assert payload["stage"] == "investigate"
    assert payload["capability"] == "hunch"
    assert "principal" not in payload


@pytest.mark.parametrize("action,stage", [("continue", "investigate"), ("continue", "refine"), ("cancel", None)])
def test_stage_and_cancel_contracts(action, stage):
    client, csrf = browser()
    body = {"request_id": str(uuid4()), "run_id": "19", "expected_revision": 1}
    if stage:
        body["stage"] = stage
    assert post(client, csrf, action, **body).status_code == 200
    assert host.calls[-1][1]["run_id"] == 19
    assert host.calls[-2] == ("authorize",)


def test_revoked_access_opt_out_and_read_scope_block_dispatch():
    client, csrf = browser()
    for field in ("access", "ai", "read"):
        setattr(host, field, False)
        host.calls.clear()
        response = post(client, csrf, "continue", request_id=str(uuid4()), run_id=19,
                        expected_revision=1, capability="hunch", stage="refine")
        assert response.status_code == 403
        assert not any(item[0] == "continue" for item in host.calls)
        setattr(host, field, True)


def test_state_is_read_only_and_preserves_stage_outputs():
    client, csrf = browser()
    host.backend = {"run": {"id": 19, "scope": {}, "revision": 3, "status": "completed",
                            "artifacts": {"investigate": {"brief": {"content": "# Observed cause"}}}, "commands": []}}
    response = post(client, csrf, "state", run_id="19")
    assert response.status_code == 200
    assert response.json()["run"]["artifacts"]["investigate"]["brief"]["content"] == "# Observed cause"
    assert host.calls[-2] == ("authorize",)


def signed_bridge(data):
    body = json.dumps(data, separators=(",", ":")).encode()
    signature = "Rpcsignature rpc0:" + hmac.new(settings.SEER_API_SHARED_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {"HTTP_AUTHORIZATION": signature, "HTTP_X_VIEWER_CONTEXT": "signed-viewer-fixture"}


def test_bridge_requires_both_service_signature_and_current_viewer_access():
    client = Client(enforce_csrf_checks=True)
    body, headers = signed_bridge({"operation": "event"})
    assert client.post(API + "bridge/", body, content_type="application/json", **headers).status_code == 200
    assert client.post(API + "bridge/", body + b" ", content_type="application/json", **headers).status_code == 403
    headers.pop("HTTP_X_VIEWER_CONTEXT")
    assert client.post(API + "bridge/", body, content_type="application/json", **headers).status_code == 403
    body, headers = signed_bridge({"operation": "event"})
    host.access = False
    assert client.post(API + "bridge/", body, content_type="application/json", **headers).status_code == 403


def test_bridge_denies_unlinked_repositories_and_arbitrary_operations():
    client = Client()
    for data, expected in [({"operation": "repository", "repository_id": 90}, 403),
                           ({"operation": "http", "url": "https://secret.test"}, 400)]:
        host.linked = False
        body, headers = signed_bridge(data)
        assert client.post(API + "bridge/", body, content_type="application/json", **headers).status_code == expected


@pytest.mark.parametrize("operation", ["authorize_publish", "publish", "push", "edit_source"])
def test_bridge_has_no_publication_or_code_mutation_operations(operation):
    client = Client()
    body, headers = signed_bridge({"operation": operation})
    assert client.post(API + "bridge/", body, content_type="application/json", **headers).status_code == 404
    assert host.calls == [("authorize",)]


def test_repository_links_use_native_project_boundary_and_csrf():
    client, csrf = browser()
    assert client.get(REPOSITORIES).json()[0]["repositoryId"] == "90"
    assert client.delete(REPOSITORIES + "90/").status_code == 403
    assert client.delete(REPOSITORIES + "90/", HTTP_X_CSRFTOKEN=csrf).status_code == 204
    assert host.calls[-1] == ("repository_delete", 90)
    assert client.get(REPOSITORIES).json() == []
    payload = {"repos": [{"repositoryId": "90"}]}
    assert client.post(REPOSITORIES, json.dumps(payload), content_type="application/json",
                       HTTP_X_CSRFTOKEN=csrf).status_code == 204
    assert host.calls[-1] == ("repository_add", payload)
    assert client.put(REPOSITORIES, "{}", content_type="application/json", HTTP_X_CSRFTOKEN=csrf).status_code == 405
    assert client.get(REPOSITORIES.replace("/4/", "/5/")).status_code == 404


def test_repository_write_permission_and_opt_out_are_current():
    client, csrf = browser()
    for field in ("project_write", "ai", "access"):
        setattr(host, field, False)
        host.calls.clear()
        assert client.delete(REPOSITORIES + "90/", HTTP_X_CSRFTOKEN=csrf).status_code == 403
        assert not host.calls
        setattr(host, field, True)


@pytest.mark.parametrize("data", [{"request_id": "bad"}, {"request_id": str(uuid4()), "stage": "publish"},
                                  {"request_id": str(uuid4()), "run_id": 10},
                                  {"request_id": str(uuid4()), "instruction": {"secret": "bad"}}])
def test_start_contract_rejects_malformed_requests(data):
    with pytest.raises(ParseError):
        request_payload("start", data, host.group)


def test_composition_does_not_patch_native_modules_or_select_hosted_mode():
    package = files("stoopwatch_sentry")
    source = "\n".join(item.read_text() for item in package.iterdir() if item.name.endswith(".py"))
    assert 'include("sentry.conf.urls")' in source
    assert "SENTRY_MODE =" not in source
    assert "sys.modules" not in source
    assert "GroupAiEndpoint" not in source
    assert "project_repository__project_id" in source


def test_brief_download_is_server_owned_and_rechecks_access():
    client, csrf = browser()
    content = "# Hunch brief\n\n<script>alert('untrusted')</script>\nProposed fix: verify the transaction result.\n"
    host.backend = {"filename": "untrusted.html", "media_type": "text/html", "content": content}
    assert post(client, "", "brief", run_id=19).status_code == 403
    assert post(client, csrf, "brief", run_id=19, content="forged report").status_code == 400
    response = post(client, csrf, "brief", run_id="19")
    assert response.status_code == 200
    assert response.content.decode() == content
    assert response["Content-Type"] == "text/markdown; charset=utf-8"
    assert response["Content-Disposition"] == 'attachment; filename="hunch.md"'
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert host.calls[-1] == ("brief", {"run_id": 19, "scope": {
        "organization_id": 4512603652161536, "project_id": 4, "group_id": 12}})
    for field in ("access", "ai", "read"):
        setattr(host, field, False)
        host.calls.clear()
        assert post(client, csrf, "brief", run_id=19).status_code == 403
        assert not any(item[0] == "brief" for item in host.calls)
        setattr(host, field, True)
    assert client.post(API + "brief/", json.dumps({"run_id": 19}), content_type="application/json",
                       HTTP_X_CSRFTOKEN=csrf, HTTP_X_ANONYMOUS="1").status_code == 403


def test_brief_errors_stay_json_and_invalid_artifacts_fail_safely(monkeypatch):
    client, csrf = browser()
    monkeypatch.setattr(host, "proxy", lambda action, payload: ({"error": "conflict", "message": "No brief yet"}, 409))
    response = post(client, csrf, "brief", run_id=19)
    assert response.status_code == 409
    assert response.json()["message"] == "No brief yet"
    assert "Content-Disposition" not in response
    monkeypatch.setattr(host, "proxy", lambda action, payload: ({"content": {"secret": "private"}}, 200))
    response = post(client, csrf, "brief", run_id=19)
    assert response.status_code == 500
    assert response.json()["error"] == "operation_failed"
    assert b"private" not in response.content


@pytest.mark.parametrize("stage", ["root_cause", "solution", "code_changes", "publish", "feedback"])
def test_removed_repair_stages_cannot_be_dispatched(stage):
    client, csrf = browser()
    response = post(client, csrf, "continue", request_id=str(uuid4()), run_id=19,
                    expected_revision=1, capability="hunch", stage=stage)
    assert response.status_code == 400
    assert not any(item[0] == "continue" for item in host.calls)


def test_hunch_page_cannot_dispatch_another_capability():
    client, csrf = browser()
    assert post(client, csrf, "start", request_id=str(uuid4()), capability="other", stage="investigate").status_code == 400
    assert not any(item[0] == "start" for item in host.calls)

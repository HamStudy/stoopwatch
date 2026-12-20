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
from rest_framework.exceptions import NotFound, PermissionDenied  # noqa: E402
from rest_framework.permissions import BasePermission  # noqa: E402
from rest_framework.response import Response  # noqa: E402
from rest_framework.views import APIView  # noqa: E402
from stoopwatch_sentry.native_views import build_native_urlpatterns  # noqa: E402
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
        slug = getattr(getattr(host.group, "organization", None), "slug", None)
        self.matches = org in {"4512603652161536", slug} and issue == "12"
        customer_domain = request.META.get("HTTP_X_CUSTOMER_DOMAIN")
        if customer_domain:
            self.matches = self.matches and org == customer_domain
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


class OrganizationBoundary(APIView):
    authentication_classes = (SessionAuthentication,)

    def dispatch(self, request, *args, **kwargs):
        organization = kwargs.pop("organization_id_or_slug")
        self.matches = organization == "4512603652161536"
        kwargs["organization"] = SimpleNamespace(id=4512603652161536)
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.matches:
            raise NotFound()
        if not host.access:
            raise PermissionDenied("Organization access was revoked")


class HostBoundary:
    organization_endpoint = OrganizationBoundary
    organization_permission = GroupPermissionBoundary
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
        self.backend = {"ready": True, "enabled": True, "model_configured": True, "credentials_configured": True, "problems": []}
        self.native_run_matches = True
        self.run_write = True
        self.native_uuid = "11111111-1111-4111-8111-111111111111"

    def authorize(self, request, group, *, write=False, require_ai=True):
        if not self.ai or not self.read or (write and not self.run_write):
            raise PermissionDenied("Policy refused")
        self.calls.append(("authorize",))

    def authorize_organization_settings(self, request, organization, *, write=False):
        if not self.ai or not self.access:
            raise PermissionDenied("Organization access was revoked")

    def authorize_project(self, request, project):
        if not self.ai:
            raise PermissionDenied("AI features are disabled")

    def can_write_issue(self, request, group):
        return self.run_write

    def native_mirror_ready(self, group, run_id, run_uuid):
        self.calls.append(("native_mirror", group.id, run_id, run_uuid))
        return self.native_run_matches

    def native_state(self, request, group):
        self.calls.append(("native_state", group.id))
        return self.backend

    def native_dispatch(self, request, group, command):
        self.calls.append(("native_dispatch", group.id, command))
        return self.backend, 202

    def native_setup_details(self, request, group):
        return {"seerReposLinked": self.linked}

    def native_organization_setup_details(self, organization):
        return {"hasSupportedScmIntegration": self.linked}

    def authorize_native_run(self, request, group, run_id, *, write=False):
        if not self.native_run_matches:
            raise NotFound("Investigation belongs to another issue")
        if write and not self.run_write:
            raise PermissionDenied("Investigation write scope missing")
        return self.native_uuid

    def proxy_native(self, action, payload):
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
urlpatterns = [*build_native_urlpatterns(host), *build_urlpatterns(host), *build_repository_urlpatterns(host)]
API = "/api/0/organizations/4512603652161536/issues/12/stoopwatch/"
PAGE = "/api/0/organizations/4512603652161536/issues/12/autofix/setup/"
REPOSITORIES = "/api/0/projects/4512603652161536/4/stoopwatch/repositories/"


@pytest.fixture(autouse=True)
def reset_host():
    host.reset()


def browser():
    client = Client(enforce_csrf_checks=True)
    assert client.get(PAGE).status_code == 200
    return client, client.cookies["csrftoken"].value


def post(client, csrf, action, **data):
    accept = "text/markdown, application/json" if action == "brief" else "application/json"
    return client.post(API + action + "/", json.dumps(data), content_type="application/json",
                       HTTP_X_CSRFTOKEN=csrf, HTTP_ACCEPT=accept)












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
    assert host.calls[-1] == ("brief", {"run_id": 19, "sentry_run_id": host.native_uuid,
        "organization_id": 4512603652161536, "project_id": 4, "group_id": 12})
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
    monkeypatch.setattr(host, "proxy_native", lambda action, payload: ({"error": "conflict", "message": "No brief yet"}, 409))
    response = post(client, csrf, "brief", run_id=19)
    assert response.status_code == 409
    assert response.json()["message"] == "No brief yet"
    assert "Content-Disposition" not in response
    monkeypatch.setattr(host, "proxy_native", lambda action, payload: ({"content": {"secret": "private"}}, 200))
    response = post(client, csrf, "brief", run_id=19)
    assert response.status_code == 500
    assert response.json()["error"] == "operation_failed"
    assert b"private" not in response.content


@pytest.mark.parametrize("accept,status", [("text/markdown", 406), ("text/markdown, application/json", 200)])
def test_export_negotiation_runs_before_the_markdown_handler(accept, status):
    client, csrf = browser()
    host.calls.clear()
    content = "# Complete report\n\n## Evidence\n\nExact UTF-8: café.\n"
    host.backend = {"content": content}
    response = client.post(API + "brief/", '{"run_id":19}', content_type="application/json",
                           HTTP_X_CSRFTOKEN=csrf, HTTP_ACCEPT=accept)
    assert response.status_code == status
    if status == 200:
        assert response.content.decode() == content
        assert response["Content-Type"] == "text/markdown; charset=utf-8"
    else:
        assert response.json()["detail"] == "Could not satisfy the request Accept header."
        assert not host.calls






def test_native_setup_is_truthful_and_does_not_require_source_for_investigation():
    client, _ = browser()
    host.linked = False
    response = client.get(PAGE)
    assert response.status_code == 200
    data = response.json()
    assert data['integration']['ok'] and not data['seerReposLinked']
    assert data['stoopwatch']['repository_requirement'] == 'optional'
    assert data['stoopwatch']['ready']
    assert data['stoopwatch']['name'] == 'Hunch'
    assert data['stoopwatch']['settings_url'].endswith('/projects/4/settings/?popup=1')
    host.backend = {'ready': False, 'enabled': False, 'problems': [{'code': 'project_disabled', 'message': 'Enable Hunch for this project.'}]}
    data = client.get(PAGE).json()
    assert not data['stoopwatch']['ready'] and not data['integration']['ok']
    assert data['stoopwatch']['problems'][0]['code'] == 'project_disabled'
    assert data['billing']['hasAutofixQuota'] and not data['billing']['usesSentryCredits']
    assert data['billing']['managedBy'] == 'stoopwatch' and not data['billing']['hasScannerQuota']
    for field in ('access', 'ai', 'read'):
        setattr(host, field, False)
        assert client.get(PAGE).status_code == 403
        setattr(host, field, True)


def test_native_cancel_uses_real_run_binding_write_permissions_and_csrf():
    client, csrf = browser()
    payload = {'run_id': 19, 'request_id': str(uuid4()), 'expected_revision': 3}
    assert post(client, '', 'cancel', **payload).status_code == 403
    assert post(client, csrf, 'cancel', **payload, organization_id=99).status_code == 400
    assert post(client, csrf, 'cancel', **{**payload, 'expected_revision': True}).status_code == 400
    assert post(client, csrf, 'cancel', **payload).status_code == 200
    assert host.calls[-1] == ('update', {'organization_id': 4512603652161536, 'project_id': 4, 'group_id': 12,
        'run_id': 19, 'sentry_run_id': host.native_uuid,
        'payload': {'type': 'stop', 'request_id': payload['request_id'], 'expected_revision': 3}})
    host.run_write = False
    assert post(client, csrf, 'cancel', **payload).status_code == 403
    host.run_write = True
    host.native_run_matches = False
    assert post(client, csrf, 'cancel', **payload).status_code == 404
    assert post(client, csrf, 'brief', run_id=19).status_code == 404


def test_standalone_issue_ui_and_duplicate_workflow_api_are_removed():
    client, csrf = browser()
    for path in ['/stoopwatch/4512603652161536/12/', '/stoopwatch/assets/page.js', '/stoopwatch/assets/page.css']:
        assert client.get(path).status_code == 404
    for action in ('start', 'continue', 'state'):
        assert post(client, csrf, action, request_id=str(uuid4())).status_code == 404
    assert client.get('/stoopwatch/assets/settings.js').status_code == 200


def test_bridge_authorization_reports_current_write_scope_without_granting_it():
    client = Client()
    body, headers = signed_bridge({'operation': 'authorize'})
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).json()['can_write']
    host.run_write = False
    assert not client.post(API + 'bridge/', body, content_type='application/json', **headers).json()['can_write']
    body, headers = signed_bridge({'operation': 'authorize', 'write': True})
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).status_code == 403
    body, headers = signed_bridge({'operation': 'authorize', 'write': 'true'})
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).status_code == 400


def test_bridge_callback_barrier_checks_native_mirror_scope_and_identity():
    client = Client()
    run_uuid = str(uuid4())
    body, headers = signed_bridge({'operation': 'native_mirror', 'run_id': 19, 'run_uuid': run_uuid})
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).json() == {'ready': True}
    assert host.calls[-1] == ('native_mirror', 12, 19, run_uuid)
    host.native_run_matches = False
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).json() == {'ready': False}
    body, headers = signed_bridge({'operation': 'native_mirror', 'run_id': 19, 'run_uuid': 'bad'})
    assert client.post(API + 'bridge/', body, content_type='application/json', **headers).status_code == 400


def test_owned_hunch_tools_page_serves_current_csrf_without_shadowing_native_ui():
    client, csrf = browser()
    host.group.organization = SimpleNamespace(slug="fixture-org")
    page = "/stoopwatch/4512603652161536/issues/12/"
    response = client.get(page)
    assert response.status_code == 200
    html = response.content.decode()
    assert "Hunch" in html and '/stoopwatch/assets/hunch.js' in html
    assert "@@" not in html and '<script>alert("bad")</script>' not in html
    assert response["Cache-Control"] == "private, no-store"
    assert '/organizations/fixture-org/issues/12/' in html
    for asset in ("hunch.js", "hunch-model.js", "hunch.css", "launcher.js", "launcher-module.js", "launcher.css"):
        assert client.get("/stoopwatch/assets/" + asset).status_code == 200
    assert client.get("/stoopwatch/assets/native_dispatch.py").status_code == 404
    host.read = False
    assert client.get(page).status_code == 403


@pytest.mark.parametrize("asset", ["hunch.html", "settings.html"])
def test_owned_html_uses_existing_csp_nonce_and_escapes_it(asset):
    from django.test import RequestFactory
    from rest_framework.request import Request
    from stoopwatch_sentry.views import render_page

    request = RequestFactory().get("/")
    request.csp_nonce = 'native-nonce"unsafe'
    response = render_page(Request(request), asset, {})
    assert b'nonce="native-nonce&quot;unsafe"' in response.content
    assert b"@@NONCE@@" not in response.content


def test_native_start_and_read_are_shim_owned_with_current_access_and_csrf(monkeypatch):
    # Serializer semantics are exercised against actual pinned source in its oracle.
    monkeypatch.setattr("stoopwatch_sentry.native_views.command_body", lambda body: body)
    client, csrf = browser()
    endpoint = PAGE.removesuffix("setup/")
    host.backend = {"autofix": None}
    assert client.get(endpoint).json() == {"autofix": None}
    assert host.calls[-1] == ("native_state", 12)
    assert client.post(endpoint, '{}', content_type='application/json').status_code == 403
    response = client.post(endpoint, '{"step":"root_cause"}', content_type='application/json', HTTP_X_CSRFTOKEN=csrf)
    assert response.status_code == 202
    assert host.calls[-1] == ("native_dispatch", 12, {"step": "root_cause"})
    host.run_write = False
    assert client.post(endpoint, '{}', content_type='application/json', HTTP_X_CSRFTOKEN=csrf).status_code == 403
    assert client.get(endpoint).status_code == 200
    host.ai = False
    assert client.get(endpoint).status_code == 403



def test_native_issue_page_route_always_belongs_to_sentry():
    from django.test import override_settings
    from django.urls import re_path, resolve

    def native_page(request):
        return Response({"native": True})
    fallback = re_path(r"^organizations/[^/]+/issues/[0-9]+/autofix/$", native_page)
    page = "/organizations/4512603652161536/issues/12/autofix/"
    for enabled in (True, False):
        with override_settings(STOOPWATCH_ENABLED=enabled):
            patterns = (*build_urlpatterns(host), fallback)
            match = resolve(page, urlconf=patterns)
            assert match.func is native_page
            assert resolve(API + "bridge/", urlconf=patterns).url_name == "stoopwatch-bridge"


def test_native_organization_setup_and_onboarding_are_read_only_and_truthful():
    client, _ = browser()
    host.linked = False
    prefix = "/api/0/organizations/4512603652161536/seer/"
    setup = client.get(prefix + "setup-check/")
    assert setup.status_code == 200 and not setup.json()["billing"]["usesSentryCredits"]
    assert not setup.json()["billing"]["hasScannerQuota"]
    onboarding = client.get(prefix + "onboarding-check/")
    assert onboarding.status_code == 200
    assert not onboarding.json()["hasSupportedScmIntegration"]
    assert onboarding.json()["stoopwatch"]["repository_requirement"] == "optional"
    host.linked = True
    assert client.get(prefix + "onboarding-check/").json()["hasSupportedScmIntegration"]
    for flag in ("ai", "access"):
        setattr(host, flag, False)
        assert client.get(prefix + "setup-check/").status_code == 403
        assert client.get(prefix + "onboarding-check/").status_code == 403
        setattr(host, flag, True)


def test_native_repository_route_returns_only_inspected_read_only_context():
    client, _ = browser()
    path = PAGE.replace("setup/", "repos/")
    host.backend = {"autofix": None}
    assert client.get(path).json() == {"repos": []}
    host.backend = {"autofix": {"blocks": [], "stoopwatch": {"repositories": [
        {"repository_id": 90, "full_name": "group/subgroup/project", "external_id": "90", "provider": "gitlab",
         "integration_id": 15, "branch": "release", "commit": "a" * 40}]}}}
    response = client.get(path)
    assert response.status_code == 200
    [repo] = response.json()["repos"]
    assert repo["repo_name"] == "group/subgroup/project" and repo["owner"] == "group/subgroup"
    assert repo["has_read_access"] and not repo["has_write_access"]
    assert repo["stoopwatch"] == {"checked_out_branch": "release", "commit": "a" * 40, "access": "read_only"}
    host.read = False
    assert client.get(path).status_code == 403


def test_saved_tools_validate_native_uuid_and_customer_domain_links():
    import re

    host.group.organization = SimpleNamespace(slug="fixture-org")
    run = "c4f417fe-7a90-44d1-a36f-cd15342b0ab1"
    client = Client()
    url = "/stoopwatch/fixture-org/issues/12/"
    page = client.get(url + "?run=" + run, HTTP_X_CUSTOMER_DOMAIN="fixture-org")
    assert page.status_code == 200
    html = page.content.decode()
    assert f'data-selected-run="{run}"' in html
    api = re.search(r'data-api="([^"]+)"', html)[1]
    assert api == "/api/0/organizations/fixture-org/issues/12/autofix/"
    response = client.get(api + "setup/", HTTP_X_CUSTOMER_DOMAIN="fixture-org")
    assert response.status_code == 200
    assert response.json()["stoopwatch"]["settings_url"].startswith("/stoopwatch/fixture-org/")
    assert client.get(url + "?run=invalid", HTTP_X_CUSTOMER_DOMAIN="fixture-org").status_code == 400
    assert client.get(url.replace("fixture-org", "4512603652161536"), HTTP_X_CUSTOMER_DOMAIN="fixture-org").status_code == 404

"""Real Django/DRF settings requests, with explicit native Sentry boundaries."""

import json
from types import SimpleNamespace

import pytest
from test_shim import ViewerBoundary, signed_bridge

# Import the shared Django settings fixture before importing DRF views.
# isort: split
from django.test import Client, override_settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import BasePermission
from rest_framework.views import APIView
from stoopwatch_sentry.settings_views import build_settings_urlpatterns

ORG = 4512603652161536
PAGE = f"/stoopwatch/{ORG}/projects/4/settings/"
PROJECT = f"/api/0/projects/{ORG}/4/stoopwatch/settings/"
PROFILES = f"/api/0/organizations/{ORG}/stoopwatch/model-profiles/"
SETUP = f"/api/0/organizations/{ORG}/stoopwatch/model-setup/"
CATALOG = f"/api/0/organizations/{ORG}/stoopwatch/model-catalog/"
VALIDATE = PROFILES + "validate/"
TEST = PROFILES + "test/"
ORG_BRIDGE = f"/api/0/organizations/{ORG}/stoopwatch/settings/bridge/"


class ProjectPermission(BasePermission):
    scope_map = {"GET": ["project:read"], "POST": ["project:write"], "DELETE": ["project:write"]}

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, project):
        return host.read and ("project:read" in self.scope_map[request.method] or host.project_write)


class OrganizationPermission(ProjectPermission):
    scope_map = {"GET": ["org:read"], "POST": ["org:write"], "DELETE": ["org:admin"]}

    def has_object_permission(self, request, view, organization):
        return host.read and ("org:read" in self.scope_map[request.method] or host.organization_write)


class ProjectEndpoint(APIView):
    def dispatch(self, request, *args, **kwargs):
        organization = kwargs.pop("organization_id_or_slug")
        self.matches = organization in {str(ORG), host.organization.slug}
        customer_domain = request.META.get("HTTP_X_CUSTOMER_DOMAIN")
        if customer_domain:
            self.matches = self.matches and organization == customer_domain
        self.matches = kwargs.pop("project_id_or_slug") == "4" and self.matches
        kwargs["project"] = host.project
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.matches:
            raise NotFound()
        self.check_object_permissions(request, kwargs["project"])


class OrganizationEndpoint(APIView):
    def dispatch(self, request, *args, **kwargs):
        organization = kwargs.pop("organization_id_or_slug")
        self.matches = organization in {str(ORG), host.organization.slug}
        customer_domain = request.META.get("HTTP_X_CUSTOMER_DOMAIN")
        if customer_domain:
            self.matches = self.matches and organization == customer_domain
        kwargs["organization"] = host.organization
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.matches:
            raise NotFound()
        self.check_object_permissions(request, kwargs["organization"])


class Host:
    project_endpoint = ProjectEndpoint
    organization_endpoint = OrganizationEndpoint
    project_settings_permission = ProjectPermission
    organization_permission = OrganizationPermission
    session_authentication = SessionAuthentication
    viewer_authentication = ViewerBoundary
    decorate = staticmethod(lambda cls: cls)

    def reset(self):
        self.organization = SimpleNamespace(id=ORG, slug='org<script>')
        self.project = SimpleNamespace(id=4, slug='project<script>', organization=self.organization, organization_id=ORG)
        self.read = self.project_write = self.organization_write = self.ai = True
        self.calls = []
        self.timeouts = []
        self.backend = {"settings": {}, "profiles": [], "revision": 3}
        self.status = 200

    def authorize_project_settings(self, request, project, *, write=False):
        if not self.ai or not self.read or (write and not self.project_write):
            raise PermissionDenied("Project policy refused")

    def authorize_organization_settings(self, request, organization, *, write=False):
        if not self.ai or not self.read or (write and not self.organization_write):
            raise PermissionDenied("Organization policy refused")

    def can_edit_project(self, request, project):
        return self.project_write

    def can_manage_profiles(self, request):
        return self.organization_write

    def proxy_settings(self, action, payload, *, timeout=None):
        self.calls.append((action, payload))
        self.timeouts.append(timeout)
        return self.backend, self.status


host = Host()
host.reset()
urlpatterns = build_settings_urlpatterns(host)


@pytest.fixture(autouse=True)
def configured_routes():
    host.reset()
    with override_settings(ROOT_URLCONF=__name__):
        yield


def browser():
    client = Client(enforce_csrf_checks=True)
    response = client.get(PAGE)
    assert response.status_code == 200
    return client, client.cookies["csrftoken"].value


def mutate(client, token, route, data, method="post"):
    return getattr(client, method)(route, json.dumps(data), content_type="application/json", HTTP_X_CSRFTOKEN=token)


def test_settings_page_is_available_without_a_run_and_escapes_names():
    client, _ = browser()
    response = client.get(PAGE)
    assert b"project&lt;script&gt;" in response.content
    assert b"org&lt;script&gt;" in response.content
    assert b"project<script>" not in response.content
    assert b"settings.js" in response.content
    assert b'data-repositories="/api/0/projects/org%3Cscript%3E/4/stoopwatch/repositories/"' in response.content
    assert b'data-available-repositories="/api/0/organizations/org%3Cscript%3E/repos/"' in response.content
    assert response["Cache-Control"] == "private, no-store"
    assert client.get(PAGE, HTTP_X_ANONYMOUS="1").status_code == 403
    assert client.get(PAGE.replace("/4/", "/5/")).status_code == 404


@pytest.mark.parametrize("route,data,method", [
    (PROJECT, {"expected_revision": 3, "settings": {"enabled": True}}, "post"),
    (PROFILES, {"name": "team", "expected_revision": 0, "profile": {}, "credentials": {"api_key": "private-key"}}, "post"),
    (PROFILES, {"name": "team", "expected_revision": 1}, "delete"),
    (VALIDATE, {"name": "team", "expected_revision": 0, "profile": {}}, "post"),
    (TEST, {"name": "team", "expected_revision": 0, "confirm_billable": True, "timeout_seconds": 60}, "post"),
])
def test_every_browser_settings_write_requires_session_csrf(route, data, method):
    client, token = browser()
    assert mutate(client, "", route, data, method).status_code == 403
    assert host.calls == []
    assert mutate(client, token, route, data, method).status_code == 200
    assert "organization_id" in host.calls[-1][1]


def test_settings_scope_comes_from_sentry_route_and_browser_flags_are_not_trusted():
    client, token = browser()
    payload = {"settings": {"enabled": True}, "expected_revision": 3}
    for forged in ({"organization_id": 99}, {"project_id": 99}, {"can_edit_project": True}, {"principal": {}}):
        assert mutate(client, token, PROJECT, {**payload, **forged}).status_code == 400
    assert not host.calls
    assert mutate(client, token, PROJECT, payload).status_code == 200
    assert host.calls[-1] == ("project_save", {**payload, "organization_id": ORG, "project_id": 4})


def test_project_and_organization_privileges_are_independent_and_current():
    client, token = browser()
    host.organization_write = False
    read = client.get(PROJECT)
    assert read.json()["can_edit_project"] is True
    assert read.json()["can_manage_profiles"] is False
    assert mutate(client, token, PROJECT, {"expected_revision": 3, "settings": {}}).status_code == 200
    assert mutate(client, token, PROFILES, {"name": "team", "expected_revision": 0, "profile": {}}).status_code == 403
    host.project_write = False
    host.organization_write = True
    assert mutate(client, token, PROJECT, {"expected_revision": 3, "settings": {}}).status_code == 403
    assert mutate(client, token, PROFILES, {"name": "team", "expected_revision": 0, "profile": {}}).status_code == 200
    assert client.get(PROJECT).json()["can_edit_project"] is False
    host.ai = False
    assert client.get(PROJECT).status_code == 403
    assert client.get(PROFILES).status_code == 403


@pytest.mark.parametrize("route,ids", [(PROJECT + "bridge/", {"organization_id": ORG, "project_id": 4}),
                                      (ORG_BRIDGE, {"organization_id": ORG})])
def test_bridge_requires_service_signature_and_viewer_and_checks_current_requested_access(route, ids):
    client = Client(enforce_csrf_checks=True)
    host.project_write = host.organization_write = False
    body, headers = signed_bridge({"operation": "authorize", "write": False})
    assert client.post(route, body, content_type="application/json", **headers).json() == ids
    assert client.post(route, body + b" ", content_type="application/json", **headers).status_code == 403
    assert client.post(route, body, content_type="application/json", HTTP_AUTHORIZATION=headers["HTTP_AUTHORIZATION"]).status_code == 403
    write, write_headers = signed_bridge({"operation": "authorize", "write": True})
    assert client.post(route, write, content_type="application/json", **write_headers).status_code == 403
    host.read = False
    assert client.post(route, body, content_type="application/json", **headers).status_code == 403
    assert not host.calls


@pytest.mark.parametrize("data", [{"operation": "authorize", "write": "false"}, {"operation": "authorize"},
                                  {"operation": "authorize", "write": False, "organization_id": 99},
                                  {"operation": "profile_save", "write": True}])
def test_bridge_has_a_closed_authorization_only_contract(data):
    body, headers = signed_bridge(data)
    assert Client().post(ORG_BRIDGE, body, content_type="application/json", **headers).status_code == 400


def test_revision_conflicts_and_safe_failures_are_preserved_without_secret_logging(monkeypatch, caplog):
    client, token = browser()
    host.backend, host.status = {"error": "conflict", "message": "Settings changed"}, 409
    response = mutate(client, token, PROFILES, {"name": "team", "expected_revision": 3, "profile": {}})
    assert response.status_code == 409
    assert response.json() == host.backend
    assert response["Cache-Control"] == "private, no-store"
    def failure(*args):
        raise RuntimeError("private-key")
    monkeypatch.setattr(host, "proxy_settings", failure)
    response = mutate(client, token, PROFILES, {"name": "team", "expected_revision": 3, "profile": {}, "credentials": {"api_key": "private-key"}})
    assert response.status_code == 500
    assert b"private-key" not in response.content
    assert "private-key" not in caplog.text
    assert "shim_operation_failed" in caplog.text


def test_setup_catalog_and_diagnostics_bind_native_organization_and_permissions():
    client, token = browser()
    assert client.get(SETUP).status_code == 200
    assert host.calls[-1] == ("setup_read", {"organization_id": ORG})
    assert client.get(CATALOG, {"provider": "azure", "catalog_provider": "openai", "query": "model"}).status_code == 200
    assert host.calls[-1] == ("catalog_read", {"organization_id": ORG, "provider": "azure", "catalog_provider": "openai", "query": "model"})
    assert client.get(CATALOG, {"provider": "openai", "organization_id": "99"}).status_code == 400
    assert client.get(CATALOG).status_code == 400
    assert client.get(CATALOG, {"provider": "azure", "refresh": "true"}).status_code == 200
    assert host.calls[-1][1]["refresh"] is True
    assert client.get(CATALOG, {"provider": "azure", "refresh": "yes"}).status_code == 400
    assert client.get(SETUP.replace(str(ORG), "99")).status_code == 404
    host.organization_write = False
    for route in (VALIDATE, TEST):
        assert mutate(client, token, route, {"name": "team", "expected_revision": 3, "confirm_billable": True}).status_code == 403
    assert client.get(SETUP).status_code == 200
    host.ai = False
    assert client.get(SETUP).status_code == 403
    assert client.get(CATALOG, {"provider": "openai"}).status_code == 403


def test_probe_budget_has_transport_cleanup_margin_and_requires_explicit_consent():
    client, token = browser()
    body = {"name": "team", "expected_revision": 3, "confirm_billable": True, "timeout_seconds": 90, "max_iterations": 4}
    response = mutate(client, token, TEST, body)
    assert response.status_code == 200
    assert host.calls[-1] == ("profile_test", {**body, "organization_id": ORG})
    assert host.timeouts[-1] == 100
    for value in (0, -1, "90", True, float("inf")):
        assert mutate(client, token, TEST, {**body, "timeout_seconds": value}).status_code == 400
    for value in (False, "true", None):
        assert mutate(client, token, TEST, {**body, "confirm_billable": value}).status_code == 400
    assert mutate(client, token, TEST, {**body, "organization_id": 1}).status_code == 400
    assert mutate(client, token, TEST, {key: value for key, value in body.items() if key != "timeout_seconds"}).status_code == 400
    assert len(host.calls) == 1


def test_credentials_and_inline_diagnostics_pass_through_without_logging_or_scope_injection(caplog):
    client, token = browser()
    body = {"name": "team", "expected_revision": 3, "profile": {"provider": "bedrock"},
            "credentials": {"aws_access_key_id": "test-private-value", "aws_secret_access_key": "test-private-secret"},
            "clear_credentials": ["aws_session_token"]}
    for route, action in ((PROFILES, "profile_save"), (VALIDATE, "profile_validate")):
        assert mutate(client, token, route, body).status_code == 200
        assert host.calls[-1] == (action, {**body, "organization_id": ORG})
    host.backend = {"error": "invalid_request", "message": "Review provider settings", "field_errors": {"profile.model": "A model is required"}}
    host.status = 400
    response = mutate(client, token, VALIDATE, body)
    assert response.json() == host.backend
    assert response["Cache-Control"] == "private, no-store"
    assert "test-private" not in caplog.text


def test_page_substitutes_setup_endpoints_and_module_assets():
    client, _ = browser()
    page = client.get(PAGE).content.decode()
    for endpoint in (SETUP, CATALOG, VALIDATE, TEST):
        assert endpoint.replace(str(ORG), "org%3Cscript%3E") in page
    assert "@@" not in page
    assert 'type="module"' in page


@pytest.mark.parametrize("page", [
    f"/settings/{ORG}/projects/4/seer/", f"/settings/{ORG}/seer/projects/4/",
])
def test_native_project_settings_entry_uses_owned_page_and_native_authorization(page):
    client = Client()
    response = client.get(page)
    assert response.status_code == 200
    assert b'Give Hunch the right model' in response.content
    assert b'settings.js' in response.content
    assert client.get(page, HTTP_X_ANONYMOUS="1").status_code == 403
    assert client.get(page.replace('/4/', '/99/')).status_code == 404
    host.ai = False
    assert client.get(page).status_code == 403


def test_customer_domain_settings_follow_generated_slug_urls_with_native_identity():
    import re

    host.organization.slug = "fixture-org"
    client = Client()
    page = client.get("/stoopwatch/fixture-org/projects/4/settings/", HTTP_X_CUSTOMER_DOMAIN="fixture-org")
    assert page.status_code == 200
    html = page.content.decode()
    urls = dict(re.findall(r'data-(api|profiles|setup|catalog)="([^"]+)"', html))
    assert len(urls) == 4
    for name, url in urls.items():
        assert "/fixture-org/" in url and str(ORG) not in url
        response = client.get(url + ("?provider=openai" if name == "catalog" else ""), HTTP_X_CUSTOMER_DOMAIN="fixture-org")
        assert response.status_code == 200
        assert host.calls[-1][1]["organization_id"] == ORG
        assert client.get(url.replace("fixture-org", str(ORG)), HTTP_X_CUSTOMER_DOMAIN="fixture-org").status_code == 404

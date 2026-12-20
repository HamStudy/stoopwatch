"""Real Django hub requests with the existing explicit native access boundary."""

import pytest
from test_shim_settings import host

# Import the shared Django settings fixture before importing DRF routes.
# isort: split
from django.test import Client, override_settings
from stoopwatch_sentry.hub_views import build_hub_urlpatterns

ORG = 4512603652161536
urlpatterns = build_hub_urlpatterns(host)


@pytest.fixture(autouse=True)
def hub_routes():
    host.reset()
    with override_settings(ROOT_URLCONF=__name__):
        yield


@pytest.mark.parametrize("route", [
    f"/stoopwatch/{ORG}/", f"/organizations/{ORG}/seer/", f"/organizations/{ORG}/seer/automations/",
    f"/organizations/{ORG}/seer/automations/new/", f"/organizations/{ORG}/seer/automations/12/runs/",
    f"/settings/{ORG}/seer/", f"/settings/{ORG}/seer/onboarding/",
])
def test_native_and_owned_entries_render_truthful_hub_without_launching_work(route):
    response = Client().get(route, HTTP_ACCEPT="text/html")
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    page = response.content.decode()
    assert "Hunch by Stoopwatch" in page and "built-in <strong>Seer</strong> navigation" in page
    assert "does not run scheduled automations" in page
    assert "Opening this page does not start a model run" in page
    assert 'data-runs="/api/0/organizations/org%3Cscript%3E/seer/runs/"' in page
    assert 'data-issues="/api/0/organizations/org%3Cscript%3E/issues/"' in page
    assert 'data-projects="/api/0/organizations/org%3Cscript%3E/projects/"' in page
    assert 'data-organization="org&lt;script&gt;"' in page
    assert "@@" not in page and "org<script>" not in page
    assert host.calls == []


def test_hub_preserves_organization_session_and_ai_access_boundaries():
    client = Client()
    assert client.get(f"/stoopwatch/{ORG}/", HTTP_X_ANONYMOUS="1").status_code == 403
    assert client.get(f"/stoopwatch/{ORG + 1}/").status_code == 404
    host.read = False
    assert client.get(f"/stoopwatch/{ORG}/").status_code == 403
    host.read = True
    host.ai = False
    assert client.get(f"/organizations/{ORG}/seer/automations/").status_code == 403


def test_hub_has_no_mutation_endpoint_or_disabled_registration():
    response = Client().post(f"/stoopwatch/{ORG}/", {}, HTTP_ACCEPT="application/json")
    assert response.status_code == 405
    assert host.calls == []
    with override_settings(STOOPWATCH_ENABLED=False):
        assert build_hub_urlpatterns(host) == []


@pytest.mark.parametrize("route", [
    "configs/", "configs/12/", "runs/", "configs/12/unknown/",
])
@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete", "head", "options"])
def test_automation_apis_are_explicitly_unavailable_without_touching_workflow_state(route, method):
    client = Client()
    response = getattr(client, method)(f"/api/0/organizations/{ORG}/seer/workflows/{route}")
    assert response.status_code == 501
    assert response["Cache-Control"] == "private, no-store"
    if method != "head":
        assert response.json()["code"] == "unsupported_capability"
        assert "manual issue investigations" in response.json()["detail"]
    assert host.calls == []


def test_blocked_automation_routes_still_require_current_organization_access():
    client = Client()
    route = f"/api/0/organizations/{ORG}/seer/workflows/configs/"
    assert client.get(route, HTTP_X_ANONYMOUS="1").status_code == 403
    host.read = False
    assert client.get(route).status_code == 403
    host.read = True
    assert client.get(route.replace(str(ORG), str(ORG + 1))).status_code == 404

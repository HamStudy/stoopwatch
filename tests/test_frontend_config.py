"""Exercise scoped client configuration through real Django rendering and views.

The templates below are fixtures; stock Sentry template/asset checks live in the
installation oracle. Native request configuration is the explicit host boundary.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import django
import pytest
from django.conf import settings
from django.template import TemplateDoesNotExist
from django.test import RequestFactory, override_settings
from django.views import View
from stoopwatch_sentry.frontend_config import adapt_client_config
from stoopwatch_sentry.template_backend import StoopwatchDjangoTemplates


@pytest.fixture(autouse=True)
def enable_shim():
    if not settings.configured:
        settings.configure(
            SECRET_KEY="template-fixture", ALLOWED_HOSTS=["testserver"],
            INSTALLED_APPS=[], TEMPLATES=[],
        )
        django.setup()
    with override_settings(STOOPWATCH_ENABLED=True):
        yield


@pytest.fixture
def native_config():
    return {
        "isSelfHosted": True,
        "isOnPremise": True,
        "sentryMode": "SELF_HOSTED",
        "isAuthenticated": True,
        "customerDomain": None,
        "links": {"sentryUrl": "http://testserver/", "regionUrl": "http://testserver/"},
        "urlPrefix": "http://testserver",
        "user": {"id": "12", "isSuperuser": True},
        "features": ["existing-feature"],
        "needsUpgrade": False,
        "shouldShowBeaconConsentPrompt": False,
    }


@pytest.mark.parametrize("path", [
    "/organizations/example/issues/123/",
    "/organizations/example/issues/123/autofix/",
    "/organizations/example/issues/123/events/abc/",
    "/organizations/example/seer/",
    "/organizations/example/seer/investigations/",
])
def test_native_seer_browser_capability_preserves_server_and_other_config(path, native_config):
    original = json.loads(json.dumps(native_config))
    with override_settings(SENTRY_MODE="self-hosted-server-fixture", SENTRY_SELF_HOSTED=True):
        adapted = adapt_client_config(native_config, RequestFactory().get(path))
        assert settings.SENTRY_MODE == "self-hosted-server-fixture"
        assert settings.SENTRY_SELF_HOSTED is True
    assert native_config == original
    assert adapted["isSelfHosted"] is False
    assert adapted["stoopwatch"] == {
        "provider": "hunch", "actualIsSelfHosted": True, "nativeSeerScope": True,
    }
    assert {key: value for key, value in adapted.items() if key not in {"isSelfHosted", "stoopwatch"}} == {
        key: value for key, value in native_config.items() if key != "isSelfHosted"
    }
    assert adapted["links"] is native_config["links"]


@pytest.mark.parametrize("path", [
    "/", "/auth/login/", "/manage/", "/settings/example/early-features/",
    "/organizations/example/issues/", "/organizations/example/issues/new/",
    "/organizations/example/seer-other/", "/api/0/organizations/example/issues/123/",
    "/stoopwatch/example/123/", "/issues/123/", "/seer/investigations/",
])
def test_other_documents_keep_native_identity(path, native_config):
    assert adapt_client_config(native_config, RequestFactory().get(path)) is native_config


@pytest.mark.parametrize("changed", [
    {"isAuthenticated": False}, {"isSelfHosted": False}, {"sentryMode": "SAAS"},
    {"isAuthenticated": None}, {"sentryMode": None},
])
def test_anonymous_and_non_self_hosted_configs_are_untouched(changed, native_config):
    native_config.update(changed)
    assert adapt_client_config(native_config, RequestFactory().get(
        "/organizations/example/issues/123/autofix/"
    )) is native_config


def test_disabled_and_nonrequest_rendering_are_untouched(native_config):
    request = RequestFactory().get("/organizations/example/issues/123/")
    with override_settings(STOOPWATCH_ENABLED=False):
        assert adapt_client_config(native_config, request) is native_config
    assert adapt_client_config(native_config, None) is native_config
    assert adapt_client_config(None, request) is None


@pytest.mark.parametrize("pending", ["needsUpgrade", "shouldShowBeaconConsentPrompt"])
def test_superuser_mandatory_native_setup_keeps_native_browser_identity(pending, native_config):
    native_config[pending] = True
    assert adapt_client_config(native_config, RequestFactory().get(
        "/organizations/example/issues/123/"
    )) is native_config
    native_config["user"]["isSuperuser"] = False
    assert adapt_client_config(native_config, RequestFactory().get(
        "/organizations/example/issues/123/"
    ))["isSelfHosted"] is False


@pytest.mark.parametrize(("query", "adapted"), [
    ("stoopwatchDiagnostics=1&stoopwatchDiagnostics=0", False),
    ("stoopwatchDiagnostics=0&stoopwatchDiagnostics=1", True),
    ("stoopwatchDiagnostics=&stoopwatchDiagnostics=1", True),
    ("stoopwatchDiagnostics&stoopwatchDiagnostics=1", True),
])
@pytest.mark.parametrize("json_bootstrap", [False, True])
def test_duplicate_diagnostics_parameters_match_browser_first_value(query, adapted, json_bootstrap, native_config):
    document = "/organizations/example/issues/123/?" + query
    request = (RequestFactory().get("/api/client-config/", HTTP_REFERER="http://testserver" + document)
               if json_bootstrap else RequestFactory().get(document))
    assert (adapt_client_config(native_config, request) is not native_config) is adapted


@pytest.mark.parametrize("path", ["/issues/123/autofix/", "/seer/investigations/"])
def test_customer_domain_routes_use_native_bootstrap_organization_identity(path, native_config):
    native_config["customerDomain"] = {"subdomain": "example"}
    adapted = adapt_client_config(native_config, RequestFactory().get(path))
    assert adapted["isSelfHosted"] is False
    assert adapted["sentryMode"] == "SELF_HOSTED"
    assert adapted["customerDomain"] == native_config["customerDomain"]


@pytest.mark.parametrize("referer", [
    "http://testserver/organizations/example/issues/123/autofix/",
    "http://testserver/organizations/example/seer/investigations/?query=x",
])
def test_json_bootstrap_uses_same_origin_document_scope(referer, native_config):
    request = RequestFactory().get("/api/client-config/", HTTP_REFERER=referer)
    assert adapt_client_config(native_config, request)["isSelfHosted"] is False


@pytest.mark.parametrize("referer", [
    "", "/organizations/example/issues/123/",
    "https://testserver/organizations/example/issues/123/",
    "http://other.example/organizations/example/issues/123/",
    "http://testserver.attacker.example/organizations/example/issues/123/",
    "http://testserver/organizations/example/issues/",
    "http://testserver/settings/example/early-features/",
    "http://[invalid/organizations/example/issues/123/",
])
def test_missing_foreign_and_unrelated_referrers_do_not_expand_scope(referer, native_config):
    request = RequestFactory().get("/api/client-config/", HTTP_REFERER=referer)
    assert adapt_client_config(native_config, request) is native_config


def test_json_bootstrap_under_deployment_path_prefix(native_config):
    request = RequestFactory().get(
        "/api/client-config/", SCRIPT_NAME="/sentry",
        HTTP_REFERER="http://testserver/sentry/organizations/example/issues/123/",
    )
    assert adapt_client_config(native_config, request)["isSelfHosted"] is False


def template_backend():
    return StoopwatchDjangoTemplates({
        "NAME": "django", "DIRS": [], "APP_DIRS": False,
        "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", {
            "layout.html": "{% block body %}{% endblock %}|{{ request.path }}|{{ csrf_token }}",
            "page.html": '{% extends "layout.html" %}{% block body %}'
                         '{{ react_config.isSelfHosted }}|{{ react_config.sentryMode }}|'
                         '{% include "included.html" %}{% endblock %}',
            "included.html": "{{ label }}|{{ react_config.stoopwatch.provider }}",
        })], "context_processors": ["django.template.context_processors.request"]},
    })


def test_backend_renders_inheritance_includes_request_and_csrf_without_context_mutation(native_config):
    engine = template_backend()
    request = RequestFactory().get("/organizations/example/issues/123/")
    context = {"react_config": native_config, "label": "<label>"}
    rendered = engine.get_template("page.html").render(context, request)
    assert rendered.startswith("False|SELF_HOSTED|&lt;label&gt;|hunch|/organizations/example/issues/123/|")
    assert len(rendered.rsplit("|", 1)[1]) == 64
    assert context == {"react_config": native_config, "label": "<label>"}
    assert context["react_config"]["isSelfHosted"] is True
    assert "stoopwatch" not in context["react_config"]
    assert engine.name == "django"
    assert engine.get_template("page.html").origin.name == "page.html"
    assert engine.get_template("page.html").backend is engine


def test_backend_keeps_non_seer_and_non_config_rendering_native(native_config):
    engine = template_backend()
    template = engine.from_string("{{ react_config.isSelfHosted }}|{{ label }}")
    assert template.render({"react_config": native_config, "label": "unchanged"},
                           RequestFactory().get("/settings/example/")) == "True|unchanged"
    assert engine.from_string("{{ label }}").render({"label": "<unchanged>"}) == "&lt;unchanged&gt;"
    assert engine.from_string("literal").render() == "literal"
    with pytest.raises(TemplateDoesNotExist) as caught:
        engine.get_template("missing.html")
    assert caught.value.backend is engine


def test_json_endpoint_keeps_native_view_boundary_and_matches_template_config(monkeypatch, native_config):
    """Use Django dispatch with explicit native Sentry imports at the boundary."""
    decorators = []
    modules = {
        "sentry.utils": {"json": json},
        "sentry.web.api": {"ClientConfigView": View},
        "sentry.web.client_config": {"get_client_config": lambda request: native_config},
        "sentry.web.frontend.base": {"all_silo_view": lambda cls: decorators.append(cls) or cls},
    }
    for name, attrs in modules.items():
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).parents[1] / "shim/src/stoopwatch_sentry/client_config.py"
    spec = importlib.util.spec_from_file_location("stoopwatch_sentry._client_config_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    view_class = module.StoopwatchClientConfigView
    assert issubclass(view_class, View)
    assert decorators == [view_class]
    request = RequestFactory().get(
        "/api/client-config/", HTTP_REFERER="http://testserver/organizations/example/issues/123/",
    )
    response = view_class.as_view()(request)
    assert response.status_code == 200
    assert response["Content-Type"] == "application/json"
    assert response["Vary"] == "Referer"
    assert json.loads(response.content) == adapt_client_config(native_config, request)
    assert native_config["isSelfHosted"] is True

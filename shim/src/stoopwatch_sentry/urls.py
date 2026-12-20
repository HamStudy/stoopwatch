"""Compose native Seer workflow with Hunch setup, configuration and SCM bridges."""

from django.conf import settings
from django.urls import include, path
from sentry.conf.urls import handler500

from .client_config import StoopwatchClientConfigView
from .host import SentryHost
from .hub_views import build_hub_urlpatterns
from .native_settings import build_native_settings_urlpatterns
from .native_summary import build_summary_urlpatterns
from .native_views import build_native_urlpatterns
from .settings_views import build_settings_urlpatterns
from .views import build_repository_urlpatterns, build_urlpatterns

host = SentryHost()
native_patterns = [
    path("api/client-config/", StoopwatchClientConfigView.as_view()),
    path("api/client-config", StoopwatchClientConfigView.as_view()),
    *build_native_urlpatterns(host),
    *build_summary_urlpatterns(host),
    *build_native_settings_urlpatterns(host),
] if getattr(settings, "STOOPWATCH_ENABLED", False) else []
urlpatterns = [*native_patterns, *build_urlpatterns(host), *build_repository_urlpatterns(host), *build_settings_urlpatterns(host),
               *build_hub_urlpatterns(host),
               path("", include("sentry.conf.urls"))]
__all__ = ("urlpatterns", "handler500")

"""Compose native Seer workflow with Hunch setup, configuration and SCM bridges."""

from django.conf import settings
from django.urls import include, path
from sentry.conf.urls import handler500

from .host import SentryHost
from .native_views import build_native_urlpatterns
from .settings_views import build_settings_urlpatterns
from .views import build_repository_urlpatterns, build_urlpatterns

host = SentryHost()
native_patterns = build_native_urlpatterns(host) if getattr(settings, "STOOPWATCH_ENABLED", False) else []
urlpatterns = [*native_patterns, *build_urlpatterns(host), *build_repository_urlpatterns(host), *build_settings_urlpatterns(host),
               path("", include("sentry.conf.urls"))]
__all__ = ("urlpatterns", "handler500")

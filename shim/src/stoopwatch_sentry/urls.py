"""Deployment-selected root URLconf; leaves native Sentry source untouched."""

from django.urls import include, path
from sentry.conf.urls import handler500

from .host import SentryHost
from .settings_views import build_settings_urlpatterns
from .views import build_repository_urlpatterns, build_urlpatterns

host = SentryHost()
urlpatterns = [*build_urlpatterns(host), *build_repository_urlpatterns(host), *build_settings_urlpatterns(host),
               path("", include("sentry.conf.urls"))]
__all__ = ("urlpatterns", "handler500")

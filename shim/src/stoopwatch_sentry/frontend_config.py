"""Browser capabilities for native Seer surfaces; server identity is unchanged.

Sentry 26.11 gates its native Seer tab on the legacy ``isSelfHosted`` browser
flag, independently of the feature flags. Only authenticated issue and Seer
documents receive that compatibility value. The deployment mode, origins,
authentication and every other client-config field remain the native values.
"""

import re
from collections.abc import Mapping
from urllib.parse import parse_qs, urlsplit

from django.conf import settings

_ISSUE_PATH = re.compile(r"^/organizations/[^/]+/issues/[0-9]+(?:/.*)?$")
_SEER_PATH = re.compile(r"^/organizations/[^/]+/seer(?:/.*)?$")
_CLIENT_CONFIG_PATHS = frozenset({"/api/client-config", "/api/client-config/"})


def is_native_seer_path(path, customer_domain=None):
    """Identify the two native Seer surfaces, including their child routes."""
    if isinstance(customer_domain, Mapping) and isinstance(customer_domain.get("subdomain"), str) and customer_domain["subdomain"]:
        if re.match(r"^/(?:issues|seer)(?:/|$)", path):
            path = "/organizations/" + customer_domain["subdomain"] + path
    return bool(_ISSUE_PATH.fullmatch(path) or _SEER_PATH.fullmatch(path))


def _document_path(request):
    path = request.path_info
    if path not in _CLIENT_CONFIG_PATHS:
        return path

    # The native standalone-SPA bootstrap fetches this endpoint. Keep it in the
    # same scope as its referring document; absent or foreign referrers cannot
    # opt an unrelated page into the scoped browser capability.
    try:
        referer = urlsplit(request.headers.get("Referer", ""))
        origin = urlsplit(request.build_absolute_uri("/"))
        if (referer.scheme, referer.netloc) != (origin.scheme, origin.netloc):
            return ""
    except ValueError:
        return ""
    path = referer.path
    prefix = request.META.get("SCRIPT_NAME", "").rstrip("/")
    if prefix:
        if not path.startswith(prefix + "/"):
            return ""
        path = path[len(prefix):]
    return path


def adapt_client_config(config, request):
    """Return a copy only when an authenticated native Seer surface needs it.

    Callers must preserve the stock request/view permission boundaries. This
    browser flag enables presentation, not server access or authorization.
    """
    diagnostics = False
    if request is not None:
        try:
            raw_query = (urlsplit(request.headers.get("Referer", "")).query
                         if request.path_info in _CLIENT_CONFIG_PATHS else request.META.get("QUERY_STRING", ""))
            # Match URLSearchParams.get in the browser, including duplicates and
            # a first blank value, so scope navigation cannot enter a reload loop.
            diagnostics = parse_qs(raw_query, keep_blank_values=True).get("stoopwatchDiagnostics", [""])[0] == "1"
        except ValueError:
            pass  # _document_path rejects malformed referrers below.
    user = config.get("user") if isinstance(config, Mapping) else None
    native_setup_pending = isinstance(user, Mapping) and user.get("isSuperuser") and (
        config.get("needsUpgrade") or config.get("shouldShowBeaconConsentPrompt")
    )
    if (
        request is None
        or diagnostics
        or native_setup_pending
        or not getattr(settings, "STOOPWATCH_ENABLED", False)
        or not isinstance(config, Mapping)
        or config.get("isSelfHosted") is not True
        or config.get("sentryMode") != "SELF_HOSTED"
        or config.get("isAuthenticated") is not True
        or not is_native_seer_path(_document_path(request), config.get("customerDomain"))
    ):
        return config
    return {
        **config,
        "isSelfHosted": False,
        "stoopwatch": {"provider": "hunch", "actualIsSelfHosted": True, "nativeSeerScope": True},
    }

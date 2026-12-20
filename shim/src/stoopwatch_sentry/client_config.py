"""Native client-config endpoint with the same scoped presentation adapter."""

from django.http import HttpResponse
from django.utils.cache import patch_vary_headers
from sentry.utils import json
from sentry.web.api import ClientConfigView
from sentry.web.client_config import get_client_config
from sentry.web.frontend.base import all_silo_view

from .frontend_config import adapt_client_config


@all_silo_view
class StoopwatchClientConfigView(ClientConfigView):
    def get(self, request):
        config = adapt_client_config(get_client_config(request), request)
        response = HttpResponse(json.dumps(config), content_type="application/json")
        patch_vary_headers(response, ["Referer"])
        return response

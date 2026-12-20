"""Run a browser export request through the real shim and Django/DRF stack.

Only Sentry identity/model access and the stored report use fixture boundaries.
The browser's actual method, body, headers and CSRF cookie are preserved.
"""

import json
import sys

from django.test import Client, override_settings
from test_shim import API, host


def respond(request):
    host.reset()
    host.backend = {"content": request["report"]}
    client = Client(enforce_csrf_checks=True)
    headers = request["headers"]
    client.cookies.load(headers.get("cookie", ""))
    extra = {"HTTP_" + key.upper().replace("-", "_"): value for key, value in headers.items()
             if key not in {"content-type", "content-length", "cookie"}}
    with override_settings(ALLOWED_HOSTS=["testserver", "127.0.0.1"]):
        response = client.generic(request["method"], API + "brief/", data=request["body"],
            content_type=headers.get("content-type", "application/octet-stream"), **extra)
    return {"status": response.status_code, "headers": dict(response.items()),
            "body": response.content.decode(),
            "exports": sum(call[0] == "brief" for call in host.calls)}


if __name__ == "__main__":
    print(json.dumps(respond(json.load(sys.stdin))))

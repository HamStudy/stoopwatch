"""Local browser fixture for the real Hunch assets; all API evidence is synthetic.

No provider, Sentry, PostgreSQL, container or cluster is contacted. This checks
the owned popup, not the stock Sentry integration; stock UI acceptance is a
separate test. Run explicitly, then stop with Ctrl-C.
"""

import argparse
import copy
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ASSETS = Path(__file__).resolve().parents[1] / "shim/src/stoopwatch_sentry"
API = "/api/0/organizations/fixture/issues/71/autofix/"
EXTRAS = "/api/0/organizations/fixture/issues/71/stoopwatch/"
REPORT = {
    "status": "ready", "title": "Map payment declines to the expected result",
    "summary": "A declined validation transaction surfaces as an internal error instead of the expected payment-declined result.",
    "problem": "The resolver handles duplicate profiles and timeouts, but does not translate payment declines.",
    "impact": "Customers receive an unhelpful error. The number of affected customers has not been established.",
    "observed_behavior": "A declined validation response is wrapped in AuthNetRequestFailedError and reaches GraphQL as an internal error.",
    "expected_behavior": "Expected payment declines should produce the existing customer-facing PaymentDeclinedError result.",
    "diagnosis": "The service converts the non-OK gateway result to a generic request error, and the resolver does not map that error to a decline.",
    "confidence": "likely", "diagnosis_evidence_ids": ["E1"],
    "evidence": [{"id": "E1", "source": "repository:checkout/src/payments.ts:125-148", "observation": "The resolver catch block handles two error classes; payment decline handling is absent."}],
    "alternatives": ["Confirm whether a gateway authentication failure can share the same outer error class."],
    "proposed_fix": ["Distinguish expected validation declines from provider or credential failures.", "Map only the confirmed decline case to PaymentDeclinedError.", "Add a regression test for the declined validation response."],
    "affected_paths": ["src/payments.ts"],
    "reproduction_steps": ["Submit a test payment profile with the provider's documented decline fixture."],
    "verification_commands": ["npm test -- payments"],
    "acceptance_criteria": ["Expected declines show a customer-facing error.", "Unexpected provider failures remain visible in Sentry."],
    "unknowns": ["The exact provider failure classification needs confirmation against its documented response codes."],
}


class Fixture:
    def __init__(self, initial):
        self.initial = initial
        self.run_id = 18
        self.state = None
        self.reads = 0
        self.requests = []
        if initial != "empty":
            self.start("investigate")
            self.complete()
            if initial == "failed":
                self.state.update(status="failed", current_stage="refine", error={"kind": "provider_error", "message": "The model provider rejected the refinement request."})

    def start(self, stage):
        if stage == "investigate":
            self.run_id += 1
        previous = self.state if stage == "refine" else None
        self.state = {"run_id": self.run_id, "revision": (previous or {}).get("revision", 0) + 1,
            "status": "queued", "current_stage": stage, "owner_user_id": 7,
            "brief_available": bool(previous), "can_cancel": True, "can_refine": False,
            "delivery_pending": False, "error": None, "report": (previous or {}).get("report")}
        self.reads = 0

    def complete(self):
        self.state.update(status="completed", revision=self.state["revision"] + 1,
            can_cancel=False, can_refine=True, brief_available=True, report=copy.deepcopy(REPORT))

    def native(self):
        if self.state and self.state["status"] in {"queued", "running"}:
            self.reads += 1
            self.state["status"] = "running"
            if self.reads >= 3:
                self.complete()
        if not self.state:
            return {"autofix": None}
        value = copy.deepcopy(self.state)
        if self.initial == "readonly":
            value.update(can_cancel=False, can_refine=False)
        return {"autofix": {"run_id": self.run_id, "sentry_run_id": f"fixture-{self.run_id}",
            "blocks": [{"artifacts": [{"key": "hunch", "data": value}]}]}}


def handler_for(fixture):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, value, status=200, content_type="application/json"):
            content = json.dumps(value).encode() if content_type == "application/json" else value
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path.startswith("/stoopwatch/assets/"):
                name = path.rsplit("/", 1)[-1]
                if name in {"launcher.js", "launcher-module.js", "launcher.css", "hunch.js", "hunch-model.js", "hunch.css", "theme.js", "theme.css", "markdown.js", "vendor-marked.js", "vendor-dompurify.js"}:
                    return self.respond((ASSETS / name).read_bytes(), content_type="text/css" if name.endswith(".css") else "application/javascript")
            if path == API + "setup/":
                return self.respond({"stoopwatch": {"ready": fixture.initial != "unconfigured",
                    "can_write": fixture.initial != "readonly", "settings_url": "/fixture-settings/",
                    "problems": [{"code": "configuration", "message": "Choose a model profile in Hunch settings."}] if fixture.initial == "unconfigured" else []}})
            if path == API:
                return self.respond(fixture.native())
            if path == "/fixture-requests/":
                return self.respond(fixture.requests)
            if path == "/fixture-settings/":
                return self.respond(b'''<!doctype html><title>Synthetic settings popup</title><h1>Settings popup fixture</h1><p>The actual model configuration UI has a separate browser fixture.</p><button onclick="window.opener.postMessage({type:'stoopwatch:configuration-saved'},location.origin);window.close()">Save fixture configuration</button>''', content_type="text/html")
            if path == "/organizations/fixture/issues/71/autofix/":
                content = (ASSETS / "hunch.html").read_text()
                values = {"API": API, "EXTRAS": EXTRAS, "CSRF": "fixture-csrf", "NONCE": "fixture-nonce", "USER_ID": 7, "SELECTED_RUN": "",
                    "ISSUE": "CHECKOUT-71 · Payment profile validation", "ISSUE_URL": "/organizations/fixture/issues/71/"}
                for key, value in values.items():
                    content = content.replace(f"@@{key}@@", html.escape(str(value), quote=True))
                return self.respond(content.encode(), content_type="text/html")
            if path == "/organizations/fixture/issues/71/":
                return self.respond(b'''<!doctype html><title>Owned launcher fixture</title><main><h1>Synthetic issue page</h1><p>This is a local fixture, not the native Sentry app.</p></main><script>window.__initialData={isAuthenticated:true,sentryMode:"SELF_HOSTED",stoopwatch:{nativeSeerScope:true}};</script><script src="/stoopwatch/assets/launcher.js"></script>''', content_type="text/html")
            return self.respond({"error": "not_found"}, 404)

        def do_POST(self):
            if self.headers.get("X-CSRFToken") != "fixture-csrf":
                return self.respond({"detail": "Missing fixture CSRF"}, 403)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            path = urlsplit(self.path).path
            fixture.requests.append({"path": path, "body": body})
            if path == API:
                fixture.start("refine" if body["step"] == "solution" else "investigate")
                return self.respond({"run_id": fixture.run_id, "sentry_run_id": f"fixture-{fixture.run_id}"}, 202)
            if path == EXTRAS + "cancel/":
                fixture.state.update(status="cancelled", can_cancel=False)
                return self.respond({"status": "cancelled"})
            if path == EXTRAS + "brief/":
                return self.respond(("# Hunch fixture brief\n\n" + REPORT["summary"] + "\n").encode(), content_type="text/markdown; charset=utf-8")
            return self.respond({"error": "not_found"}, 404)

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--initial", choices=["empty", "completed", "failed", "readonly", "unconfigured"], default="empty")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(Fixture(args.initial)))
    print(f"Local synthetic Hunch UI fixture: http://127.0.0.1:{args.port}/organizations/fixture/issues/71/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

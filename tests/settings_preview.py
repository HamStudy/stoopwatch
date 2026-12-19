"""Local-only browser fixture for the real settings assets.

This is NOT an application server: authentication, catalog and probe responses are
synthetic. It never contacts a provider, Sentry or PostgreSQL and never stores a
credential value. Run explicitly for UI review; stop with Ctrl-C afterward.
"""

import argparse
import copy
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from stoopwatch.providers import provider_catalog

ASSETS = Path(__file__).resolve().parents[1] / "shim/src/stoopwatch_sentry"


def profile(name, provider, model, source="database"):
    return {"name": name, "source": source, "revision": 1 if source == "database" else 0,
            "credential_fields": ["api_key"], "profile": {
                "provider": provider, "model": model, "base_url": "https://api.example.invalid/v1",
                "auth_mode": "api_key", "provider_options": {}, "api_mode": "chat",
                "catalog_provider": None, "catalog_model": None,
                "context_window": 128000, "output_limit": 16384, "max_output_tokens": None,
                "max_iterations": None, "timeout_seconds": None, "output_validation_retries": 2,
                "settings": {}, "sdk_profile": {}}}


class Fixture:
    def __init__(self, readonly=False, unconfigured=False):
        self.readonly = readonly
        self.providers = provider_catalog()
        self.repositories = [{"id": "90", "name": "HamStudy/checkout", "provider": {"name": "GitLab"}},
                             {"id": "91", "name": "HamStudy/shared-library", "provider": {"name": "GitLab"}},
                             {"id": "92", "name": "HamStudy/sentry-test", "provider": {"name": "GitLab"}}]
        self.linked_repositories = [{"repositoryId": "90", "name": "HamStudy/checkout", "provider": "integrations:gitlab", "branchName": "main"}]
        self.profiles = [profile("team-investigator", "anthropic", "claude-sonnet-4-5"),
                         profile("deployment-default", "openai", "gpt-5.2", "deployment")]
        self.project = {"revision": 1, "source": "database", "encryption_available": True,
            "can_edit_project": not readonly, "can_manage_profiles": not readonly,
            "settings": {"enabled": True, "profile": "team-investigator", "stage_profiles": {},
                "instructions": "Explain the evidence and include practical verification steps.",
                "use_linked_repositories": True, "repositories": [], "mcp_servers": []},
            "mcp_servers": [{"name": "documentation", "read_only": True,
                             "stages": ["investigate", "refine"], "tools": ["search", "read"]}]}
        if unconfigured:
            self.project.update(revision=0, source="unconfigured")
            self.project["settings"].update(enabled=False, profile=None)

    def project_response(self):
        return {**copy.deepcopy(self.project), "profiles": copy.deepcopy(self.profiles)}

    def catalog(self, provider, query):
        descriptor = next((item for item in self.providers if item["id"] == provider), {})
        sources = descriptor.get("catalog_ids", []) or [provider]
        source = sources[0]
        ids = {"openai": ["gpt-5.2", "gpt-5-mini"], "anthropic": ["claude-sonnet-4-5", "claude-haiku-4-5"],
               "zai": ["glm-5.3-flash"], "zai-coding-plan": ["glm-5.3-flash"],
               "google": ["gemini-3-pro-preview"], "google-gla": ["gemini-3-pro-preview"]}.get(
                   provider, ["fixture-tool-model", "fixture-reasoning-model"])
        models = [{"id": name, "name": name, "catalog_provider": source, "catalog_model": name,
                   "context_window": 128000, "output_limit": 16384, "tool_call": True,
                   "reasoning": "reasoning" in name, "input_modalities": ["text"], "output_modalities": ["text"],
                   "cost": {"input": 1, "output": 3}} for name in ids]
        return {"models": [item for item in models if query.casefold() in item["name"].casefold()],
                "catalog_providers": [{"id": source, "name": source}], "source": "local-browser-fixture",
                "available": True}

    def validate(self, body):
        saved = next((item for item in self.profiles if item["name"] == body.get("name")), None)
        options = body.get("profile") or (saved or {}).get("profile", {})
        fields = {}
        if not options.get("model"):
            fields["profile.model"] = "Choose a model or enter a custom model ID."
        credentials = {name for name, value in body.get("credentials", {}).items() if value}
        if saved and all(saved["profile"].get(key) == options.get(key) for key in ("provider", "auth_mode")):
            credentials.update(saved["credential_fields"])
        credentials.difference_update(body.get("clear_credentials", []))
        if options.get("auth_mode", "api_key") == "api_key" and "api_key" not in credentials:
            fields["credentials.api_key"] = "Enter the provider API key."
        if fields:
            return 400, {"error": "invalid_request", "message": "Review the highlighted fields.", "field_errors": fields}
        return 200, {"status": "valid", "credential_fields": sorted(credentials), "capabilities": {
            "model": options["model"], "provider": options.get("provider"),
            "catalog_provider": options.get("catalog_provider"),
            "catalog_model": options.get("catalog_model") or options["model"], "tool_call": True,
            "context_window": options.get("context_window") or 128000,
            "output_limit": options.get("output_limit") or 16384,
            "max_output_tokens": options.get("max_output_tokens") or 16384,
            "source": "local-browser-fixture"}}


def handler_for(fixture):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # Never print form bodies or credential fields.

        def respond(self, status, value, content_type="application/json", headers=None):
            content = b"" if status == 204 else json.dumps(value).encode() if content_type == "application/json" else value
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            route = urlsplit(self.path)
            if route.path == "/favicon.ico":
                return self.respond(204, b"", "image/x-icon")
            if route.path == "/issue-fixture/":
                content = b'''<!doctype html><html lang="en"><title>Synthetic issue</title>
                <h1>Issue context stays here</h1><button id="open-settings">Configure Hunch</button>
                <script>window.savedNotifications=[];
                document.getElementById('open-settings').onclick=()=>{window.settingsPopup=window.open('/?popup=1','hunch-settings','width=1200,height=900');};
                window.addEventListener('message',event=>{if(event.origin===location.origin&&event.source===window.settingsPopup&&event.data.type==='stoopwatch:configuration-saved')window.savedNotifications.push(event.data);});
                </script></html>'''
                return self.respond(200, content, "text/html; charset=utf-8")
            if route.path == "/":
                content = (ASSETS / "settings.html").read_text()
                replacements = {"API": "/api/project/", "PROFILES": "/api/profiles/", "SETUP": "/api/setup/",
                    "CATALOG": "/api/catalog/", "VALIDATE": "/api/validate/", "TEST": "/api/test/",
                    "REPOSITORIES": "/api/repositories/", "AVAILABLE_REPOSITORIES": "/api/organization-repositories/",
                    "PROJECT": "checkout-service", "ORGANIZATION": "Local UI fixture", "CSRF": "fixture-csrf"}
                for key, value in replacements.items():
                    content = content.replace(f"@@{key}@@", value)
                return self.respond(200, content.encode(), "text/html; charset=utf-8")
            if route.path.startswith("/stoopwatch/assets/"):
                name = route.path.removeprefix("/stoopwatch/assets/")
                asset = ASSETS / name
                if "/" not in name and asset.is_file() and asset.suffix in {".js", ".css"}:
                    return self.respond(200, asset.read_bytes(), "text/javascript" if asset.suffix == ".js" else "text/css")
            if route.path == "/api/setup/":
                return self.respond(200, {"providers": fixture.providers,
                    "probe_defaults": {"timeout_seconds": 60, "max_iterations": 3}, "encryption_available": True})
            if route.path == "/api/catalog/":
                query = parse_qs(route.query)
                return self.respond(200, fixture.catalog(query.get("provider", ["openai"])[0], query.get("query", [""])[0]))
            if route.path == "/api/project/":
                return self.respond(200, fixture.project_response())
            if route.path == "/api/repositories/":
                return self.respond(200, fixture.linked_repositories)
            if route.path == "/api/organization-repositories/":
                if parse_qs(route.query).get("cursor") == ["second"]:
                    return self.respond(200, fixture.repositories[1:])
                return self.respond(200, fixture.repositories[:1], headers={
                    "Link": '</api/organization-repositories/?cursor=second>; rel="next"; results="true"'})
            if route.path == "/api/profiles/":
                return self.respond(200, {"profiles": fixture.profiles, "encryption_available": True})
            self.respond(404, {"error": "not_found", "message": "Unknown fixture route"})

        def mutation(self):
            if fixture.readonly:
                return self.respond(403, {"error": "forbidden", "message": "This fixture is read-only"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            route = urlsplit(self.path).path
            if route.startswith("/api/repositories/"):
                if self.command == "POST":
                    for item in body["repos"]:
                        repo = next(value for value in fixture.repositories if value["id"] == item["repositoryId"])
                        if not any(value["repositoryId"] == repo["id"] for value in fixture.linked_repositories):
                            fixture.linked_repositories.append({"repositoryId": repo["id"], "name": repo["name"], "provider": "integrations:gitlab", "branchName": "main"})
                else:
                    identifier = route.removeprefix("/api/repositories/").rstrip("/")
                    fixture.linked_repositories = [repo for repo in fixture.linked_repositories if repo["repositoryId"] != identifier]
                return self.respond(204, b"", "application/json")
            if route == "/api/project/":
                if body["expected_revision"] != fixture.project["revision"]:
                    return self.respond(409, {"error": "conflict", "message": "Project settings changed"})
                fixture.project.update(settings=body["settings"], revision=fixture.project["revision"] + 1, source="database")
                return self.respond(200, fixture.project_response())
            if route == "/api/profiles/" and self.command == "DELETE":
                fixture.profiles = [item for item in fixture.profiles if item["name"] != body["name"]]
                return self.respond(200, {"deleted": body["name"]})
            status, result = fixture.validate(body)
            if status != 200:
                return self.respond(status, result)
            if route == "/api/validate/":
                return self.respond(200, result)
            if route == "/api/test/":
                if body.get("confirm_billable") is not True:
                    return self.respond(400, {"error": "invalid_request", "message": "Confirm the live test first"})
                return self.respond(200, {"status": "passed", "capabilities": result["capabilities"],
                    "duration_ms": 420, "usage": {"model_calls": 2, "tool_calls": 1, "input_tokens": 180, "output_tokens": 30}})
            if route == "/api/profiles/":
                previous = next((item for item in fixture.profiles if item["name"] == body["name"]), None)
                if body["expected_revision"] != (previous["revision"] if previous else 0):
                    return self.respond(409, {"error": "conflict", "message": "Model profile changed"})
                row = {"name": body["name"], "source": "database", "revision": (previous or {}).get("revision", 0) + 1,
                       "profile": body["profile"], "credential_fields": result["credential_fields"]}
                fixture.profiles = [item for item in fixture.profiles if item["name"] != row["name"]] + [row]
                return self.respond(200, {"profile": row})
            self.respond(404, {"error": "not_found", "message": "Unknown fixture route"})

        do_POST = mutation
        do_DELETE = mutation

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18763)
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--unconfigured", action="store_true")
    options = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", options.port), handler_for(Fixture(options.readonly, options.unconfigured)))
    print(f"Synthetic UI fixture: http://127.0.0.1:{server.server_port}/ (no real provider calls)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

"""Real Git smart HTTP and scm 4.0, with explicit Sentry/integration fixtures.

Set SCM_WHEEL_DIR to an extracted sentry-scm wheel when it is not installed.
Only local HTTP servers/git-http-backend run; no containers or live services.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from stoopwatch.auth import verify_headers, verify_viewer
from stoopwatch.domain import Actor, Principal, Scope, StoopwatchError
from stoopwatch.git_broker import GitBroker, canonical_url
from stoopwatch.scm import GitSigner, Repository, ScmClient, branch_name
from stoopwatch.sentry import SentryBridge

if os.environ.get("SCM_WHEEL_DIR"):
    sys.path.insert(0, os.environ["SCM_WHEEL_DIR"])

from scm.errors import GitInvalidGrant  # noqa: E402
from scm.git.grant import key_id, verify_grant  # noqa: E402
from scm.git.relay import RelayResponse  # noqa: E402
from scm.git.server import GitServer  # noqa: E402
from scm.rpc.helpers import verify_get, verify_post  # noqa: E402
from scm.secret import Secret  # noqa: E402

SCOPE = Scope(organization_id=41, project_id=4, group_id=12)
PRINCIPAL = Principal(actor=Actor(type="user", id=7), organization_id=41, project_id=4)
SHARED_SECRET = "local-test-only-viewer-secret-over-32-bytes"
RPC_SECRET = "local-test-only-rpc"
ROOT_REPO = Repository(11, "gitlab.example:21", "acme/parent", "gitlab", "https://gitlab.example", "21", 7)


def git(cwd, *args):
    env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG") if key in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True).stdout.decode().strip()


@pytest.fixture
def signing():
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return GitSigner(pem), public


def dependency_verifier(public):
    source = files("stoopwatch_sentry").joinpath("dependencies.py")
    tree = ast.parse(source.read_text())
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"verify_dependency", "_dependency_url"}]
    namespace = dict(jwt=jwt, hashlib=hashlib, time=time, unquote=unquote, urlsplit=urlsplit,
                     key_id=key_id, Grant=object, GitInvalidGrant=GitInvalidGrant,
                     DEPENDENCY_AUDIENCE="stoopwatch-submodule",
                     settings=SimpleNamespace(SCM_GIT_GRANT_PUBLIC_KEYS=[public]))
    exec(compile(tree, str(source), "exec"), namespace)
    return namespace["verify_dependency"]


@pytest.fixture
def repositories(tmp_path):
    remotes = tmp_path / "remotes"
    (remotes / "acme").mkdir(parents=True)
    for name in ("leaf", "child", "parent"):
        path = tmp_path / name
        path.mkdir()
        git(path, "init", "-b", "main")
        (path / "README.txt").write_text(f"{name}\n")
        (path / "README-link").symlink_to("README.txt")
        if name != "leaf":
            child = "leaf" if name == "child" else "child"
            git(path, "-c", "protocol.file.allow=always", "submodule", "add", str(remotes / f"acme/{child}.git"), "nested")
            url = "https://gitlab.example/acme/%6ceaf.git" if name == "child" else "../child.git"
            git(path, "config", "-f", ".gitmodules", "submodule.nested.url", url)
        git(path, "add", "--all")
        git(path, "commit", "-m", "Initial")
        git(tmp_path, "clone", "--bare", str(path), str(remotes / f"acme/{name}.git"))
    return remotes


@pytest.fixture
def relay(signing, repositories):
    signer, public = signing
    remotes = repositories
    proof = dependency_verifier(public)
    state = SimpleNamespace(records=[], provider_requests=[], errors=[], allowed=True, root=remotes,
                            identity=ROOT_REPO.identity.copy())
    repository = {"id": 11, "organization_id": 41, "integration_id": 7, "is_active": True,
                  "provider_name": "gitlab", "external_id": "gitlab.example:21", "name": "acme/parent",
                  "path": "acme/parent", "web_base_url": "https://gitlab.example", "installation_id": None}

    class CgiRelay:
        """Provider transport boundary; native GitServer validates ref updates."""
        def forward(self, remote, token, *, method, route, query, headers, body):
            assert token.reveal() == "integration-secret-kept-in-sentry"
            path = unquote(urlsplit(remote["url"]).path)
            assert path in {"/acme/parent.git", "/acme/child.git", "/acme/leaf.git"}
            state.provider_requests.append((path, route, method))
            data = body.read() if body else b""
            env = {key: os.environ[key] for key in ("PATH", "TMPDIR") if key in os.environ}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_HTTP_EXPORT_ALL="1",
                       GIT_PROJECT_ROOT=str(remotes), PATH_INFO=path + "/" + route,
                       REQUEST_METHOD=method, QUERY_STRING=query, REMOTE_USER="integration",
                       REMOTE_ADDR="127.0.0.1", CONTENT_TYPE=headers.get("Content-Type", ""),
                       CONTENT_LENGTH=str(len(data)), HTTP_GIT_PROTOCOL=headers.get("Git-Protocol", ""))
            completed = subprocess.run(["git", "http-backend"], input=data, env=env,
                                       capture_output=True, check=True)
            raw_headers, payload = completed.stdout.split(b"\r\n\r\n", 1)
            response_headers = dict(line.decode().split(": ", 1) for line in raw_headers.split(b"\r\n"))
            status = int(response_headers.pop("Status", "200 OK").split()[0])
            return RelayResponse(status, response_headers, io.BytesIO(payload))

    def server(url):
        provider = SimpleNamespace(repository=repository, get_git_remote=lambda: {"url": url, "basic_auth_username": "oauth2"})
        return GitServer(public_keys=[public],
            fetch_repository=lambda org, repo: repository if (org, repo) == (41, 11) else None,
            fetch_provider=lambda org, repo: provider,
            get_token=lambda repo, operation: Secret("integration-secret-kept-in-sentry"),
            record_count=lambda *args: None, emit_error=lambda exc, context: state.errors.append(exc), relay=CgiRelay())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.handle_request()

        def do_POST(self):
            self.handle_request()

        def respond(self, status, value):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state.records.append((self.command, self.path, dict(self.headers), body))
            if self.path.endswith("/stoopwatch/bridge/"):
                assert verify_headers(body, self.headers, [SHARED_SECRET]) == PRINCIPAL
                operation = json.loads(body)["operation"]
                if not state.allowed:
                    return self.respond(403, {"detail": "Access revoked"})
                if operation == "authorize":
                    return self.respond(200, {"scope": SCOPE.model_dump()})
                assert json.loads(body)["repository_id"] == 11
                return self.respond(200, state.identity)
            if self.path == "/api/0/internal/scm-rpc/":
                signature = Secret(self.headers["Authorization"].removeprefix("rpcsignature "))
                assert self.headers["X-Credentials-Set"] == "installation"
                if self.command == "GET":
                    assert verify_get([Secret(RPC_SECRET)], 41, 11, signature)
                    return self.respond(200, {"data": {"type": "repository", "id": "11", "attributes": repository}})
                assert verify_post([Secret(RPC_SECRET)], body, signature)
                return self.respond(200, {"default_branch": "main"})
            parsed = urlsplit(self.path)
            token = self.headers["X-Scm-Git-Grant"]
            grant = verify_grant([public], token)
            assert grant.organization_id == 41
            if "/stoopwatch/dependencies/" in self.path:
                assert verify_viewer(self.headers["X-Viewer-Context"], [SHARED_SECRET]) == PRINCIPAL
                url = proof(self.headers["X-Scm-Git-Dependency"], token, grant)
                prefix = "/api/0/organizations/41/issues/12/stoopwatch/dependencies/11.git/"
            else:
                url = ROOT_REPO.git_url
                prefix = "/api/0/internal/scm-git/repositories/11.git/"
            assert parsed.path.startswith(prefix)
            result = server(url).handle(method=self.command, repository_id=11,
                route=parsed.path.removeprefix(prefix), query=parsed.query, headers=dict(self.headers), body=io.BytesIO(body))
            data = b"".join(result.content)
            self.send_response(result.status_code)
            for key, value in result.headers.items():
                if key.lower() != "content-length":
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    state.base_url, state.signer = f"http://127.0.0.1:{http.server_port}", signer
    yield state
    http.shutdown()
    http.server_close()
    thread.join()


def test_python_grants_are_accepted_by_native_scm_and_are_fetch_only(signing):
    signer, public = signing
    grant = verify_grant([public], signer.grant(SCOPE, 11))
    assert grant.fetch_rules(11)[0].any_object
    assert not grant.push_rules(11)
    assert not grant.fetch_rules(12)


async def test_recursive_clone_keeps_symlinks_and_relative_and_encoded_submodules(relay, tmp_path, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://must-not-be-used.invalid:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://must-not-be-used.invalid:1")
    trace = tmp_path / "unwanted-git-trace"
    monkeypatch.setenv("GIT_TRACE_CURL", str(trace))
    destination = tmp_path / "checkout"
    async with httpx.AsyncClient(trust_env=False) as client:
        bridge = SentryBridge(relay.base_url, SHARED_SECRET, RPC_SECRET, client, rpc_secret=RPC_SECRET)
        async with GitBroker(bridge, relay.signer, SCOPE, PRINCIPAL, ROOT_REPO, scratch_root=tmp_path) as broker:
            await broker.git(["clone", "--depth=1", "--recurse-submodules", "--shallow-submodules", ROOT_REPO.git_url, str(destination)])
    assert (destination / "README-link").is_symlink() and (destination / "nested/README-link").is_symlink()
    assert (destination / "nested/nested/README.txt").read_text() == "leaf\n"
    assert {item[0] for item in relay.provider_requests} == {"/acme/parent.git", "/acme/child.git", "/acme/leaf.git"}
    assert any("/stoopwatch/dependencies/11.git/" in item[1] for item in relay.records)
    for config in (destination / ".git/config", destination / ".git/modules/nested/config"):
        text = config.read_text()
        assert SHARED_SECRET not in text and "integration-secret" not in text and "127.0.0.1" not in text
    assert not relay.errors
    assert not trace.exists()
    assert "integration-secret-kept-in-sentry" not in repr(relay.records)


async def test_push_is_denied_and_fetch_rechecks_live_access(relay, tmp_path):
    destination = tmp_path / "push-checkout"
    async with httpx.AsyncClient(trust_env=False) as client:
        bridge = SentryBridge(relay.base_url, SHARED_SECRET, RPC_SECRET, client, rpc_secret=RPC_SECRET)
        async with GitBroker(bridge, relay.signer, SCOPE, PRINCIPAL, ROOT_REPO, scratch_root=tmp_path) as broker:
            await broker.git(["clone", ROOT_REPO.git_url, str(destination)])
            before = len(relay.provider_requests)
            with pytest.raises(StoopwatchError, match="reads only"):
                await broker.git(["push", "origin", "HEAD:refs/heads/unauthorized"], destination)
            assert len(relay.provider_requests) == before
            assert not any(route == "git-receive-pack" for _, route, _ in relay.provider_requests)
            relay.allowed = False
            with pytest.raises(StoopwatchError):
                await broker.git(["ls-remote", "origin"], destination)
            assert len(relay.provider_requests) == before


async def test_scm_rpc_signature_matches_native_get_and_post_contract(relay):
    async with httpx.AsyncClient(trust_env=False) as client:
        bridge = SentryBridge(relay.base_url, SHARED_SECRET, RPC_SECRET, client, rpc_secret=RPC_SECRET)
        metadata = await bridge.scm(SCOPE, PRINCIPAL, 11)
        assert metadata["data"]["attributes"]["path"] == "acme/parent"
        result = await bridge.scm(SCOPE, PRINCIPAL, 11, {"method": "GET", "path": "/projects/21",
            "headers": {}, "data": None, "params": None, "allow_redirects": False, "stream": False, "timeout": 30})
        assert result["default_branch"] == "main"
        assert await ScmClient(bridge, SCOPE, PRINCIPAL).resolve(11) == ROOT_REPO


@pytest.mark.parametrize("name", ["HEAD", "refs/heads/main", "a//b", ".hidden", "a/.hidden", "a.lock/b", "a\tb", "@"])
def test_branch_names_rejected_before_native_grant_validation(name):
    with pytest.raises(StoopwatchError, match="Invalid Git branch"):
        branch_name(name)


@pytest.mark.parametrize("url", ["https://gitlab.example:nope/r.git", "https://gitlab.example:70000/r.git",
    "https://gitlab.example/a%00b.git", "https://gitlab.example/a%250ab.git", "https://gitlab.example",
    "ssh://git:secret@gitlab.example/r.git", "git@missing-path"])
def test_invalid_repository_urls_fail_with_safe_classification(url):
    with pytest.raises(StoopwatchError) as error:
        canonical_url(url)
    assert error.value.kind == "invalid_repository"


@pytest.mark.parametrize("revocation", ["permission", "integration"])
async def test_read_access_is_rechecked_after_pack_spooling(relay, tmp_path, monkeypatch, revocation):
    destination = tmp_path / "revoked-checkout"
    async with httpx.AsyncClient(trust_env=False) as client:
        bridge = SentryBridge(relay.base_url, SHARED_SECRET, RPC_SECRET, client, rpc_secret=RPC_SECRET)
        async with GitBroker(bridge, relay.signer, SCOPE, PRINCIPAL, ROOT_REPO, scratch_root=tmp_path) as broker:
            original_copy = broker._copy_body
            def revoke_while_spooling(handler, stream):
                original_copy(handler, stream)
                if revocation == "permission":
                    relay.allowed = False
                else:
                    relay.identity["integration_id"] = 8
            monkeypatch.setattr(broker, "_copy_body", revoke_while_spooling)
            with pytest.raises(StoopwatchError):
                await broker.git(["clone", ROOT_REPO.git_url, str(destination)])
            assert not any(route == "git-upload-pack" for _, route, _ in relay.provider_requests)


@pytest.mark.parametrize("field,value", [("repository_id", 12), ("provider", "github"),
    ("external_id", "gitlab.example:22"), ("full_name", "acme/replacement"), ("integration_id", 8)])
async def test_broker_refuses_each_changed_repository_identity_before_transport(signing, field, value, tmp_path):
    bridge = SimpleNamespace(repository=AsyncMock(return_value={**ROOT_REPO.identity, field: value}))
    broker = GitBroker(bridge, signing[0], SCOPE, PRINCIPAL, ROOT_REPO, scratch_root=tmp_path)
    with pytest.raises(StoopwatchError) as caught:
        await broker._authorize()
    assert caught.value.kind == "repository_changed"


@pytest.mark.parametrize("integration", [None, True, 0, 8])
async def test_resolution_requires_matching_integration_identity(integration):
    identity = ROOT_REPO.identity.copy()
    if integration is None:
        identity.pop("integration_id")
    else:
        identity["integration_id"] = integration
    attributes = {"provider_name": "gitlab", "path": ROOT_REPO.full_name,
        "external_id": ROOT_REPO.external_id, "web_base_url": ROOT_REPO.web_base_url,
        "organization_id": 41, "is_active": True, "integration_id": 7}
    bridge = SimpleNamespace(repository=AsyncMock(return_value=identity),
                             scm=AsyncMock(return_value={"data": {"attributes": attributes}}))
    with pytest.raises(StoopwatchError) as caught:
        await ScmClient(bridge, SCOPE, PRINCIPAL).resolve(11)
    assert caught.value.kind == "repository_changed"


@pytest.mark.parametrize("dependency", [False, True])
async def test_transport_tokens_are_minted_after_slow_spooling(signing, monkeypatch, dependency, tmp_path):
    """Advance beyond the grant lifetime while copying a POST, without sleeping."""
    from stoopwatch import git_broker
    signer, public = signing
    temporary_file = git_broker.tempfile.TemporaryFile
    spool_paths = []
    def configured_spool(**kwargs):
        spool_paths.append(kwargs["dir"])
        return temporary_file(**kwargs)
    monkeypatch.setattr(git_broker, "tempfile", SimpleNamespace(TemporaryFile=configured_spool))
    current = int(time.time())
    clock = SimpleNamespace(value=current - 601)
    monkeypatch.setattr(git_broker, "time", SimpleNamespace(time=lambda: clock.value))
    bridge = SimpleNamespace(repository=AsyncMock(return_value=ROOT_REPO.identity),
                             secret=SHARED_SECRET, base_url="http://sentry.local")
    broker = GitBroker(bridge, signer, SCOPE, PRINCIPAL, ROOT_REPO, scratch_root=tmp_path)
    broker.loop = asyncio.get_running_loop()
    broker.prefix = "http://127.0.0.1:1/capability/"
    route = "child.git/git-upload-pack" if dependency else "parent.git/git-upload-pack"
    statuses, headers_seen = [], []
    handler = SimpleNamespace(command="POST", path="/capability/https/gitlab.example/acme/" + route,
        headers={"Content-Length": "4"}, rfile=io.BytesIO(b"0000"), wfile=io.BytesIO(),
        send_response=statuses.append, send_header=lambda *args: None, end_headers=lambda: None,
        send_error=lambda status, message: statuses.append(status))
    copy_body = broker._copy_body
    def slow_spool(request, body):
        copy_body(request, body)
        clock.value = current
    monkeypatch.setattr(broker, "_copy_body", slow_spool)

    class Response:
        status_code = 200
        headers = {}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def iter_raw(self):
            yield b"ok"

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def stream(self, method, target, *, headers, content):
            headers_seen.append(headers)
            grant = verify_grant([public], headers["X-Scm-Git-Grant"], now=clock.value)
            assert grant.expires_at == current + 300
            if dependency:
                assert dependency_verifier(public)(headers["X-Scm-Git-Dependency"], headers["X-Scm-Git-Grant"], grant)
                assert verify_viewer(headers["X-Viewer-Context"], [SHARED_SECRET], now=clock.value) == PRINCIPAL
            assert b"".join(content) == b"0000"
            return Response()
    monkeypatch.setattr(git_broker.httpx, "Client", Client)
    await asyncio.to_thread(broker._serve, handler)
    assert broker.error is None and statuses == [200] and len(headers_seen) == 1
    assert bridge.repository.await_count == 2
    assert spool_paths == [tmp_path]


async def test_scm_client_rejects_provider_writes_before_transport():
    bridge = SimpleNamespace(repository=AsyncMock(), scm=AsyncMock())
    with pytest.raises(StoopwatchError, match="read-only"):
        await ScmClient(bridge, SCOPE, PRINCIPAL).request(ROOT_REPO, "POST", "/merge_requests", data={})
    bridge.repository.assert_not_awaited()
    bridge.scm.assert_not_awaited()

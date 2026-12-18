"""Short-lived Git transport using Sentry's own integration credentials.

Git children know only a loopback capability URL. Provider tokens and signing keys
stay in the parent. Submodule URL rewriting preserves Git's relative URL rules.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from .auth import viewer_token
from .domain import Principal, Scope, StoopwatchError
from .scm import GitSigner, Repository
from .sentry import SentryBridge


def canonical_url(value: str) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError("A Git URL is required")
        if value.startswith("git@"):
            host, path = value[4:].split(":", 1)
            value = f"https://{host}/{path}"
        parsed = urlsplit(value)
        _ = parsed.port
        if (parsed.scheme == "ssh" and parsed.username in (None, "git")
                and parsed.password is None and parsed.port in (None, 22)):
            value = f"https://{parsed.hostname}{parsed.path}"
            parsed = urlsplit(value)
    except (TypeError, ValueError) as exc:
        raise StoopwatchError("invalid_repository", "Unsupported Git repository URL") from exc
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or not parsed.path or parsed.query or parsed.fragment or "\\" in value
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise StoopwatchError("invalid_repository", "Unsupported Git repository URL")
    for segment in parsed.path.split("/")[1:]:
        decoded = segment
        while True:
            if (not decoded or decoded in {".", ".."} or "/" in decoded or "\\" in decoded
                    or any(ord(char) <= 32 or ord(char) == 127 for char in decoded)):
                raise StoopwatchError("invalid_repository", "Invalid Git repository path")
            new = unquote(decoded)
            if new == decoded:
                break
            decoded = new
    return value if parsed.path.endswith(".git") else value + ".git"


class GitBroker:
    def __init__(self, bridge: SentryBridge, signer: GitSigner, scope: Scope, principal: Principal,
                 repository: Repository, *, scratch_root: Path, timeout: float = 30):
        self.bridge, self.signer, self.scope, self.principal = bridge, signer, scope, principal
        self.repository, self.timeout = repository, timeout
        self.scratch_root = scratch_root
        self.server: ThreadingHTTPServer | None = None
        self.error: StoopwatchError | None = None

    async def __aenter__(self) -> GitBroker:
        await asyncio.to_thread(self.scratch_root.mkdir, parents=True, exist_ok=True, mode=0o700)
        self.loop = asyncio.get_running_loop()
        broker = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                broker._serve(self)

            def do_POST(self):
                broker._serve(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.prefix = f"http://127.0.0.1:{self.server.server_port}/{secrets.token_urlsafe(32)}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    async def __aexit__(self, *_):
        if self.server:
            await asyncio.to_thread(self.server.shutdown)
            self.server.server_close()
            await asyncio.to_thread(self.thread.join)

    async def _authorize(self):
        identity = await self.bridge.repository(self.scope, self.principal, self.repository.id)
        self.repository.assert_identity(identity)

    def _route(self, path: str) -> tuple[str, str, str]:
        parsed = urlsplit(path)
        prefix = urlsplit(self.prefix).path
        if not parsed.path.startswith(prefix):
            raise StoopwatchError("forbidden", "Invalid Git transport capability")
        tail = parsed.path.removeprefix(prefix)
        kind, _, remote = tail.partition("/")
        match = next((suffix for suffix in ("/info/refs", "/git-upload-pack", "/git-receive-pack")
                      if remote.endswith(suffix)), None)
        if match is None:
            raise StoopwatchError("forbidden", "Unsupported Git transport operation")
        remote = remote[:-len(match)]
        if kind == "scp":
            url = "git@" + remote
        elif kind in {"http", "https", "ssh"}:
            url = f"{kind}://{remote}"
        else:
            raise StoopwatchError("forbidden", "Unsupported Git transport URL")
        return canonical_url(url), match[1:], parsed.query

    def _serve(self, handler: BaseHTTPRequestHandler):
        sent = False
        try:
            url, route, query = self._route(handler.path)
            push = route == "git-receive-pack" or query == "service=git-receive-pack"
            root = url == canonical_url(self.repository.git_url)
            if push or (route == "info/refs" and (handler.command != "GET" or query != "service=git-upload-pack")) or (route == "git-upload-pack" and (handler.command != "POST" or query)):
                raise StoopwatchError("forbidden", "This Git transport permits repository reads only")
            future = asyncio.run_coroutine_threadsafe(self._authorize(), self.loop)
            future.result(timeout=self.timeout)
            headers = {}
            if root:
                path = f"/api/0/internal/scm-git/repositories/{self.repository.id}.git/{route}"
            else:
                path = (f"/api/0/organizations/{self.scope.organization_id}/issues/{self.scope.group_id}"
                        f"/stoopwatch/dependencies/{self.repository.id}.git/{route}")
            for key in ("Content-Type", "Accept", "Git-Protocol", "Content-Encoding"):
                if key in handler.headers:
                    headers[key] = handler.headers[key]
            headers["Accept-Encoding"] = "identity"
            target = self.bridge.base_url + path + (f"?{query}" if query else "")
            # Spooling, rather than buffering or capping a pack, also supplies the
            # Content-Length expected by WSGI deployments receiving chunked Git POSTs.
            with tempfile.TemporaryFile(dir=self.scratch_root) as body:
                if handler.command == "POST":
                    self._copy_body(handler, body)
                    headers["Content-Length"] = str(body.tell())
                    body.seek(0)
                    # Spooling can outlive a lease, mapping or permission change.
                    # Recheck after it completes, then mint fresh transport tokens.
                    future = asyncio.run_coroutine_threadsafe(self._authorize(), self.loop)
                    future.result(timeout=self.timeout)
                now = int(time.time())
                grant = self.signer.grant(self.scope, self.repository.id, now=now)
                headers["X-Scm-Git-Grant"] = grant
                if not root:
                    headers["X-Scm-Git-Dependency"] = self.signer.dependency(url, grant, now=now)
                    headers["X-Viewer-Context"] = viewer_token(self.principal, self.bridge.secret, now=now)
                with httpx.Client(timeout=self.timeout, trust_env=False, follow_redirects=False) as client:
                    with client.stream(handler.command, target, headers=headers,
                                       content=iter(lambda: body.read(65536), b"") if handler.command == "POST" else None) as response:
                        handler.send_response(response.status_code)
                        for name in ("Content-Type", "Content-Length", "Cache-Control"):
                            if name in response.headers:
                                handler.send_header(name, response.headers[name])
                        handler.send_header("Connection", "close")
                        handler.end_headers()
                        sent = True
                        for block in response.iter_raw():
                            handler.wfile.write(block)
                        if response.status_code >= 400:
                            self.error = StoopwatchError("scm_relay_error", "Sentry rejected the Git transport request")
        except Exception as exc:
            self.error = exc if isinstance(exc, StoopwatchError) else StoopwatchError(
                "scm_relay_error", "The Sentry Git relay did not complete")
            if not sent:
                with contextlib.suppress(OSError):
                    handler.send_error(502, "Git transport failed")
        finally:
            activity = getattr(self.bridge, "activity", None)
            if self.error and activity:
                activity.failure("scm_relay_failed", self.error,
                    **self.scope.model_dump(), repository_id=self.repository.id)
            handler.close_connection = True

    @staticmethod
    def _copy_body(handler, destination):
        if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(handler.rfile.readline().split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                remaining = size
                while remaining:
                    block = handler.rfile.read(min(remaining, 65536))
                    if not block:
                        raise OSError("Incomplete Git body")
                    destination.write(block)
                    remaining -= len(block)
                if handler.rfile.read(2) != b"\r\n":
                    raise OSError("Invalid chunk")
        else:
            remaining = int(handler.headers.get("Content-Length", "0"))
            if remaining < 0:
                raise OSError("Invalid length")
            while remaining:
                block = handler.rfile.read(min(remaining, 65536))
                if not block:
                    raise OSError("Incomplete Git body")
                destination.write(block)
                remaining -= len(block)

    async def git(self, argv: list[str], cwd: Path | None = None) -> str:
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TMPDIR") if key in os.environ}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_ASKPASS="false", GIT_SSH_COMMAND="false", GIT_LFS_SKIP_SMUDGE="1")
        config = [("credential.helper", ""), ("core.hooksPath", os.devnull),
                  ("protocol.allow", "never"), ("protocol.http.allow", "always"),
                  ("protocol.https.allow", "always"), ("protocol.version", "2"),
                  (f"url.{self.prefix}.insteadOf", self.prefix)]
        config.extend((f"url.{self.prefix}{kind}/.insteadOf", source)
                      for kind, source in (("https", "https://"), ("http", "http://"),
                                           ("ssh", "ssh://"), ("scp", "git@")))
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for index, (key, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
        self.error = None
        process = await asyncio.create_subprocess_exec("git", *argv, cwd=cwd, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            stdout, _ = await process.communicate()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            raise
        if process.returncode:
            raise self.error or StoopwatchError("git_operation_failed", "The Git operation failed")
        return stdout.decode("utf-8", errors="replace")

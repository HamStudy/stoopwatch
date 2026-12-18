"""Provider operations through Sentry's existing installation-credential RPC."""

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .config import http_url
from .domain import Principal, Scope, StoopwatchError
from .sentry import SentryBridge


def branch_name(value: str) -> str:
    if (not isinstance(value, str) or not value or value in {"HEAD", "@"}
            or value.startswith(("-", "/", "refs/")) or value.endswith(("/", "."))
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//", value)
            or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
        raise StoopwatchError("invalid_request", "Invalid Git branch name")
    return value


@dataclass(frozen=True)
class Repository:
    id: int
    external_id: str
    full_name: str
    provider: str
    web_base_url: str
    project_id: str
    integration_id: int

    @property
    def identity(self) -> dict[str, Any]:
        return {"repository_id": self.id, "provider": self.provider, "external_id": self.external_id,
                "full_name": self.full_name, "integration_id": self.integration_id}

    def assert_identity(self, value: dict[str, Any]) -> None:
        if (not isinstance(value, dict) or type(value.get("repository_id")) is not int
                or type(value.get("integration_id")) is not int
                or any(value.get(key) != expected for key, expected in self.identity.items())):
            raise StoopwatchError("repository_changed", "Repository metadata does not match its authorized mapping")

    @property
    def git_url(self) -> str:
        return f"{self.web_base_url}/{self.full_name}.git"

    @property
    def api_prefix(self) -> str:
        return f"/projects/{self.project_id}" if self.provider == "gitlab" else f"/repos/{self.full_name}"


class ScmClient:
    def __init__(self, bridge: SentryBridge, scope: Scope, principal: Principal):
        self.bridge, self.scope, self.principal = bridge, scope, principal

    async def resolve(self, repository_id: int) -> Repository:
        identity = await self.bridge.repository(self.scope, self.principal, repository_id)
        response = await self.bridge.scm(self.scope, self.principal, repository_id)
        try:
            attributes = response["data"]["attributes"]
            provider = attributes["provider_name"].removeprefix("integrations:")
            if provider not in {"github", "github_enterprise", "gitlab"}:
                raise ValueError("Unsupported provider")
            full_name = attributes["path"] if provider == "gitlab" else attributes["name"]
            external_id = str(attributes["external_id"])
            integration_id = identity["integration_id"]
            if type(integration_id) is not int or integration_id <= 0:
                raise ValueError("Invalid integration identity")
            if "integration_id" in attributes and (type(attributes["integration_id"]) is not int
                                                    or attributes["integration_id"] != integration_id):
                raise ValueError("Repository integration changed")
            base = http_url(attributes.get("web_base_url") or ("https://github.com" if provider == "github" else ""))
            parsed = urlsplit(base)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
                raise ValueError("Invalid provider origin")
            if any(part in {"", ".", ".."} for part in full_name.split("/")) or "\\" in full_name:
                raise ValueError("Invalid repository path")
            if int(attributes["organization_id"]) != self.scope.organization_id or attributes["is_active"] is not True:
                raise ValueError("Wrong repository organization")
            project_id = external_id
            if provider == "gitlab":
                host, project_id = external_id.rsplit(":", 1)
                if urlsplit(f"{parsed.scheme}://{host}").netloc != parsed.netloc or not project_id.isdigit():
                    raise ValueError("Invalid GitLab external identity")
            repo = Repository(repository_id, external_id, full_name, provider, base.rstrip("/"), project_id, integration_id)
            repo.assert_identity(identity)
            return repo
        except (KeyError, TypeError, ValueError) as exc:
            raise StoopwatchError("repository_changed", "Repository metadata does not match its authorized mapping") from exc

    async def request(self, repo: Repository, method: str, suffix: str = "", *,
                      data: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> Any:
        if method != "GET":
            raise StoopwatchError("forbidden", "Stoopwatch SCM access is read-only")
        repo.assert_identity(await self.bridge.repository(self.scope, self.principal, repo.id))
        return await self.bridge.scm(self.scope, self.principal, repo.id, {
            "method": method, "path": repo.api_prefix + suffix,
            "headers": {"Accept": "application/vnd.github+json" if repo.provider != "gitlab" else "application/json"},
            "data": data, "params": params, "allow_redirects": False, "stream": False,
            "timeout": self.bridge.timeout_seconds,
        })

    async def default_branch(self, repo: Repository) -> str:
        value = await self.request(repo, "GET")
        return branch_name(value["default_branch"])



class GitSigner:
    def __init__(self, private_pem: str):
        key = serialization.load_pem_private_key(private_pem.encode(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise StoopwatchError("configuration", "Git grants require an Ed25519 private key")
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.key, self.kid = key, hashlib.sha256(raw).hexdigest()[:16]

    def grant(self, scope: Scope, repository_id: int, *, now: int | None = None) -> str:
        current = int(time.time()) if now is None else now
        rules = [{"operation": "fetch", "repository": repository_id, "any_object": True}]
        return jwt.encode({"organization_id": scope.organization_id, "referrer": "stoopwatch", "rules": rules,
                           "version": 2, "iat": current, "exp": current + 300, "aud": "scm-git-grant"},
                          self.key, algorithm="EdDSA", headers={"kid": self.kid})

    def dependency(self, url: str, grant: str, *, now: int | None = None) -> str:
        current = int(time.time()) if now is None else now
        return jwt.encode({"version": 1, "repository_url": url,
                           "grant_sha256": hashlib.sha256(grant.encode()).hexdigest(),
                           "iat": current, "exp": current + 300, "aud": "stoopwatch-submodule"},
                          self.key, algorithm="EdDSA", headers={"kid": self.kid})

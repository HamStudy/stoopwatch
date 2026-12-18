"""Fetch-only dependency relay, packaged separately from pristine Sentry.

Uses Sentry 26.11's integration services and the pinned scm 4.0 stream helpers.
Root grants and dependency grants retain the established Ed25519 wire contract.
"""

import hashlib
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import cast
from urllib.parse import SplitResult, unquote, urlsplit

import jwt
import requests
from django.conf import settings
from requests.auth import HTTPBasicAuth
from requests.structures import CaseInsensitiveDict
from scm import Secret
from scm.errors import (
    GitInvalidGrant,
    GitOperationNotGranted,
    GitRemoteRefused,
    ResourceBadGateway,
    ResourceCertificateInvalid,
    ResourceGatewayTimeout,
    ResourceServiceUnavailable,
    RpcMalformedRequestHeaders,
    SCMCodedError,
)
from scm.git.grant import key_id
from scm.git.relay import (
    _REQUEST_HEADERS,
    _RESPONSE_HEADERS,
    GitRelay,
    RelayResponse,
    _read_until_eof,
    _route_operation,
    _SizedBody,
    _UpstreamStream,
)
from scm.git.server import GitServer
from scm.git.types import GitOperation, Grant, Readable
from scm.types import GitRemote, Provider, Repository, RepositoryId
from sentry.constants import ObjectStatus
from sentry.integrations.services.integration.model import RpcIntegration
from sentry.integrations.services.integration.service import integration_service
from sentry.net.http import BlacklistAdapter
from sentry.scm.endpoints.scm_git import _map_relay_error, report_git_error
from sentry.scm.private.helpers import fetch_access_token, make_fetchers, record_count_metric

DEPENDENCY_HEADER = "X-Scm-Git-Dependency"
DEPENDENCY_AUDIENCE = "stoopwatch-submodule"


def verify_dependency(token: str, root_token: str, grant: Grant) -> str:
    """Bind one dependency URL to the exact existing grant; it cannot replace its authority."""
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        if not isinstance(kid, str) or kid != jwt.get_unverified_header(root_token).get("kid"):
            raise ValueError
        public_key = next(
            (pem for pem in settings.SCM_GIT_GRANT_PUBLIC_KEYS if key_id(pem) == kid), None
        )
        if public_key is None:
            raise ValueError
        required = {"version", "repository_url", "grant_sha256", "iat", "exp", "aud"}
        claims = jwt.decode(
            token,
            public_key,
            algorithms=["EdDSA"],
            audience=DEPENDENCY_AUDIENCE,
            options={"require": sorted(required)},
            leeway=60,
        )
        if (
            set(claims) != required
            or type(claims["version"]) is not int
            or claims["version"] != 1
            or claims["aud"] != DEPENDENCY_AUDIENCE
            or type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or not time.time() < claims["exp"] <= grant.expires_at
            or claims["grant_sha256"] != hashlib.sha256(root_token.encode()).hexdigest()
        ):
            raise ValueError
        return _dependency_url(claims["repository_url"])
    except (jwt.InvalidTokenError, ValueError, TypeError, KeyError):
        raise GitInvalidGrant(
            detail="The signed dependency does not match this git grant."
        ) from None


def _dependency_url(value: object) -> str:
    if (
        not isinstance(value, str)
        or any(ord(c) <= 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        raise ValueError
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.geturl() != value
        or not parsed.path.endswith(".git")
    ):
        raise ValueError
    _ = parsed.port  # Reject malformed ports before matching an integration.
    parts = parsed.path.split("/")[1:]
    if not parts or not parts[-1][:-4]:
        raise ValueError
    for part in parts:
        # A reverse proxy and the SCM application can each decode a path. Check
        # every encoding layer so credentials cannot escape a configured base path.
        while True:
            if (
                not part
                or part in (".", "..")
                or "/" in part
                or "\\" in part
                or any(ord(c) <= 32 or ord(c) == 127 for c in part)
            ):
                raise ValueError
            decoded = unquote(part)
            if decoded == part:
                break
            part = decoded
    return value


def _integration_base(integration: RpcIntegration) -> str | None:
    if integration.provider == "gitlab":
        base = integration.metadata.get("base_url")
    elif integration.provider == "github":
        base = "https://github.com"
    elif integration.provider == "github_enterprise":
        domain = integration.metadata.get("domain_name")
        base = f"https://{domain.split('/', 1)[0]}" if isinstance(domain, str) else None
    else:
        return None
    if not isinstance(base, str):
        return None
    base = base.rstrip("/")
    try:
        _dependency_url(f"{base}/check.git")
    except ValueError:
        return None
    return base


def _under_base(url: str, base: str) -> bool:
    target, origin = urlsplit(url), urlsplit(base)

    def authority(value: SplitResult) -> tuple[str, str | None, int]:
        port = value.port if value.port is not None else (443 if value.scheme == "https" else 80)
        return value.scheme, value.hostname, port

    return authority(target) == authority(origin) and target.path.startswith(
        origin.path.rstrip("/") + "/"
    )


@dataclass(frozen=True)
class DependencyRemote:
    repository: Repository
    remote: GitRemote
    authenticated: bool

    def get_git_remote(self) -> GitRemote:
        return self.remote


def _dependency_remote(root: Repository, url: str) -> DependencyRemote:
    integrations = integration_service.get_integrations(
        organization_id=root["organization_id"],
        providers=["github", "github_enterprise", "gitlab"],
        status=ObjectStatus.ACTIVE,
        org_integration_status=ObjectStatus.ACTIVE,
    )
    if not any(integration.id == root["integration_id"] for integration in integrations):
        raise GitRemoteRefused(detail="The parent repository has no active SCM integration.")
    matches = []
    for integration in integrations:
        base = _integration_base(integration)
        if base is None or not _under_base(url, base):
            continue
        # A configured HTTP GitLab instance can receive its own credentials. Other
        # HTTP destinations are anonymous; HTTPS credentials never cross that boundary.
        if urlsplit(url).scheme == "http" and integration.provider != "gitlab":
            continue
        path = urlsplit(url).path.removeprefix(urlsplit(base).path).lstrip("/")
        domain = integration.metadata.get("domain_name")
        account = (
            (domain.partition("/")[2] if isinstance(domain, str) else "")
            if integration.provider == "gitlab"
            else integration.name
        )
        account_match = (
            isinstance(account, str)
            and bool(account)
            and path.casefold().startswith(account.casefold().rstrip("/") + "/")
        )
        if integration.provider in ("github", "github_enterprise") and not account_match:
            # GitHub installation tokens belong to one account. A public repository
            # outside the installed accounts does not need an unrelated token.
            continue
        matches.append(
            (
                len(urlsplit(base).path),
                account_match,
                integration.id == root["integration_id"],
                integration,
                base,
            )
        )
    if matches:
        # Prefer the most specific configured base, matching account and root integration,
        # without trying tokens from unrelated origins or registering a Sentry repository.
        _, _, _, selected, base = max(
            matches, key=lambda item: (item[0], item[1], item[2], -item[3].id)
        )
        repository = {
            **root,
            "integration_id": selected.id,
            "provider_name": selected.provider,
            "external_id": None,
            "name": urlsplit(url).path,
            "web_base_url": base,
        }
        username = "oauth2" if selected.provider == "gitlab" else "x-access-token"
        return DependencyRemote(
            cast(Repository, repository), GitRemote(url=url, basic_auth_username=username), True
        )
    return DependencyRemote(root, GitRemote(url=url, basic_auth_username=""), False)


class DependencyRelay(GitRelay):
    """Fetch-only relay with optional integration auth; the ordinary relay stays unchanged.

    Reuses the pinned scm 4.0 body/stream helpers so closing, bounded streaming,
    ambient credential exclusion and redirects retain their native behavior.
    """

    def __init__(self, authenticated: Callable[[], bool]) -> None:
        super().__init__(adapter=BlacklistAdapter, map_error=_map_relay_error)
        self.authenticated = authenticated

    def forward(
        self,
        remote: GitRemote,
        token: Secret,
        *,
        method: str,
        route: str,
        query: str,
        headers: Mapping[str, str],
        body: Readable | None,
    ) -> RelayResponse:
        if _route_operation(method, route, query) != "fetch":
            raise GitOperationNotGranted(detail="Dependency grants permit fetch only.")
        _dependency_url(remote["url"])
        upstream_headers = CaseInsensitiveDict(
            {name: value for name, value in headers.items() if name.lower() in _REQUEST_HEADERS}
        )
        upstream_headers.setdefault("Accept-Encoding", "identity")
        data: Iterator[bytes] | _SizedBody | None = None
        if method == "POST" and body is not None:
            raw_length = next(
                (value for name, value in headers.items() if name.lower() == "content-length"), None
            )
            if raw_length is None:
                data = _read_until_eof(body, self.chunk_size)
            else:
                try:
                    length = int(raw_length)
                    if length < 0:
                        raise ValueError
                except ValueError:
                    raise RpcMalformedRequestHeaders(
                        detail="Invalid Content-Length header."
                    ) from None
                if length:
                    data = _SizedBody(body, length, self.chunk_size)
        session = self._session()
        session.mount("http://", self.adapter())
        upstream = None
        url = f"{remote['url']}/{route}" + (f"?{query}" if query else "")
        try:
            upstream = session.request(
                method,
                url,
                headers=upstream_headers,
                data=data,
                auth=HTTPBasicAuth(remote["basic_auth_username"], token.reveal())
                if self.authenticated()
                else None,
                stream=True,
                allow_redirects=False,
                timeout=self.timeout,
            )
        except requests.Timeout:
            raise ResourceGatewayTimeout() from None
        except requests.exceptions.SSLError:
            raise ResourceCertificateInvalid() from None
        except requests.ConnectionError:
            raise ResourceServiceUnavailable() from None
        except SCMCodedError:
            raise
        except Exception as error:
            raise _map_relay_error(error) or ResourceBadGateway() from None
        finally:
            if upstream is None:
                session.close()
        return RelayResponse(
            status_code=upstream.status_code,
            headers={
                name: value
                for name, value in upstream.headers.items()
                if name.lower() in _RESPONSE_HEADERS
            },
            content=_UpstreamStream(session, upstream, self.chunk_size),
        )


def make_dependency_git_server(url: str) -> GitServer:
    fetchers = make_fetchers()
    dependency: DependencyRemote | None = None

    def repository(organization_id: int, repository_id: RepositoryId) -> Repository | None:
        nonlocal dependency
        root = fetchers.fetch_repository(organization_id, repository_id)
        if root is None or not root["is_active"] or root["organization_id"] != organization_id:
            return root
        dependency = _dependency_remote(root, url)
        return dependency.repository

    def provider(organization_id: int, repository: Repository) -> Provider | None:
        return cast(Provider, dependency)

    def token(repository: Repository, operation: GitOperation) -> Secret | None:
        if dependency is None or operation != "fetch":
            raise GitOperationNotGranted(detail="Dependency grants permit fetch only.")
        # GitServer requires a Secret object. The empty value is never transmitted:
        # the dependency relay omits Authorization entirely for public repositories.
        return fetch_access_token(repository, operation) if dependency.authenticated else Secret("")

    return GitServer(
        public_keys=settings.SCM_GIT_GRANT_PUBLIC_KEYS,
        fetch_repository=repository,
        fetch_provider=provider,
        get_token=token,
        record_count=record_count_metric,
        emit_error=report_git_error,
        relay=DependencyRelay(lambda: dependency is not None and dependency.authenticated),
    )

"""Sentry's exact-byte signatures and native viewer-context v2 identity."""

import hashlib
import hmac
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

import jwt

from .domain import Actor, Principal, StoopwatchError


def key_id(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:8]


def body_signature(body: bytes, secret: str) -> str:
    return "Rpcsignature rpc0:" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, header: str, secrets: Sequence[str]) -> None:
    if re.fullmatch(r"Rpcsignature rpc0:[0-9a-f]{64}", header) is None:
        raise StoopwatchError("unauthorized", "Invalid Sentry authentication")
    valid = False
    for secret in secrets:
        valid = hmac.compare_digest(body_signature(body, secret), header) or valid
    if not valid:
        raise StoopwatchError("unauthorized", "Invalid Sentry authentication")


def identifier(value: Any, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid identifier")
    return value


def verify_viewer(token: str, secrets: Sequence[str], *, now: float | None = None) -> Principal:
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "HS256" or header.get("b64") is False or "crit" in header:
            raise ValueError("Unsupported signature")
        secret = next(secret for secret in secrets if header.get("kid") == key_id(secret))
        claims = jwt.decode(
            token, secret, algorithms=["HS256"], issuer="sentry",
            options={"require": ["iat", "exp", "iss"], "verify_iat": False,
                     "verify_exp": False, "verify_nbf": False},
        )
        current = time.time() if now is None else now
        if int(claims["iat"]) > current + 5 or int(claims["exp"]) <= current - 5:
            raise ValueError("Expired identity")
        if "nbf" in claims and int(claims["nbf"]) > current + 5:
            raise ValueError("Future identity")
        if type(claims.get("version")) is not int or claims["version"] != 2:
            raise ValueError("Unsupported identity version")
        if any(key in claims for key in ("user_id", "actor_type", "superuser", "token")):
            raise ValueError("Legacy identity")
        if not isinstance(claims.get("organization_is_early_adopter", False), bool):
            raise ValueError("Invalid identity")
        actor = claims["actor"]
        if actor["type"] not in {"user", "agent", "integration", "system", "service_account", "unknown"}:
            raise ValueError("Invalid actor")
        if actor.get("superuser") is not None:
            identifier(actor["superuser"]["expires_at"])
        # Temporary elevation is intentionally never persisted or renewed.
        return Principal(
            actor=Actor(type=actor["type"], id=identifier(actor.get("id"), True),
                        delegated_user_id=identifier(actor.get("delegated_user_id"), True)),
            organization_id=identifier(claims.get("organization_id")),
            project_id=identifier(claims.get("project_id"), True),
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, StopIteration) as exc:
        raise StoopwatchError("unauthorized", "Invalid Sentry authentication") from exc


def viewer_token(principal: Principal, secret: str, *, now: float | None = None) -> str:
    _ = principal.actor.user_id
    current = int(time.time() if now is None else now)
    claims = {"version": 2, "actor": principal.actor.model_dump(exclude_none=True),
              "organization_id": principal.organization_id, "iat": current, "exp": current + 900,
              "iss": "sentry"}
    if principal.project_id is not None:
        claims["project_id"] = principal.project_id
    return jwt.encode(claims, secret, algorithm="HS256", headers={"kid": key_id(secret)})


def sign_headers(body: bytes, principal: Principal, secret: str) -> dict[str, str]:
    return {"Authorization": body_signature(body, secret), "X-Viewer-Context": viewer_token(principal, secret),
            "Content-Type": "application/json"}


def verify_headers(body: bytes, headers: Mapping[str, str], secrets: Sequence[str]) -> Principal:
    normalized = {name.lower(): value for name, value in headers.items()}
    verify_signature(body, normalized.get("authorization", ""), secrets)
    return verify_viewer(normalized.get("x-viewer-context", ""), secrets)

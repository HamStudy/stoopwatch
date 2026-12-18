"""Generate public test vectors with Sentry's pinned Python authentication oracle.

This is a test-only generator, not a backend dependency. Install the exact packages
recorded in manifest.json, then run with that environment. All keys are test keys.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import jwt
from sentry_viewercontext import Actor, ActorType, ViewerContext, decode_jwt, encode_jwt
from sentry_viewercontext.model import SuperuserAccess
from sentry_viewercontext.token import key_id

NOW = int(datetime(2026, 12, 15, tzinfo=UTC).timestamp())
KEY = "open-seer-public-test-secret-never-use-in-production"


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(NOW, tz=tz or UTC)


def sign(claims, *, algorithm="HS256", kid=None, key=KEY):
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid or key_id(KEY)})


def main():
    base = {
        "version": 2,
        "actor": {"type": "user", "id": 73},
        "organization_id": 41,
        "project_id": 59,
        "iat": NOW,
        "exp": NOW + 900,
        "iss": "sentry",
    }
    cases = []

    def add(name, claims=None, **sign_options):
        token = sign(base if claims is None else claims, **sign_options)
        with patch("jwt.api_jwt.datetime", FixedDateTime):
            try:
                ctx = decode_jwt(token, keys=[KEY], leeway=5)
                result = {"accepted": True, "context": ctx.serialize()}
            except (jwt.InvalidTokenError, ValueError) as error:
                result = {"accepted": False, "error_type": type(error).__name__}
        cases.append({"name": name, "token": token, **result})

    add("human")
    add("system_org_only", {**base, "actor": {"type": "system"}})
    add("delegated_agent", {**base, "actor": {"type": "agent", "id": 83, "delegated_user_id": 73}})
    add("service_account_decodes_but_rpc_rejects", {**base, "actor": {"type": "service_account", "id": 83}})
    add("unknown_optional_field_ignored", {**base, "future_field": "ignored"})
    add("large_identifiers", {**base, "organization_id": 9007199254740993, "actor": {"type": "user", "id": 9007199254740995}})
    add("expiry_within_leeway", {**base, "exp": NOW - 4})
    add("expiry_at_leeway_boundary", {**base, "exp": NOW - 5})
    add("future_issued_within_leeway", {**base, "iat": NOW + 5})
    add("future_issued_beyond_leeway", {**base, "iat": NOW + 6})
    add("not_before_in_future", {**base, "nbf": NOW + 6})
    add("wrong_issuer", {**base, "iss": "another-service"})
    add("unexpected_audience", {**base, "aud": "another-service"})
    add("wrong_key", key="different-public-test-secret-not-production")
    add("unknown_kid", kid="00000000")
    add("wrong_algorithm", algorithm="HS384")
    add("version_one", {**base, "version": 1})
    add("boolean_version", {**base, "version": True})
    add("string_organization", {**base, "organization_id": "41"})
    add("boolean_actor_id", {**base, "actor": {"type": "user", "id": True}})
    add("float_actor_id", {**base, "actor": {"type": "user", "id": 73.5}})
    add("unknown_actor_type", {**base, "actor": {"type": "admin", "id": 73}})
    add("nonboolean_early_adopter", {**base, "organization_is_early_adopter": 1})
    for field in ("iat", "exp", "iss", "actor", "version"):
        add("missing_" + field, {k: v for k, v in base.items() if k != field})
    for field in ("user_id", "actor_type", "superuser", "token"):
        add("forbidden_v1_" + field, {**base, field: None})

    elevated = ViewerContext(
        actor=Actor(type=ActorType.USER, actor_id=73, superuser=SuperuserAccess(expires_at=NOW + 180)),
        organization_id=41,
        project_id=59,
    )
    with patch("sentry_viewercontext.token.time.time", return_value=NOW):
        elevated_token = encode_jwt(elevated, key=KEY, ttl=900)
        renewed_identity_token = encode_jwt(
            dataclasses.replace(elevated, actor=dataclasses.replace(elevated.actor, superuser=None)),
            key=KEY,
            ttl=900,
        )

    bodies = [
        '{"run_id":17,"organization_id":41}',
        '{ "organization_id": 41, "run_id": 17 }\n',
        '{"query":"café ☃","organization_id":9007199254740993}',
    ]
    vectors = {
        "oracle": {"sentry_viewercontext": "0.2.0", "pyjwt": "2.15.0", "clock_unix_seconds": NOW, "leeway_seconds": 5},
        "test_secret": KEY,
        "expected_kid": key_id(KEY),
        "viewer_context": cases,
        "renewal": {
            "elevated_token": elevated_token,
            "elevated_expires_at": NOW + 180,
            "identity_only_token": renewed_identity_token,
            "identity_only_expires_at": NOW + 900,
            "requires_current_authorization": True,
        },
        "body_signatures": [
            {
                "body_base64": base64.b64encode(body.encode()).decode(),
                "authorization": "Rpcsignature rpc0:" + hmac.new(KEY.encode(), body.encode(), hashlib.sha256).hexdigest(),
            }
            for body in bodies
        ],
    }
    output = Path(__file__).with_name("auth-fixtures.json")
    output.write_text(json.dumps(vectors, indent=2, ensure_ascii=False) + "\n")
    print(f"Wrote {len(cases)} package-verified JWT vectors and {len(bodies)} exact-byte HMAC vectors.")


if __name__ == "__main__":
    main()

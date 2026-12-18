"""Execute dependency grant/origin code with explicit native service boundaries.

JWT signatures use real Ed25519 keys. This suite does not exercise GitServer/HTTP
streaming or substitute for an installed Sentry acceptance test.
"""

import ast
import hashlib
import sys
import time
from importlib.resources import files
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@pytest.fixture
def relay():
    path = files("stoopwatch_sentry").joinpath("dependencies.py")
    tree = ast.parse(path.read_text())
    names = {"verify_dependency", "_dependency_url", "_integration_base", "_under_base",
             "DependencyRemote", "_dependency_remote"}
    imports = {"hashlib", "time", "dataclasses", "typing", "urllib.parse", "jwt"}
    tree.body = [node for node in tree.body if
                 isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names
                 or isinstance(node, ast.Import) and all(item.name in imports for item in node.names)
                 or isinstance(node, ast.ImportFrom) and node.module in imports]
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    kid = hashlib.sha256(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()[:16]
    integrations = [SimpleNamespace(id=7, provider="gitlab", name="Acme",
                    metadata={"base_url": "https://gitlab.example/scm", "domain_name": "gitlab.example/acme"})]
    module = ModuleType("shim_dependencies_" + uuid4().hex)
    class InvalidGrant(Exception):
        def __init__(self, *, detail):
            super().__init__(detail)
    module.__dict__.update(settings=SimpleNamespace(SCM_GIT_GRANT_PUBLIC_KEYS=[public]),
        key_id=lambda value: kid, DEPENDENCY_AUDIENCE="stoopwatch-submodule",
        GitInvalidGrant=InvalidGrant, GitRemoteRefused=InvalidGrant,
        RpcIntegration=object, Repository=dict, GitRemote=dict, Grant=object,
        integration_service=SimpleNamespace(get_integrations=Mock(side_effect=lambda **kwargs: list(integrations))),
        ObjectStatus=SimpleNamespace(ACTIVE=0))
    sys.modules[module.__name__] = module
    exec(compile(tree, str(path), "exec"), module.__dict__)
    now = int(time.time())
    root_token = jwt.encode({"root": True}, key, algorithm="EdDSA", headers={"kid": kid})
    grant = SimpleNamespace(expires_at=now + 300)
    def proof(**overrides):
        claims = {"version": 1, "repository_url": "https://gitlab.example/scm/acme/child.git",
                  "grant_sha256": hashlib.sha256(root_token.encode()).hexdigest(),
                  "iat": now, "exp": now + 300, "aud": "stoopwatch-submodule"}
        claims.update(overrides)
        return jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})
    root = {"id": 11, "organization_id": 41, "integration_id": 7, "provider_name": "gitlab"}
    yield module, root, integrations, root_token, grant, proof
    sys.modules.pop(module.__name__, None)


def test_dependency_proof_is_bound_to_parent_and_expiration(relay):
    module, _, _, token, grant, proof = relay
    assert module.verify_dependency(proof(), token, grant) == "https://gitlab.example/scm/acme/child.git"
    for overrides in ({"grant_sha256": "wrong"}, {"exp": grant.expires_at + 1},
                      {"exp": int(time.time()) - 1}, {"version": True}, {"aud": "other"}, {"extra": 1}):
        with pytest.raises(module.GitInvalidGrant):
            module.verify_dependency(proof(**overrides), token, grant)


@pytest.mark.parametrize("url", ["https://user:secret@gitlab.example/r.git", "file:///x.git",
    "https://gitlab.example/a/../x.git", "https://gitlab.example/a/%252e%252e/x.git",
    "https://gitlab.example/a/%252f/x.git", "https://gitlab.example/r.git?x=1",
    "https://gitlab.example/r.git#secret", "https://gitlab.example//r.git", "https://gitlab.example/r.git\n"])
def test_unsafe_dependency_urls_refused(relay, url):
    module, _, _, token, grant, proof = relay
    with pytest.raises(module.GitInvalidGrant):
        module.verify_dependency(proof(repository_url=url), token, grant)


def test_integration_credentials_stay_under_exact_origin_and_base(relay):
    module, root, _, _, _, _ = relay
    private = module._dependency_remote(root, "https://gitlab.example/scm/acme/child.git")
    assert private.authenticated
    assert private.repository["integration_id"] == 7
    assert private.remote["basic_auth_username"] == "oauth2"
    for url in ("https://gitlab.example/other/r.git", "https://gitlab.example:444/scm/r.git",
                "https://different.example/scm/r.git", "http://gitlab.example/scm/r.git"):
        assert not module._dependency_remote(root, url).authenticated


def test_private_other_host_requires_its_own_active_integration(relay):
    module, root, integrations, _, _, _ = relay
    integrations.append(SimpleNamespace(id=8, provider="gitlab", name="Other",
                        metadata={"base_url": "https://other.example", "domain_name": "other.example/team"}))
    result = module._dependency_remote(root, "https://other.example/team/child.git")
    assert result.authenticated
    assert result.repository["integration_id"] == 8
    integrations.pop(0)
    with pytest.raises(module.GitRemoteRefused):
        module._dependency_remote(root, "https://other.example/team/child.git")


def test_github_public_repo_does_not_receive_another_accounts_token(relay):
    module, root, integrations, _, _, _ = relay
    integrations[:] = [SimpleNamespace(id=7, provider="github", name="installed", metadata={})]
    assert module._dependency_remote(root, "https://github.com/installed/private.git").authenticated
    assert not module._dependency_remote(root, "https://github.com/another/public.git").authenticated

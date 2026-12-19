"""One current credential format across deployment, UI, storage and runtime."""

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from stoopwatch.config import ModelProfile
from stoopwatch.configuration import ProfileDraft, SettingsCipher
from stoopwatch.domain import StoopwatchError
from stoopwatch.providers import build_model, resolve_profile_credentials


def test_profiles_require_named_credential_fields(monkeypatch):
    monkeypatch.setenv("MODEL_FIXTURE_KEY", "fixture-secret")
    reference = {"kind": "env", "name": "MODEL_FIXTURE_KEY"}
    profile = ModelProfile(provider="openai", model="fixture", credentials={"api_key": reference})
    assert resolve_profile_credentials(profile) == {"api_key": "fixture-secret"}
    with pytest.raises(ValidationError):
        ModelProfile(provider="openai", model="fixture", api_key=reference)
    with pytest.raises(ValidationError):
        ProfileDraft(organization_id=41, profile={"provider": "openai", "model": "fixture"}, api_key="fixture-secret")


def test_current_envelope_binds_identity_and_rejects_single_key_format(monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", key.decode())
    cipher = SettingsCipher(SimpleNamespace(settings_encryption_key=None))
    credentials = {"aws_access_key_id": "fixture-access", "aws_secret_access_key": "fixture-secret"}
    encrypted = cipher.encrypt(41, "team", credentials)
    assert cipher.decrypt(41, "team", encrypted) == credentials
    assert "fixture-secret" not in encrypted
    monkeypatch.setenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(StoopwatchError, match="could not be decrypted"):
        SettingsCipher(SimpleNamespace(settings_encryption_key=None)).decrypt(41, "team", encrypted)
    for organization, name in ((42, "team"), (41, "other")):
        with pytest.raises(StoopwatchError, match="could not be decrypted"):
            cipher.decrypt(organization, name, encrypted)
    old = Fernet(key).encrypt(json.dumps({"organization_id": 41, "name": "team", "api_key": "old-secret"}).encode())
    with pytest.raises(StoopwatchError, match="could not be decrypted"):
        cipher.decrypt(41, "team", old)


def test_unauthenticated_profile_does_not_require_encryption(monkeypatch):
    monkeypatch.delenv("STOOPWATCH_SETTINGS_ENCRYPTION_KEY", raising=False)
    cipher = SettingsCipher(SimpleNamespace(settings_encryption_key=None))
    assert cipher.encrypt(41, "local", {}) == ""
    assert cipher.decrypt(41, "local", "") == {}


async def test_runtime_rejects_removed_top_level_key_without_calling_provider():
    with pytest.raises(StoopwatchError) as failure:
        await build_model({"provider": "openai", "model": "fixture", "api_key": "removed-key",
                           "context_window": 32000, "output_limit": 8000})
    assert failure.value.details["field_errors"]["credentials.api_key"]

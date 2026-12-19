"""SDK discovery controls UI availability and runtime profile admission together."""

import pytest

from stoopwatch import providers
from stoopwatch.config import ModelOptions
from stoopwatch.domain import StoopwatchError
from stoopwatch.provider_discovery import DiscoveredProvider, discover_providers


@pytest.fixture(autouse=True)
def fresh_registry():
    providers._registry.cache_clear()
    yield
    providers._registry.cache_clear()


def test_existing_profile_variants_keep_their_identity_and_aliases_do_not_duplicate_choices():
    catalog = {row['id']: row for row in providers.provider_catalog()}
    assert catalog['openai']['available']
    assert catalog['openai-compatible']['available']
    assert catalog['google-vertex']['available']
    assert catalog['google-vertex-express']['available']
    assert catalog['zai']['available']
    assert catalog['zai-coding-plan']['available']
    assert catalog['zai-coding-plan']['default_base_url'] == 'https://api.z.ai/api/coding/paas/v4'
    assert not {'OpenAI', 'openai-chat', 'openai-responses', 'google-cloud', 'gateway/openai'} & catalog.keys()
    assert len(catalog) == len(providers.provider_catalog())


def test_new_sdk_adapter_is_discovered_but_not_falsely_advertised_as_usable(monkeypatch):
    installed = discover_providers()
    future = DiscoveredProvider(class_key='FutureNative', names=('FutureNative', 'future-native'), argument_names=('api_key',))
    monkeypatch.setattr(providers, 'discover_providers', lambda: (*installed, future))
    row = next(row for row in providers.provider_catalog() if row['id'] == 'future-native')
    assert row['label'] == 'FutureNative'
    assert not row['available']
    assert 'runtime support' in row['unavailable_reason']
    with pytest.raises(StoopwatchError) as failure:
        ModelOptions(provider='future-native', model='anything')
    assert failure.value.details['field_errors']['provider'] == row['unavailable_reason']


def test_missing_sdk_extra_is_visible_and_rejected_before_execution(monkeypatch):
    installed = tuple(provider for provider in discover_providers() if 'openai' not in provider.names)
    monkeypatch.setattr(providers, 'discover_providers', lambda: installed)
    for identifier in ('openai', 'openai-compatible'):
        definition = providers.get_provider(identifier)
        assert not definition.available
        assert 'dependencies are not installed' in definition.unavailable_reason
        with pytest.raises(StoopwatchError):
            ModelOptions(provider=identifier, model='anything')
    assert providers.get_provider('anthropic').available


def test_base_install_can_describe_missing_agent_dependencies(monkeypatch):
    monkeypatch.setattr(providers, 'discover_providers', lambda: ())
    catalog = providers.provider_catalog()
    assert catalog
    assert not any(row['available'] for row in catalog)
    assert 'agent extra' in providers.get_provider('openai').unavailable_reason
    assert 'sign-in' in providers.get_provider('github-copilot').unavailable_reason


def test_gateway_only_offers_installed_upstreams_and_uses_an_available_default(monkeypatch):
    installed = tuple(provider for provider in discover_providers()
                      if 'anthropic' in provider.names or 'gateway/openai' in provider.names)
    monkeypatch.setattr(providers, 'discover_providers', lambda: installed)
    definition = providers.get_provider('gateway')
    assert definition.available
    field = next(field for field in definition.option_fields if field['name'] == 'upstream_provider')
    assert [option['value'] for option in field['options']] == ['anthropic']
    assert field['default'] == 'anthropic'
    assert definition.api_modes == ('chat',)
    ModelOptions(provider='gateway', model='m')
    with pytest.raises(StoopwatchError) as failure:
        ModelOptions(provider='gateway', model='m', provider_options={'upstream_provider': 'bedrock'})
    assert 'provider_options.upstream_provider' in failure.value.details['field_errors']

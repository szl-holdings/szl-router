import pytest
from router_control import app as module

@pytest.mark.parametrize("raw", [
    '{"providers":[],"providers":[]}',
    '{"providers":[{"id":"local-ollama","provider_type":"ollama_loopback","models":{"demo":"old","demo":"new"},"model_digests":{"demo":"' + 'a'*64 + '"},"enabled":true}]}',
])
def test_duplicate_registry_keys_fail_closed(monkeypatch, raw):
    monkeypatch.setenv("SZL_ROUTER_PROVIDERS_JSON", raw)
    monkeypatch.setenv("SZL_ROUTER_ENABLE_EGRESS", "0")
    settings = module.load_settings()
    assert settings.config_state == "INVALID_FAIL_CLOSED"
    assert not settings.registry.providers

def test_valid_empty_registry_remains_valid(monkeypatch):
    monkeypatch.setenv("SZL_ROUTER_PROVIDERS_JSON", '{"providers":[]}')
    assert module.load_settings().config_state == "VALIDATED"

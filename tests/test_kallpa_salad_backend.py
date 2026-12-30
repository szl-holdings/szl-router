# SPDX-License-Identifier: Apache-2.0
"""Config-selected SaladCloud serving backend (inference.a-11-oy.com router).

Laptop Ollama (box_gpu) stays the default and is the only ordinary Salad
call-time fallback. Salad is used only when SZL_ROUTER_BACKEND=salad, and a
Salad selection with a missing/blank key, missing model, or invalid URL fails
closed before any upstream is contacted. A selected direct salad:<model>
override has no fallback. All values here are synthetic; no network leaves the
process.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import szl_router.app as app_mod
from szl_router import core

MESSAGES = [{"role": "user", "content": "hello"}]
CHAT_OK = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop"}]}

SALAD_ENVS = ("SZL_ROUTER_BACKEND", "SZL_SALAD_SERVING_BASE_URL",
              "SZL_SALAD_SERVING_API_KEY", "SZL_SALAD_SERVING_MODEL",
              "SZL_SALAD_SERVING_AUTH_SCHEME")


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    envs = {e for p in core.PROVIDERS.values() for e in (p.base_url_env, p.key_env) if e}
    for e in envs | set(SALAD_ENVS) | {"SZL_ROUTER_TOKEN", "SZL_ROUTER_ALLOW_NO_AUTH"}:
        monkeypatch.delenv(e, raising=False)
    # Laptop Ollama armed exactly as the laptop launcher arms box_gpu.
    monkeypatch.setenv("A11OY_MODEL_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("A11OY_GPU_TOKEN", "placeholder")


@pytest.fixture()
def upstream(monkeypatch):
    calls = []
    behaviour = {"salad": "ok"}

    def fake_post(provider, payload, timeout):
        calls.append((provider.name, payload["model"], core._upstream_headers(provider)))
        if provider.name == "salad" and behaviour["salad"] == "fail":
            raise OSError("salad down")
        return dict(CHAT_OK)

    monkeypatch.setattr(core, "_post_chat", fake_post)
    return calls, behaviour


def arm_salad(monkeypatch, url="https://salad-serving.example.salad.cloud"):
    monkeypatch.setenv("SZL_ROUTER_BACKEND", "salad")
    monkeypatch.setenv("SZL_SALAD_SERVING_BASE_URL", url)
    monkeypatch.setenv("SZL_SALAD_SERVING_API_KEY", "synthetic-salad-key")
    monkeypatch.setenv("SZL_SALAD_SERVING_MODEL", "szl-salad-model")


def test_default_backend_is_laptop_and_routes_unchanged(upstream):
    calls, _ = upstream
    assert core.selected_backend() == "laptop"
    result = core.chat("szl-large", MESSAGES)
    assert result["x_szl_provenance"]["provider"] == "box_gpu"
    assert [c[0] for c in calls] == ["box_gpu"]


def test_salad_env_present_but_not_selected_never_routes_to_salad(upstream, monkeypatch):
    calls, _ = upstream
    monkeypatch.setenv("SZL_SALAD_SERVING_BASE_URL", "https://x.example.salad.cloud")
    monkeypatch.setenv("SZL_SALAD_SERVING_API_KEY", "synthetic-salad-key")
    monkeypatch.setenv("SZL_SALAD_SERVING_MODEL", "szl-salad-model")
    core.chat("szl-large", MESSAGES)
    assert [c[0] for c in calls] == ["box_gpu"]


def test_direct_salad_override_refused_unless_selected(upstream):
    calls, _ = upstream
    with pytest.raises(core.BackendConfigError):
        core.chat("salad:anything", MESSAGES)
    assert calls == []


def test_selected_salad_goes_first_with_salad_api_key_header(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch)
    result = core.chat("szl-large", MESSAGES)
    prov = result["x_szl_provenance"]
    assert prov["provider"] == "salad"
    assert prov["upstream_model"] == "szl-salad-model"
    assert prov["sovereign"] is False
    assert prov["tier"] == "salad-serving"
    assert prov["cost"]["amount_usd"] is None
    name, model, headers = calls[0]
    assert (name, model) == ("salad", "szl-salad-model")
    assert headers.get("Salad-Api-Key") == "synthetic-salad-key"
    assert "Authorization" not in headers


@pytest.mark.parametrize("raw_url,normalized", [
    ("https://salad-serving.example.salad.cloud",
     "https://salad-serving.example.salad.cloud/v1"),
    ("https://salad-serving.example.salad.cloud///",
     "https://salad-serving.example.salad.cloud/v1"),
    ("https://salad-serving.example.salad.cloud/v1",
     "https://salad-serving.example.salad.cloud/v1"),
    ("https://salad-serving.example.salad.cloud/v1///",
     "https://salad-serving.example.salad.cloud/v1"),
])
def test_base_url_contract_is_shared_by_chat_and_probe(monkeypatch, raw_url, normalized):
    arm_salad(monkeypatch, url=raw_url)
    seen = {}

    def fake_post(provider, payload, timeout):
        # _post_chat builds {provider.base_url()}/chat/completions.
        seen["chat_base"] = provider.base_url()
        return dict(CHAT_OK)

    monkeypatch.setattr(core, "_post_chat", fake_post)
    core.chat("szl-large", MESSAGES)
    assert seen["chat_base"] == normalized

    class Resp:
        status = 200

        def read(self, n=-1):
            return b'{"object":"list","data":[{"id":"szl-salad-model"}]}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout):
        seen["probe_url"] = req.full_url
        return Resp()

    monkeypatch.setattr(core._NO_REDIRECT_OPENER, "open", fake_open)
    out = core.probe_salad_upstream()
    assert out["verdict"] == "OK"
    assert seen["probe_url"] == normalized + "/models"


@pytest.mark.parametrize("url", [
    "https://synthetic-user@salad-serving.example.salad.cloud",
    "https://synthetic-user:synthetic-password@salad-serving.example.salad.cloud/v1",
])
def test_salad_url_userinfo_fails_closed(upstream, monkeypatch, url):
    calls, _ = upstream
    arm_salad(monkeypatch, url=url)
    with pytest.raises(core.BackendConfigError) as raised:
        core.chat("szl-large", MESSAGES)
    assert "must not embed credentials" in str(raised.value)
    assert calls == []


@pytest.mark.parametrize("url", [
    "https://salad-serving.example.salad.cloud/v2",
    "https://salad-serving.example.salad.cloud/v1?tenant=synthetic",
    "https://salad-serving.example.salad.cloud/v1#fragment",
])
def test_salad_url_path_query_and_fragment_fail_closed(upstream, monkeypatch, url):
    calls, _ = upstream
    arm_salad(monkeypatch, url=url)
    with pytest.raises(core.BackendConfigError) as raised:
        core.chat("szl-large", MESSAGES)
    assert "SZL_SALAD_SERVING_BASE_URL" in str(raised.value)
    assert calls == []


def test_salad_failure_falls_back_to_laptop_ollama(upstream, monkeypatch):
    calls, behaviour = upstream
    behaviour["salad"] = "fail"
    arm_salad(monkeypatch)
    result = core.chat("szl-large", MESSAGES)
    assert result["x_szl_provenance"]["provider"] == "box_gpu"
    assert [c[0] for c in calls] == ["salad", "box_gpu"]
    trail = [(a["provider"], a["ok"]) for a in result["x_szl_provenance"]["attempts"]]
    assert ("salad", False) in trail and ("box_gpu", True) in trail


def test_salad_fallback_selection_excludes_grid_and_paid_routes(monkeypatch):
    arm_salad(monkeypatch)
    routes = [
        ("box_gpu", "laptop-model"),
        ("nvidia_gpu", "rented-sovereign-model"),
        ("groq", "grid-model"),
        ("openai", "paid-model"),
    ]
    assert core.apply_backend_selection("szl-large", routes) == [
        ("salad", "szl-salad-model"),
        ("box_gpu", "laptop-model"),
    ]


def test_selected_direct_salad_override_keeps_model_and_has_no_fallback(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch)
    direct_routes = [("salad", "override-model")]
    assert core.apply_backend_selection("salad:override-model", direct_routes) == direct_routes

    result = core.chat("salad:override-model", MESSAGES)
    assert result["x_szl_provenance"]["provider"] == "salad"
    assert result["x_szl_provenance"]["upstream_model"] == "override-model"
    assert [(c[0], c[1]) for c in calls] == [("salad", "override-model")]


@pytest.mark.parametrize("missing", ["SZL_SALAD_SERVING_BASE_URL",
                                     "SZL_SALAD_SERVING_API_KEY",
                                     "SZL_SALAD_SERVING_MODEL"])
def test_selected_salad_missing_config_fails_closed(upstream, monkeypatch, missing):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.delenv(missing)
    with pytest.raises(core.BackendConfigError) as raised:
        core.chat("szl-large", MESSAGES)
    assert missing in str(raised.value)
    assert calls == []  # laptop fallback NOT used when Salad is misconfigured


@pytest.mark.parametrize("blank_key", ["", " ", "   ", "\t", "\r\n"])
def test_selected_salad_blank_api_key_fails_closed_and_probe_makes_no_call(
        upstream, monkeypatch, blank_key):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.setenv("SZL_SALAD_SERVING_API_KEY", blank_key)

    def boom(*a, **k):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(core._NO_REDIRECT_OPENER, "open", boom)
    with pytest.raises(core.BackendConfigError) as raised:
        core.chat("szl-large", MESSAGES)
    assert "SZL_SALAD_SERVING_API_KEY unset" in str(raised.value)
    assert calls == []
    state = core.salad_backend_state()["salad"]
    assert state["configured"] is False
    assert state["key_set"] is False
    assert core.probe_salad_upstream()["verdict"] == "NOT_CONFIGURED"


def test_selected_salad_http_url_fails_closed(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch, url="http://salad-serving.example.salad.cloud")
    with pytest.raises(core.BackendConfigError):
        core.chat("szl-large", MESSAGES)
    assert calls == []


@pytest.mark.parametrize("url", [
    "https://[::1",  # urlsplit itself raises ValueError
    "https://salad-serving.example.salad.cloud:not-a-port/v1",
    "https://salad-serving.example.salad.cloud:70000/v1",
    "https://:443/v1",  # missing hostname
    "https://bad host.salad.cloud/v1",
])
def test_malformed_salad_url_is_config_error_not_call_time_fallback(
        upstream, monkeypatch, url):
    calls, _ = upstream
    arm_salad(monkeypatch, url=url)
    with pytest.raises(core.BackendConfigError) as raised:
        core.chat("szl-large", MESSAGES)
    assert "SZL_SALAD_SERVING_BASE_URL" in str(raised.value)
    assert calls == []
    assert core.salad_backend_state()["salad"]["configured"] is False


def test_probe_malformed_salad_url_is_not_configured_and_makes_no_call(monkeypatch):
    arm_salad(
        monkeypatch,
        url="https://salad-serving.example.salad.cloud:not-a-port/v1",
    )

    def boom(*a, **k):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(core._NO_REDIRECT_OPENER, "open", boom)
    out = core.probe_salad_upstream()
    assert out["configured"] is False
    assert out["verdict"] == "NOT_CONFIGURED"
    assert out["http_status"] is None


def test_unknown_backend_selector_fails_closed(upstream, monkeypatch):
    calls, _ = upstream
    monkeypatch.setenv("SZL_ROUTER_BACKEND", "massed")
    with pytest.raises(core.BackendConfigError):
        core.chat("szl-large", MESSAGES)
    assert calls == []


def test_backend_state_reports_names_not_values(monkeypatch):
    arm_salad(monkeypatch)
    state = core.salad_backend_state()
    text = repr(state)
    assert "synthetic-salad-key" not in text
    assert "salad-serving.example" not in text
    assert state["selected"] == "salad"
    assert state["salad"]["configured"] is True
    assert state["salad"]["key_env"] == "SZL_SALAD_SERVING_API_KEY"


@pytest.fixture()
def client():
    with TestClient(app_mod.app) as c:
        yield c


def test_http_chat_stays_closed_without_router_token_even_with_salad(client, monkeypatch, upstream):
    calls, _ = upstream
    arm_salad(monkeypatch)
    r = client.post("/v1/chat/completions",
                    json={"model": "szl-large", "messages": MESSAGES})
    assert r.status_code == 503
    assert calls == []


def test_http_misconfigured_salad_is_502_with_reason(client, monkeypatch, upstream):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.delenv("SZL_SALAD_SERVING_API_KEY")
    monkeypatch.setenv("SZL_ROUTER_TOKEN", "synthetic-router-token")
    r = client.post("/v1/chat/completions",
                    json={"model": "szl-large", "messages": MESSAGES},
                    headers={"Authorization": "Bearer synthetic-router-token"})
    assert r.status_code == 502
    assert "not configured" in r.json()["error"]["message"]
    assert calls == []


def test_http_malformed_salad_url_is_502_without_fallback(client, monkeypatch, upstream):
    calls, _ = upstream
    arm_salad(
        monkeypatch,
        url="https://salad-serving.example.salad.cloud:invalid/v1",
    )
    monkeypatch.setenv("SZL_ROUTER_TOKEN", "synthetic-router-token")
    r = client.post("/v1/chat/completions",
                    json={"model": "szl-large", "messages": MESSAGES},
                    headers={"Authorization": "Bearer synthetic-router-token"})
    assert r.status_code == 502
    assert "SZL_SALAD_SERVING_BASE_URL" in r.json()["error"]["message"]
    assert calls == []


def test_backend_health_config_view_is_open_and_probe_needs_token(client, monkeypatch):
    arm_salad(monkeypatch)
    r = client.get("/healthz/backends")
    assert r.status_code == 200
    body = r.json()
    assert body["selected"] == "salad"
    assert body["salad_probe"] == {"verdict": "NOT_PROBED"}
    assert "synthetic-salad-key" not in r.text
    r = client.get("/healthz/backends?probe=1")
    assert r.status_code == 503  # router token unset -> fail closed


def test_probe_reports_model_listed(monkeypatch):
    arm_salad(monkeypatch)
    seen = {}

    class Resp:
        status = 200

        def read(self, n=-1):
            return b'{"object":"list","data":[{"id":"szl-salad-model"}]}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return Resp()

    monkeypatch.setattr(core._NO_REDIRECT_OPENER, "open", fake_urlopen)
    out = core.probe_salad_upstream()
    assert out["verdict"] == "OK"
    assert out["model_listed"] is True
    assert seen["url"].endswith("/v1/models")
    assert seen["headers"].get("salad-api-key") == "synthetic-salad-key"
    assert "synthetic-salad-key" not in repr(out)


def test_probe_not_configured_makes_no_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(core._NO_REDIRECT_OPENER, "open", boom)
    assert core.probe_salad_upstream()["verdict"] == "NOT_CONFIGURED"


def test_bearer_auth_scheme_sends_authorization_not_salad_api_key(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.setenv("SZL_SALAD_SERVING_AUTH_SCHEME", "bearer")
    result = core.chat("szl-large", MESSAGES)
    assert result["x_szl_provenance"]["provider"] == "salad"
    name, model, headers = calls[0]
    assert (name, model) == ("salad", "szl-salad-model")
    assert headers.get("Authorization") == "Bearer synthetic-salad-key"
    assert "Salad-Api-Key" not in headers


def test_explicit_salad_api_key_scheme_keeps_default_header(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.setenv("SZL_SALAD_SERVING_AUTH_SCHEME", "salad-api-key")
    core.chat("szl-large", MESSAGES)
    headers = calls[0][2]
    assert headers.get("Salad-Api-Key") == "synthetic-salad-key"
    assert "Authorization" not in headers


def test_unknown_auth_scheme_fails_closed_before_upstream(upstream, monkeypatch):
    calls, _ = upstream
    arm_salad(monkeypatch)
    monkeypatch.setenv("SZL_SALAD_SERVING_AUTH_SCHEME", "basic")
    with pytest.raises(core.BackendConfigError):
        core.chat("szl-large", MESSAGES)
    assert calls == []

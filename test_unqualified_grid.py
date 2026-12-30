"""Offline regressions for cloud pricing/quota qualification in the legacy router."""

import os
import unittest
from unittest.mock import patch

from szl_router import core


MESSAGES = [{"role": "user", "content": "hello"}]


class UnqualifiedGridTests(unittest.TestCase):
    def setUp(self):
        # Isolate every provider key/URL and replace all transport with stubs.
        names = {name for provider in core.PROVIDERS.values()
                 for name in (provider.base_url_env, provider.key_env, provider.enable_env)
                 if name}
        names.add("SZL_RECEIPT_SINK")
        self.saved_env = {name: os.environ.get(name) for name in names}
        for name in names:
            os.environ.pop(name, None)
        self.old_post_chat = core._post_chat
        self.old_post_embeddings = core._post_embeddings
        self.old_emit_receipt = core._emit_route_receipt
        self.calls = []

        def chat_stub(provider, payload, timeout):
            self.calls.append(("chat", provider.name, payload["model"]))
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

        def embed_stub(provider, payload, timeout):
            self.calls.append(("embed", provider.name, payload["model"]))
            return {"data": [{"index": 0, "embedding": [0.5]}]}

        core._post_chat = chat_stub
        core._post_embeddings = embed_stub
        core._emit_route_receipt = lambda **kwargs: None
        core.embed_cache_clear()

    def tearDown(self):
        core._post_chat = self.old_post_chat
        core._post_embeddings = self.old_post_embeddings
        core._emit_route_receipt = self.old_emit_receipt
        core.embed_cache_clear()
        for name, value in self.saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_armed_cloud_override_has_unknown_cost_and_never_calls_upstream(self):
        cases = (("zhipu", "vendor/paid-model"),
                 ("siliconflow", "vendor/paid-model"),
                 ("groq", "vendor/paid-model"),
                 ("openrouter", "vendor/model:free"))
        for name, model in cases:
            with self.subTest(name=name):
                provider = core.PROVIDERS[name]
                os.environ[provider.key_env] = "synthetic-key"
                self.assertEqual(core.resolve_routes(f"{name}:{model}"), [(name, model)])
                self.assertEqual(core._tier_of(provider), "unqualified-grid")
                cost = core._cost_detail(provider, {}, model)
                self.assertIsNone(cost["amount_usd"])
                self.assertEqual(cost["tier"], "unqualified-grid")
                self.assertIn("unverified", cost["basis"])
                with self.assertRaises(core.RouterError) as raised:
                    core.chat(f"{name}:{model}", MESSAGES)
                self.assertEqual(len(raised.exception.attempts), 1)
                self.assertIn("unqualified", raised.exception.attempts[0].error)
                self.assertEqual(self.calls, [])
                os.environ.pop(provider.key_env, None)

    def test_cloud_embeddings_never_read_cache_or_call_upstream(self):
        old_get = core._embed_cache_get
        def forbidden_cache_read(key):
            self.fail("cloud cache read")
        core._embed_cache_get = forbidden_cache_read
        try:
            for name in ("zhipu", "siliconflow", "moonshot"):
                with self.subTest(name=name):
                    provider = core.PROVIDERS[name]
                    os.environ[provider.key_env] = "synthetic-key"
                    with self.assertRaises(core.RouterError) as raised:
                        core.embed(f"{name}:vendor/model", "hello")
                    self.assertEqual(len(raised.exception.attempts), 1)
                    self.assertIn("unqualified", raised.exception.attempts[0].error)
                    self.assertEqual(self.calls, [])
                    os.environ.pop(provider.key_env, None)
        finally:
            core._embed_cache_get = old_get

    def test_extra_cannot_replace_priced_model_or_messages(self):
        for extra in ({"model": "different-model"},
                      {"messages": [{"role": "user", "content": "different"}]}):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, "cannot override"):
                    core.chat("box_gpu:original-model", MESSAGES, extra=extra)
                self.assertEqual(self.calls, [])

    def test_status_and_fabric_do_not_promote_armed_cloud_key(self):
        provider = core.PROVIDERS["zhipu"]
        os.environ[provider.key_env] = "synthetic-key"
        status = core.status()
        zhipu = next(row for row in status["providers"] if row["provider"] == "zhipu")
        self.assertTrue(zhipu["available"])  # Local key/URL presence only.
        self.assertEqual(zhipu["tier"], "unqualified-grid")
        fabric = core.fabric_status(include_harvest=False, allow_network=False)
        self.assertEqual(fabric["routes_armed"], 0)
        self.assertEqual(fabric["posture"], "red")
        self.assertEqual(fabric["ladder"]["tier_2_free_grid_faucets"]["providers"], [])
        candidates = fabric["ladder"]["unqualified_grid_candidates"]
        self.assertEqual(candidates["status"], "blocked")
        self.assertTrue(any(row["provider"] == "zhipu" and not row["armed"]
                            for row in candidates["providers"]))

    def test_unqualified_cloud_does_not_hide_cooling_sovereign(self):
        box = core.PROVIDERS["box_gpu"]
        cloud = core.PROVIDERS["zhipu"]
        os.environ[box.base_url_env] = "http://fake-gpu.invalid/v1"
        os.environ[box.key_env] = "synthetic-key"
        os.environ[cloud.key_env] = "synthetic-key"
        self.assertFalse(core._warm_candidate_later(
            [("box_gpu", "model"), ("zhipu", "model")], 1))
        result = core.chat("box_gpu:model", MESSAGES)
        self.assertEqual(result["x_szl_provenance"]["tier"], "sovereign")
        self.assertEqual(result["x_szl_provenance"]["cost"]["amount_usd"], 0.0)
        self.assertEqual(self.calls, [("chat", "box_gpu", "model")])

    def test_paid_candidate_never_displaces_last_configured_gpu(self):
        # Regression: a configured Moonshot key used to skip the GPU and
        # then fail the only remaining route for lack of a token ceiling.
        box = core.PROVIDERS["box_gpu"]
        with patch.dict(os.environ, {
            core.BACKEND_ENV: "laptop",
            box.base_url_env: "http://127.0.0.1:1/v1",
            box.key_env: "test-only",
            core.PROVIDERS["moonshot"].key_env: "test-only",
        }), patch.object(core, "_cooldown_remaining",
                         side_effect=lambda name: 5 if name == "box_gpu" else 0), \
             patch.object(core, "_clear_cooldown"), \
             patch.object(core.spend_guard, "reserve_call",
                          side_effect=AssertionError("unexpected paid reservation")):
            for ceiling in (None, 12):
                result = core.chat("szl-large", MESSAGES, max_tokens=ceiling)
                self.assertEqual(result["x_szl_provenance"]["provider"], "box_gpu")
            self.assertEqual(self.calls, [("chat", "box_gpu", "llama3.1:8b")] * 2)

    def test_warm_lookahead_skips_paid_but_keeps_scanning(self):
        paid = ("moonshot", "kimi-k3.1-pro")
        gpu = ("box_gpu", "demo")
        box = core.PROVIDERS["box_gpu"]
        with patch.dict(os.environ, {
            core.PROVIDERS["moonshot"].key_env: "test-only",
            box.base_url_env: "http://127.0.0.1:1/v1",
            box.key_env: "test-only",
        }), patch.object(core, "_cooldown_remaining", return_value=0) as remaining:
            self.assertFalse(core._warm_candidate_later([paid], 0))
            self.assertTrue(core._warm_candidate_later([paid, gpu], 0))
            self.assertFalse(core._warm_candidate_later([gpu, paid], 1))
            remaining.return_value = 10
            self.assertFalse(core._warm_candidate_later([paid, gpu], 0))
        self.assertEqual(self.calls, [])

    def test_declared_policy_is_per_model_and_does_not_authorize_inference(self):
        with patch.dict(os.environ, {
            core.PROVIDERS["nemotron_hf_router"].key_env: "test-only",
            core.PROVIDERS["nvidia_nim"].key_env: "test-only",
        }), patch.object(core.spend_guard, "reserve_call",
                         side_effect=AssertionError("status must not reserve")):
            status = core.status()
            policies = status["declared_chat_policy"]
            for name, routes in status["logical_models"].items():
                self.assertEqual([(r["provider"], r["upstream_model"]) for r in policies[name]],
                                 list(routes))
            self.assertEqual([r["policy"] for r in policies["szl-nemotron"]],
                             ["BLOCKED", "BLOCKED"])
            self.assertEqual([r["policy"] for r in policies["szl-nemokimi"]],
                             ["BLOCKED", "RESERVATION_REQUIRED"])
            self.assertEqual(policies["szl-large"][0]["policy"], "NO_RESERVATION_REQUIRED")
            self.assertEqual(core._chat_policy("unknown"), "BLOCKED")
            self.assertTrue(all(p["inference_readiness"] == "NOT_PROBED"
                                for p in status["providers"]))
            self.assertNotIn("test-only", str(status))
            self.assertEqual(self.calls, [])

    def test_paid_routes_fail_closed_before_advisory_ledger_or_transport(self):
        provider = core.PROVIDERS["moonshot"]
        os.environ[provider.key_env] = "synthetic-key"

        with patch.object(core.spend_guard, "allow", side_effect=AssertionError("advisory preflight used")), \
             patch.object(core.spend_guard, "record", side_effect=AssertionError("advisory ledger used")):
            for model in ("moonshot:kimi-k2.5", "szl-large"):
                with self.subTest(model=model):
                    with self.assertRaises(core.RouterError) as raised:
                        core.chat(model, MESSAGES)
                    paid_attempts = [a for a in raised.exception.attempts if a.provider == "moonshot"]
                    # szl-large lists TWO moonshot rows since 2026-11-19: the
                    # still-blocked kimi-k2.5 (paid-grid) and the
                    # owner-qualified kimi-k3.1-pro, which refuses here ONLY
                    # because this request carries no max_tokens ceiling; a
                    # direct provider:model override still reports exactly one.
                    self.assertEqual(len(paid_attempts), 2 if model == "szl-large" else 1)
                    self.assertIn("pricing/reservation unqualified", paid_attempts[0].error)
                    if model == "szl-large":
                        self.assertIn("pricing/reservation refused", paid_attempts[1].error)
        self.assertEqual(self.calls, [])
        self.assertFalse(core._warm_candidate_later([("moonshot", "kimi-k2.5")], 0))
        status = next(row for row in core.status()["providers"] if row["provider"] == "moonshot")
        self.assertTrue(status["available"])  # Key/URL presence, not route admission.
        self.assertEqual(status["tier"], "paid-grid")
        self.assertIn("blocked", status["note"])
        fabric = core.fabric_status(include_harvest=False, allow_network=False)
        self.assertEqual(fabric["routes_armed"], 0)
        self.assertEqual(fabric["posture"], "red")
        self.assertFalse(fabric["ladder"]["tier_3_paid_grid"]["providers"][0]["armed"])
        self.assertIn("blocked", fabric["ladder"]["tier_3_paid_grid"]["what"])
        self.assertTrue(all(not row["armed"] for row in
                            fabric["ladder"]["unqualified_grid_candidates"]["providers"]))
        with patch.object(core.spend_guard, "_read_entries", return_value=[]), \
             patch.object(core.spend_guard, "kill_engaged", return_value=False):
            self.assertFalse(core.spend_guard.state()["armed"])


if __name__ == "__main__":
    unittest.main()

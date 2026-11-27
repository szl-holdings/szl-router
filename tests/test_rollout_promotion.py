"""Plan item #3: weighted stable/canary routing, shadow mirror, promotion/rollback."""
import asyncio
import json
import threading

import httpx
import pytest

from router_control import promotion as pr
from szl_router import app as app_mod
from szl_router import rollout as ro

NOW = 1_800_000_000.0


def _plan(**kw):
    base = {"stable": "szl-fast", "canary": "szl-large"}
    base.update(kw)
    return ro.plan_from_mapping("szl-fast", base)


# ---- rollout ---------------------------------------------------------------

def test_defaults_shadow_off_and_one_percent():
    p = _plan()
    assert p.shadow is False and p.mirror_target is None
    assert p.canary_weight_pct == 1.0


def test_weight_split_close_to_target():
    r = ro.Rollout({"szl-fast": _plan(canary_weight_pct=10.0)})
    arms = [r.select("szl-fast", request_id=f"req-{i}").arm for i in range(20000)]
    share = arms.count("canary") / len(arms)
    assert 0.09 < share < 0.11


def test_sticky_per_tenant_and_monotone_weights():
    r = ro.Rollout({"szl-fast": _plan(canary_weight_pct=1.0)})
    tenants = [f"tenant-{i}" for i in range(3000)]
    first = {t: r.select("szl-fast", tenant_id=t, request_id="x").arm for t in tenants}
    again = {t: r.select("szl-fast", tenant_id=t, request_id="y").arm for t in tenants}
    assert first == again  # tenant id wins over request id
    r.set_canary_weight("szl-fast", 10.0)
    later = {t: r.select("szl-fast", tenant_id=t).arm for t in tenants}
    assert all(later[t] == "canary" for t, a in first.items() if a == "canary")


def test_zero_weight_and_kill_switch_route_stable(monkeypatch):
    r = ro.Rollout({"szl-fast": _plan(canary_weight_pct=0.0)})
    assert all(r.select("szl-fast", request_id=str(i)).arm == "stable" for i in range(2000))
    r.set_canary_weight("szl-fast", 100.0)
    monkeypatch.setenv(ro.ENV_KILL, "1")
    s = r.select("szl-fast", request_id="a")
    assert s.arm == "stable" and s.reason == "kill_switch"


def test_no_plan_passthrough():
    s = ro.Rollout({}).select("szl-coder", request_id="a")
    assert s.target == "szl-coder" and s.reason == "no_plan"


@pytest.mark.parametrize("bad", [
    {"stable": ""}, {"stable": "a", "canary_weight_pct": 101},
    {"stable": "a", "canary_weight_pct": float("nan")},
    {"stable": "a", "canary_weight_pct": True},
    {"stable": "a", "shadow": "yes"}, {"stable": "a", "shadow": True},
    {"stable": "a", "surprise": 1},
])
def test_malformed_plans_rejected(bad):
    with pytest.raises(ro.RolloutConfigError):
        ro.plan_from_mapping("r", bad)


def test_load_plans_file(tmp_path):
    f = tmp_path / "rollout.json"
    f.write_text(json.dumps({"routes": {"szl-fast": {"stable": "szl-fast",
                                                     "canary": "szl-large"}}}))
    plans = ro.load_plans(str(f))
    assert plans["szl-fast"].canary_weight_pct == 1.0
    assert ro.load_plans("") == {}


def test_shadow_mirror_is_fire_and_forget():
    gate = threading.Event()
    seen = []

    def slow_fail(target, payload):
        gate.wait(2)
        raise RuntimeError("shadow upstream down")

    m = ro.ShadowMirror(slow_fail, observer=seen.append)
    assert m.mirror("szl-large", {"messages": []}) is None  # returns immediately
    gate.set()
    m.join()
    assert m.stats.errors == 1 and m.stats.ok == 0
    assert seen and "body" not in seen[0] and seen[0]["ok"] is False


def test_shadow_mirror_bounded():
    gate = threading.Event()
    m = ro.ShadowMirror(lambda t, p: gate.wait(2), max_inflight=2)
    for _ in range(5):
        m.mirror("szl-large", {})
    assert m.stats.dropped == 3
    gate.set()
    m.join()


# ---- app wiring ------------------------------------------------------------

def _post(body, headers=None):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app),
                                     base_url="http://t") as c:
            return await c.post("/v1/chat/completions", json=body, headers=headers or {})
    return asyncio.run(go())


@pytest.fixture
def stub(monkeypatch):
    calls = []

    def fake_chat(model, messages, **k):
        calls.append(model)
        return {"choices": [{"index": 0, "message": {"role": "assistant",
                                                       "content": f"from {model}"}}],
                "x_szl_provenance": {}}
    monkeypatch.setattr(app_mod.core, "chat", fake_chat)
    monkeypatch.setattr(app_mod.receipts, "build_envelope", lambda **kw: None)
    monkeypatch.delenv("SZL_ROUTER_TOKEN", raising=False)
    return calls


def test_app_unchanged_without_plan(stub, monkeypatch):
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout({}))
    r = _post({"model": "szl-fast", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and "x-szl-rollout" not in r.headers
    assert stub == ["szl-fast"]


def test_app_canary_arm_and_shadow_never_returned(stub, monkeypatch):
    plan = _plan(canary_weight_pct=100.0, shadow=True, shadow_target="szl-coder")
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout({"szl-fast": plan}))
    mirrored = []
    shadow = ro.ShadowMirror(lambda t, p: mirrored.append(t) or {"choices": "SHADOW"})
    monkeypatch.setattr(app_mod, "_SHADOW", shadow)
    r = _post({"model": "szl-fast", "messages": [{"role": "user", "content": "hi"}]},
              {"x-szl-tenant": "acme"})
    shadow.join()
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "from szl-large"
    assert json.loads(r.headers["x-szl-rollout"])["arm"] == "canary"
    assert mirrored == ["szl-coder"] and "SHADOW" not in r.text


# ---- promotion -------------------------------------------------------------

def _ev(c_err=2, n=1000, c_p95=900.0, s_p95=800.0, delta=0.0, hn=300, age=10.0, **kw):
    return pr.Evidence(
        route="szl-fast",
        stable=pr.ArmStats(requests=n * 10, errors=n * 10 // 500, p95_ms=s_p95,
                           refusal_rate=0.05),
        canary=pr.ArmStats(requests=n, errors=c_err, p95_ms=c_p95, refusal_rate=0.05),
        heldout_delta=delta, heldout_samples=hn, observed_at=NOW - age, source="test", **kw)


def test_healthy_holds_at_one_percent_without_named_yes():
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev(), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and c.stage_pct == 1.0
    assert d.reasons == ["needs_named_approval:stage_10pct"]


def test_promotes_through_stages_when_allowed():
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    verdicts = [c.evaluate(_ev(), now=NOW).verdict for _ in range(4)]
    assert verdicts[:3] == [pr.VERDICT_PROMOTE] * 3
    assert c.state == pr.STATE_PROMOTED and c.stage_pct == 100.0


@pytest.mark.parametrize("ev,key", [
    (dict(c_err=60), "error_rate"),
    (dict(c_p95=20000.0), "p95_latency"),
    (dict(c_p95=1500.0), "p95_latency"),
    (dict(delta=-0.05), "heldout_delta"),
])
def test_slo_breach_rolls_back_and_actuates(ev, key):
    r = ro.Rollout({"szl-fast": _plan(canary_weight_pct=1.0)})
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev(**ev), now=NOW)
    assert d.verdict == pr.VERDICT_ROLLBACK and f"slo_breach:{key}" in d.reasons
    assert pr.apply_decision(d, r) == 0.0
    assert r.plans()["szl-fast"].canary_weight_pct == 0.0
    # latched until a human resets
    assert c.evaluate(_ev(), now=NOW).verdict == pr.VERDICT_HOLD
    c.reset()
    assert c.state == pr.STATE_CANARY


def test_rollback_needs_fewer_samples_than_promotion():
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev(n=60, c_err=10), now=NOW)  # 16.7% errors on 60 requests
    assert d.verdict == pr.VERDICT_ROLLBACK


@pytest.mark.parametrize("ev", [
    dict(n=100, c_err=0),        # under min_samples_promote, no breach
    dict(hn=10),                 # held-out too small
    dict(delta=None),            # held-out missing
    dict(delta=float("nan")),
    dict(age=10_000.0),          # stale
])
def test_unknown_evidence_never_promotes(ev):
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(_ev(**ev), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and c.stage_pct == 1.0
    assert any(r.startswith("unknown:") for r in d.reasons)


def test_stale_breach_does_not_roll_back_or_promote():
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev(c_err=500, age=10_000.0), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD


def test_decision_records_hash_chain():
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    for _ in range(3):
        c.evaluate(_ev(), now=NOW)
    assert pr.verify_chain(c.history)
    assert c.history[0].signature == "UNSIGNED" and c.history[1].prev_sha256 == c.history[0].sha256
    c.history[1].reasons.append("tampered")
    assert not pr.verify_chain(c.history)


def test_route_mismatch_rejected():
    with pytest.raises(ValueError):
        pr.PromotionController("other").evaluate(_ev(), now=NOW)

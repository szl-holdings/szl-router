"""ADR-0018 #3: router_control publishes a versioned, hashed plan; szl_router executes it.

Sections map to the ADR-0018 requirements:
  (1) versioned hashed plan from router_control   -> test_plan_*
  (2) data plane never reads $SZL_ROLLOUT_CONFIG  -> test_data_plane_*
  (3) fail to stable                              -> test_fail_to_stable_*
  (4) sticky salted routing                       -> test_sticky_*
  (5) rollback latch                              -> test_latch_*
  (6) shadow off by default                       -> test_shadow_*
plus promotion/auto-rollback controller tests.
"""
import asyncio
import json
import pathlib
import threading

import httpx
import pytest

from router_control import promotion as pr
from router_control import rollout_plan as rp
from szl_router import app as app_mod
from szl_router import rollout as ro

NOW = 1_800_000_000.0
REPO = pathlib.Path(__file__).resolve().parents[1]


def _publisher(weight=1.0, **kw):
    kw.setdefault("clock", lambda: NOW)
    pub = rp.PlanPublisher(**kw)
    pub.set_route("szl-fast", stable="szl-fast", canary="szl-large",
                  canary_weight_pct=weight,
                  approved_by="test" if weight > pub.max_auto_stage_pct else None)
    return pub


class Box:
    """Mutable in-memory plan source standing in for the published file."""

    def __init__(self, doc=None):
        self.raw = None if doc is None else rp.canonical_bytes(doc)
        self.fail = False

    def set(self, doc):
        self.raw = None if doc is None else rp.canonical_bytes(doc)

    def __call__(self):
        if self.fail:
            raise OSError("router_control unreachable")
        return self.raw


def _rollout(box, now=NOW):
    return ro.Rollout(ro.PlanConsumer(box, clock=lambda: now, refresh_interval_s=0.0))


def _arms(r, n=2000, now=NOW, route="szl-fast"):
    return [r.select(route, caller_key=f"r:{i}", now=now) for i in range(n)]


# ---- (1) versioned, hashed plan published by router_control ----------------

def test_plan_contract_fields_and_hash():
    pub = _publisher()
    doc = pub.build(now=NOW)
    assert set(doc) == {"schema", "plan_id", "version", "issued_at", "ttl_s", "salt",
                        "routes", "sha256"}
    assert doc["schema"] == ro.PLAN_SCHEMA == rp.PLAN_SCHEMA
    assert doc["version"] == 1 and doc["ttl_s"] == rp.DEFAULT_TTL_S
    assert doc["sha256"] == rp.plan_sha256(doc) == ro.plan_sha256(doc)
    v = ro.verify_plan(doc, now=NOW)
    assert v.plan_id == doc["plan_id"] and v.routes["szl-fast"].canary == "szl-large"


def test_plan_version_bumps_and_publish_is_atomic(tmp_path):
    pub = _publisher()
    path = tmp_path / "plan.json"
    d1 = pub.publish(str(path), now=NOW)
    d2 = pub.publish(str(path), now=NOW + 1)
    assert (d1["version"], d2["version"]) == (1, 2)
    assert json.loads(path.read_bytes()) == d2
    assert [p.name for p in tmp_path.iterdir()] == ["plan.json"]  # no temp files left


def test_plan_publisher_refuses_weight_past_ceiling_without_named_yes():
    pub = _publisher()
    with pytest.raises(rp.NeedsNamedApproval):
        pub.set_canary_weight("szl-fast", 10.0)
    assert pub.set_canary_weight("szl-fast", 10.0, approved_by="Stephen") == 10.0
    for bad in (-1, 101, float("nan"), True):
        with pytest.raises(rp.PlanPolicyError):
            pub.set_canary_weight("szl-fast", bad, approved_by="x")


def test_plan_router_control_does_not_import_data_plane():
    src = (REPO / "router_control" / "rollout_plan.py").read_text()
    assert "szl_router" not in src.replace("``szl_router``", "")


# ---- (2) the data plane only consumes the plan -----------------------------

def test_data_plane_never_reads_szl_rollout_config(monkeypatch, tmp_path):
    for f in (REPO / "szl_router").rglob("*.py"):
        assert "SZL_ROLLOUT_CONFIG" not in f.read_text(), f
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"routes": {"szl-fast": {
        "stable": "szl-fast", "canary": "szl-large", "canary_weight_pct": 100.0}}}))
    monkeypatch.setenv("SZL_ROLLOUT_CONFIG", str(legacy))
    monkeypatch.delenv(ro.ENV_PLAN_PATH, raising=False)
    r = ro.Rollout.from_env()
    assert not r.enabled
    assert r.select("szl-fast", caller_key="t:a").reason == "no_plan"


def test_data_plane_rejects_legacy_unhashed_config_as_plan(tmp_path, monkeypatch):
    legacy = tmp_path / "plan.json"
    legacy.write_text(json.dumps({"routes": {"szl-fast": {
        "stable": "szl-fast", "canary": "szl-large", "canary_weight_pct": 100.0}}}))
    monkeypatch.setenv(ro.ENV_PLAN_PATH, str(legacy))
    s = ro.Rollout.from_env().select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.target == "szl-fast"
    assert s.reason == "plan_invalid:bad_schema"


def test_data_plane_executes_published_file(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    _publisher(weight=100.0).publish(str(path), now=NOW)
    monkeypatch.setenv(ro.ENV_PLAN_PATH, str(path))
    r = ro.Rollout.from_env()
    s = r.select("szl-fast", caller_key="t:a", now=NOW + 1)
    assert s.arm == "canary" and s.target == "szl-large" and s.plan_version == 1


def test_data_plane_has_no_weight_mutators():
    assert not hasattr(ro.Rollout, "set_canary_weight")
    assert not hasattr(ro, "load_plans")


# ---- (3) fail to stable -----------------------------------------------------

def test_fail_to_stable_when_plan_missing():
    box = Box(None)
    s = _rollout(box).select("szl-fast", caller_key="t:a", now=NOW)
    assert (s.arm, s.target, s.reason) == ("stable", "szl-fast", "plan_missing")


def test_fail_to_stable_when_plan_deleted_after_canary():
    pub = _publisher(weight=100.0)
    box = Box(pub.build(now=NOW))
    r = _rollout(box)
    assert r.select("szl-fast", caller_key="t:a", now=NOW).arm == "canary"
    box.set(None)  # "unset the plan"
    assert all(s.arm == "stable" for s in _arms(r, 200))


def test_fail_to_stable_when_expired_never_last_known_canary():
    pub = _publisher(weight=100.0, ttl_s=30.0)
    box = Box(pub.build(now=NOW))
    assert _rollout(box, NOW + 29).select("szl-fast", caller_key="t:a").arm == "canary"
    late = _rollout(box, NOW + 30)
    sels = _arms(late, 500, now=NOW + 30)
    assert all(s.arm == "stable" and s.target == "szl-fast" for s in sels)
    assert {s.reason for s in sels} == {"plan_expired"}
    assert {s.canary_weight_pct for s in sels} == {0.0}


def test_fail_to_stable_when_controller_unreachable_past_ttl():
    pub = _publisher(weight=100.0, ttl_s=30.0)
    box = Box(pub.build(now=NOW))
    clock = {"t": NOW}
    r = ro.Rollout(ro.PlanConsumer(box, clock=lambda: clock["t"], refresh_interval_s=0.0))
    assert r.select("szl-fast", caller_key="t:a").arm == "canary"
    box.fail = True
    clock["t"] = NOW + 10  # unreachable but within ttl: keep executing the verified plan
    assert r.select("szl-fast", caller_key="t:a").arm == "canary"
    clock["t"] = NOW + 31  # unreachable longer than ttl: stable
    s = r.select("szl-fast", caller_key="t:a")
    assert s.arm == "stable" and s.reason == "plan_expired"


@pytest.mark.parametrize("mutate,code", [
    (lambda d: d["routes"]["szl-fast"].__setitem__("canary_weight_pct", 50.0), "bad_hash"),
    (lambda d: d.__setitem__("sha256", "0" * 64), "bad_hash"),
    (lambda d: d.__setitem__("sha256", "short"), "bad_hash"),
    (lambda d: d.pop("ttl_s"), "bad_schema"),
    (lambda d: d.__setitem__("schema", "other/v9"), "bad_schema"),
])
def test_fail_to_stable_on_tampered_or_bad_plan(mutate, code):
    pub = _publisher(weight=100.0)
    box = Box(pub.build(now=NOW))
    r = _rollout(box)
    assert r.select("szl-fast", caller_key="t:a", now=NOW).arm == "canary"
    doc = pub.build(now=NOW)
    mutate(doc)
    box.set(doc)
    sels = _arms(r, 300)
    assert all(s.arm == "stable" and s.target == "szl-fast" for s in sels)
    assert {s.reason for s in sels} == {f"plan_invalid:{code}"}


def test_fail_to_stable_on_bad_json_and_future_issue():
    box = Box(None)
    box.raw = b'{"not json'
    assert _rollout(box).select("szl-fast", now=NOW).reason == "plan_invalid:bad_json"
    box.raw = b'{"a": NaN}'
    assert _rollout(box).select("szl-fast", now=NOW).reason == "plan_invalid:bad_json"
    box.set(_publisher(weight=100.0).build(now=NOW + 3600))
    s = _rollout(box).select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "plan_invalid:issued_in_future"


def test_fail_to_stable_on_version_replay():
    pub = _publisher(weight=0.0)
    old = pub.build(now=NOW)          # v1: 0%
    pub.set_canary_weight("szl-fast", 1.0)
    new = pub.build(now=NOW + 1)      # v2: 1%
    box = Box(new)
    r = _rollout(box, NOW + 2)
    r.select("szl-fast", caller_key="t:a")
    box.set(old)
    assert r.select("szl-fast", caller_key="t:a").reason == "plan_invalid:version_replay"


def test_fail_to_stable_on_kill_switch(monkeypatch):
    box = Box(_publisher(weight=100.0).build(now=NOW))
    monkeypatch.setenv(ro.ENV_KILL, "1")
    s = _rollout(box).select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "kill_switch"


def test_route_not_in_plan_passes_through():
    box = Box(_publisher(weight=100.0).build(now=NOW))
    s = _rollout(box).select("szl-coder", caller_key="t:a", now=NOW)
    assert s.target == "szl-coder" and s.reason == "route_not_in_plan"


# ---- (4) sticky, salted routing ---------------------------------------------

def test_sticky_weight_split_close_to_target():
    pub = _publisher(weight=10.0)
    r = _rollout(Box(pub.build(now=NOW)))
    share = sum(s.arm == "canary" for s in _arms(r, 20000)) / 20000
    assert 0.09 < share < 0.11


def test_sticky_per_tenant_and_monotone_when_weight_rises():
    pub = _publisher(weight=1.0)
    box = Box(pub.build(now=NOW))
    r = _rollout(box)
    tenants = [ro.caller_key_for(f"tenant-{i}", "req-x") for i in range(3000)]
    first = {t: r.select("szl-fast", caller_key=t, now=NOW).arm for t in tenants}
    assert ro.caller_key_for("acme", "r1") == ro.caller_key_for("acme", "r2")
    again = {t: r.select("szl-fast", caller_key=t, now=NOW).arm for t in tenants}
    assert first == again
    pub.set_canary_weight("szl-fast", 10.0, approved_by="test")
    box.set(pub.build(now=NOW))
    later = {t: r.select("szl-fast", caller_key=t, now=NOW).arm for t in tenants}
    assert all(later[t] == "canary" for t, a in first.items() if a == "canary")


def test_sticky_salt_from_plan_and_rotates_only_with_plan_id():
    pub = _publisher(weight=50.0)
    d1 = pub.build(now=NOW)
    d2 = pub.build(now=NOW)
    assert d1["salt"] == d2["salt"] and d1["plan_id"] == d2["plan_id"]
    keys = [f"t:{i}" for i in range(2000)]
    b1 = [ro.bucket_of("szl-fast", k, d1["salt"]) for k in keys]
    pub.rotate_plan_id()
    d3 = pub.build(now=NOW)
    assert d3["plan_id"] != d1["plan_id"] and d3["salt"] != d1["salt"] and d3["version"] == 1
    b3 = [ro.bucket_of("szl-fast", k, d3["salt"]) for k in keys]
    assert b1 != b3  # new plan_id -> callers re-bucketed
    r = _rollout(Box(d1))
    s = r.select("szl-fast", caller_key="t:1", now=NOW)
    assert s.bucket == b1[1]


def test_sticky_salt_swap_under_same_plan_id_rejected():
    pub = _publisher(weight=50.0)
    box = Box(pub.build(now=NOW))
    r = _rollout(box)
    r.select("szl-fast", caller_key="t:a", now=NOW)
    pub.salt = "f" * 32  # same plan_id, different salt
    box.set(pub.build(now=NOW))
    s = r.select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "plan_invalid:salt_changed"


# ---- (5) rollback latch ---------------------------------------------------------

def test_latch_rollback_sets_zero_and_records_who_and_why():
    pub = _publisher(weight=100.0, max_auto_stage_pct=100.0)
    pub.rollback("szl-fast", latched_by="router_control.promotion", reason="slo_breach:p95")
    doc = pub.build(now=NOW)
    route = doc["routes"]["szl-fast"]
    assert route["canary_weight_pct"] == 0.0
    assert route["latch"]["latched_by"] == "router_control.promotion"
    assert route["latch"]["reason"] == "slo_breach:p95"
    sels = _arms(_rollout(Box(doc)), 300)
    assert all(s.arm == "stable" for s in sels)
    assert {s.reason for s in sels} == {"latched"}


def test_latch_blocks_changes_until_named_human_reset():
    pub = _publisher(weight=1.0)
    pub.rollback("szl-fast", latched_by="router_control.promotion", reason="x")
    with pytest.raises(rp.LatchedError):
        pub.set_canary_weight("szl-fast", 1.0)
    with pytest.raises(rp.LatchedError):
        pub.set_route("szl-fast", stable="szl-fast", canary="szl-large")
    for actor in ("", "auto", "router_control.promotion", "controller"):
        with pytest.raises(rp.PlanPolicyError):
            pub.reset_latch("szl-fast", reset_by=actor)
    assert pub.is_latched("szl-fast")
    pub.reset_latch("szl-fast", reset_by="Stephen Lutar")
    assert not pub.is_latched("szl-fast")
    assert pub.build(now=NOW)["routes"]["szl-fast"]["canary_weight_pct"] == 0.0
    assert pub.set_canary_weight("szl-fast", 1.0) == 1.0
    assert [a["action"] for a in pub.audit][-3:] == ["rollback", "reset_latch",
                                                     "set_canary_weight"]


def test_latch_survives_repeated_rollback_with_first_reason():
    pub = _publisher()
    pub.rollback("szl-fast", latched_by="router_control.promotion", reason="first")
    pub.rollback("szl-fast", latched_by="router_control.promotion", reason="second")
    assert pub.build(now=NOW)["routes"]["szl-fast"]["latch"]["reason"] == "first"


def test_latch_plan_with_weight_and_latch_still_stable():
    """Even a hand-built plan that latches but keeps a weight executes stable."""
    doc = _publisher(weight=100.0, max_auto_stage_pct=100.0).build(now=NOW)
    doc["routes"]["szl-fast"]["latch"] = {"latched_by": "human", "reason": "r"}
    doc["sha256"] = ro.plan_sha256(doc)
    s = _rollout(Box(doc)).select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "latched"


# ---- (6) shadow off by default --------------------------------------------------

def test_shadow_off_by_default_in_publisher_plan_and_config():
    pub = _publisher()
    route = pub.build(now=NOW)["routes"]["szl-fast"]
    assert route["shadow"] is False and route["shadow_target"] is None
    v = ro.verify_plan(pub.build(now=NOW), now=NOW)
    assert v.routes["szl-fast"].mirror_target is None
    assert all(s.shadow_target is None for s in _arms(_rollout(Box(pub.build(now=NOW))), 200))
    cfg = (REPO / "config.example.yaml").read_text()
    assert '"shadow": false' in cfg and '"shadow": true' not in cfg


def test_shadow_requires_target_when_on():
    pub = rp.PlanPublisher(clock=lambda: NOW)
    with pytest.raises(rp.PlanPolicyError):
        pub.set_route("r", stable="r", shadow=True)
    with pytest.raises(rp.PlanPolicyError):
        pub.set_route("r", stable="r", shadow="yes")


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


HI = {"model": "szl-fast", "messages": [{"role": "user", "content": "hi"}]}


def test_app_unchanged_without_plan(stub, monkeypatch):
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(None))
    r = _post(HI)
    assert r.status_code == 200 and "x-szl-rollout" not in r.headers
    assert stub == ["szl-fast"]


def test_app_canary_arm_and_shadow_never_returned(stub, monkeypatch):
    pub = rp.PlanPublisher(clock=lambda: NOW, max_auto_stage_pct=100.0)
    pub.set_route("szl-fast", stable="szl-fast", canary="szl-large", canary_weight_pct=100.0,
                  shadow=True, shadow_target="szl-coder")
    box = Box(pub.build())
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(ro.PlanConsumer(box, clock=lambda: NOW)))
    mirrored = []
    shadow = ro.ShadowMirror(lambda t, p: mirrored.append(t) or {"choices": "SHADOW"})
    monkeypatch.setattr(app_mod, "_SHADOW", shadow)
    r = _post(HI, {"x-szl-tenant": "acme"})
    shadow.join()
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "from szl-large"
    hdr = json.loads(r.headers["x-szl-rollout"])
    assert hdr["arm"] == "canary" and hdr["plan_id"] == pub.plan_id and hdr["plan_version"] == 1
    assert mirrored == ["szl-coder"] and "SHADOW" not in r.text


def test_app_tampered_plan_serves_stable(stub, monkeypatch):
    pub = _publisher(weight=100.0, max_auto_stage_pct=100.0)
    doc = pub.build(now=NOW)
    doc["routes"]["szl-fast"]["canary"] = "szl-coder"  # tamper without rehashing
    monkeypatch.setattr(app_mod, "_ROLLOUT",
                        ro.Rollout(ro.PlanConsumer(Box(doc), clock=lambda: NOW)))
    r = _post(HI, {"x-szl-tenant": "acme"})
    assert r.status_code == 200 and stub == ["szl-fast"]
    hdr = json.loads(r.headers["x-szl-rollout"])
    assert hdr["arm"] == "stable" and hdr["reason"] == "plan_invalid:bad_hash"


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
    pub = _publisher()
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev(**ev), now=NOW)
    assert d.verdict == pr.VERDICT_ROLLBACK and f"slo_breach:{key}" in d.reasons
    assert pr.apply_decision(d, pub) == 0.0
    assert pub.is_latched("szl-fast")
    doc = pub.build(now=NOW)
    assert doc["routes"]["szl-fast"]["canary_weight_pct"] == 0.0
    assert doc["routes"]["szl-fast"]["latch"]["latched_by"] == "router_control.promotion"
    assert f"slo_breach:{key}" in doc["routes"]["szl-fast"]["latch"]["reason"]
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


def test_promotion_step_actuates_publisher_within_ceiling():
    pub = _publisher(max_auto_stage_pct=100.0)
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(_ev(), now=NOW)
    assert d.verdict == pr.VERDICT_PROMOTE
    assert pr.apply_decision(d, pub) == 10.0
    # The publisher's own ceiling still holds without a named approval.
    strict = _publisher()
    with pytest.raises(rp.NeedsNamedApproval):
        pr.apply_decision(d, strict)
    assert pr.apply_decision(d, strict, approved_by="Stephen: yes stage 10") == 10.0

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
from dataclasses import replace

import httpx
import pytest

from router_control import promotion as pr
from router_control import rollout_plan as rp
from szl_router import app as app_mod
from szl_router import rollout as ro

NOW = 1_800_000_000.0
REPO = pathlib.Path(__file__).resolve().parents[1]
KEY = b"test-plan-mac-key-0123456789abcdef"  # dummy test key, not a secret


def _publisher(weight=1.0, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("mac_key", KEY)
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
    return ro.Rollout(ro.PlanConsumer(box, clock=lambda: now, refresh_interval_s=0.0, mac_key=KEY))


def _arms(r, n=2000, now=NOW, route="szl-fast"):
    return [r.select(route, caller_key=f"r:{i}", now=now) for i in range(n)]


# ---- (1) versioned, hashed plan published by router_control ----------------

def test_plan_contract_fields_and_hash():
    pub = _publisher(mac_key=None)  # unkeyed publisher: exactly the base contract fields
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
    monkeypatch.setenv(ro.ENV_MAC_KEY, KEY.decode())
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
    r = ro.Rollout(ro.PlanConsumer(box, clock=lambda: clock["t"], refresh_interval_s=0.0, mac_key=KEY))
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
    doc["mac"] = rp.plan_mac(doc, KEY)
    doc["sha256"] = ro.plan_sha256(doc)
    s = _rollout(Box(doc)).select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "latched"


# ---- (6) shadow off by default --------------------------------------------------

def test_shadow_off_by_default_in_publisher_plan_and_config():
    pub = _publisher()
    route = pub.build(now=NOW)["routes"]["szl-fast"]
    assert route["shadow"] is False and route["shadow_target"] is None
    v = ro.verify_plan(pub.build(now=NOW), now=NOW, mac_key=KEY)
    assert v.routes["szl-fast"].mirror_target is None
    assert all(s.shadow_target is None for s in _arms(_rollout(Box(pub.build(now=NOW))), 200))
    cfg = (REPO / "config.example.yaml").read_text()
    assert '"shadow": false' in cfg and '"shadow": true' not in cfg


def test_shadow_requires_target_when_on():
    pub = rp.PlanPublisher(clock=lambda: NOW, mac_key=KEY)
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


@pytest.fixture
def receipt_bodies(stub, monkeypatch):
    bodies = []

    def capture(**kwargs):
        bodies.append(app_mod.receipts.build_body(**kwargs))

    monkeypatch.setattr(app_mod.receipts, "build_envelope", capture)
    return bodies


def test_app_unchanged_without_plan(stub, monkeypatch, receipt_bodies):
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(None))
    r = _post(HI)
    assert r.status_code == 200 and "x-szl-rollout" not in r.headers
    assert stub == ["szl-fast"]
    assert "rollout" not in receipt_bodies[0]
    assert "rollout" not in r.json()["x_szl_provenance"]


def test_app_canary_arm_and_shadow_never_returned(stub, monkeypatch, receipt_bodies):
    pub = rp.PlanPublisher(clock=lambda: NOW, max_auto_stage_pct=100.0, mac_key=KEY)
    pub.set_route("szl-fast", stable="szl-fast", canary="szl-large", canary_weight_pct=100.0,
                  shadow=True, shadow_target="szl-coder")
    box = Box(pub.build())
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(ro.PlanConsumer(box, clock=lambda: NOW, mac_key=KEY)))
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
    body, = receipt_bodies
    assert body["rollout"] == hdr == r.json()["x_szl_provenance"]["rollout"]
    assert body["model"] == hdr["target"] == stub[0] == "szl-large"
    assert body["observer"]["requested_model"] == hdr["route"] == HI["model"]
    assert body["request_digest"] == app_mod.receipts.request_digest(HI["model"], HI["messages"])


@pytest.mark.parametrize("canary,target,arm", [
    ("szl-large", "szl-large", "canary"),
    ("unknown-model", "szl-coder", "stable"),
    (None, "szl-fast", None),
])
def test_app_failure_reports_final_selection_without_mirroring(
        stub, monkeypatch, receipt_bodies, canary, target, arm):
    if canary is None:
        monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(None))
    else:
        pub = rp.PlanPublisher(clock=lambda: NOW, max_auto_stage_pct=100.0, mac_key=KEY)
        pub.set_route("szl-fast", stable="szl-coder", canary=canary, canary_weight_pct=100.0,
                      shadow=True, shadow_target="szl-fast")
        monkeypatch.setattr(app_mod, "_ROLLOUT", _rollout(Box(pub.build())))

    attempt = app_mod.core.Attempt("test", "upstream", ok=False, status=503)

    def fail(model, messages, **kwargs):
        assert model == target
        raise app_mod.core.RouterError("unavailable", [attempt])

    monkeypatch.setattr(app_mod.core, "chat", fail)
    monkeypatch.setattr(app_mod._SHADOW, "mirror", lambda *args: pytest.fail("mirrored failure"))
    r = _post(HI)
    assert r.status_code == 502
    assert not receipt_bodies and "x-szl-receipt" not in r.headers
    prov = r.json()["x_szl_provenance"]
    assert prov["attempts"] == [vars(attempt)]
    if arm is None:
        assert "x-szl-rollout" not in r.headers and "rollout" not in prov
    else:
        block = json.loads(r.headers["x-szl-rollout"])
        assert prov["rollout"] == block
        assert block["route"] == HI["model"] and block["target"] == target
        assert block["arm"] == arm and block["plan_id"] == pub.plan_id


def test_app_tampered_plan_serves_stable(stub, monkeypatch):
    pub = _publisher(weight=100.0, max_auto_stage_pct=100.0)
    doc = pub.build(now=NOW)
    doc["routes"]["szl-fast"]["canary"] = "szl-coder"  # tamper without rehashing
    monkeypatch.setattr(app_mod, "_ROLLOUT",
                        ro.Rollout(ro.PlanConsumer(Box(doc), clock=lambda: NOW, mac_key=KEY)))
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


# ---- Kimi review findings (draft PR #188) ----------------------------------

def _ev2(stable_n=5000, canary_n=1000, **kw):
    """Like _ev but with explicit stable/canary request counts."""
    base = _ev(n=canary_n, **kw)
    return pr.Evidence(route=base.route,
                       stable=pr.ArmStats(requests=stable_n, errors=stable_n // 500,
                                          p95_ms=base.stable.p95_ms, refusal_rate=0.05),
                       canary=base.canary, heldout_delta=base.heldout_delta,
                       heldout_samples=base.heldout_samples, observed_at=base.observed_at,
                       source=kw.get("source", "test"))


def test_tiny_stable_baseline_cannot_promote():
    # 1000 canary requests vs ONE stable request used to PASS every gate.
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(_ev2(stable_n=1), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and c.stage_pct == 1.0
    assert d.checks["stable_samples"] == "UNKNOWN"
    assert "unknown:stable_samples" in d.reasons
    assert d.checks["p95_latency"] == "UNKNOWN" and d.checks["error_rate"] == "UNKNOWN"


def test_enough_stable_samples_promote_again():
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    assert c.evaluate(_ev2(stable_n=500), now=NOW).verdict == pr.VERDICT_PROMOTE


def test_comparative_breach_against_tiny_stable_baseline_does_not_roll_back():
    # p95 ratio breach (1500 > 800*1.25) judged against a 10-request baseline is noise.
    c = pr.PromotionController("szl-fast")
    d = c.evaluate(_ev2(stable_n=10, c_p95=1500.0), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and d.checks["p95_latency"] == "UNKNOWN"
    # ...but with a real baseline the same breach rolls back
    d2 = pr.PromotionController("szl-fast").evaluate(_ev2(stable_n=5000, c_p95=1500.0), now=NOW)
    assert d2.verdict == pr.VERDICT_ROLLBACK and "slo_breach:p95_latency" in d2.reasons


def test_absolute_ceiling_breach_rolls_back_even_with_tiny_stable_baseline():
    d = pr.PromotionController("szl-fast").evaluate(_ev2(stable_n=1, c_p95=20000.0), now=NOW)
    assert d.verdict == pr.VERDICT_ROLLBACK and "slo_breach:p95_latency" in d.reasons


@pytest.mark.parametrize("stable", [
    None,
    pr.ArmStats(),
    pr.ArmStats(requests=0, errors=0),
    pr.ArmStats(requests=500, errors=501, p95_ms=float("nan")),
])
@pytest.mark.parametrize("overrides,metric", [
    (dict(c_err=2), "error_rate"),
    (dict(c_err=0, c_p95=8001), "p95_latency"),
])
def test_absolute_rollback_without_usable_baseline(stable, overrides, metric):
    ev = replace(_ev(n=50, **overrides), stable=stable)
    c = pr.PromotionController(ev.route)
    d = c.evaluate(ev, now=NOW)
    assert d.verdict == pr.VERDICT_ROLLBACK and d.reasons == [f"slo_breach:{metric}"]
    assert c.stage_pct == 0 and pr.verify_chain(c.history)


@pytest.mark.parametrize("ev", [
    _ev(n=49, c_err=10, c_p95=9000),
    _ev(c_err=100, c_p95=9000, age=901),
    _ev(c_err=0, c_p95=8000),
])
def test_missing_baseline_cannot_promote_or_bypass_rollback_guards(ev):
    c = pr.PromotionController(ev.route, pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(replace(ev, stable=None), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and c.stage_pct == 1.0


@pytest.mark.parametrize("changes,metric", [
    (dict(errors=1001), "error_rate"),
    (dict(errors=True), "error_rate"),
    (dict(p95_ms=-1), "p95_latency"),
    (dict(p95_ms=float("nan")), "p95_latency"),
    (dict(requests=10**400), "error_rate"),
])
def test_invalid_canary_metrics_cannot_trigger_a_decision(changes, metric):
    ev = _ev()
    c = pr.PromotionController(ev.route, pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(replace(ev, canary=replace(ev.canary, **changes)), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and d.checks[metric] == "UNKNOWN"
    assert pr.verify_chain(c.history)


@pytest.mark.parametrize("arm", ["stable", "canary"])
@pytest.mark.parametrize("rate", [-0.01, 1.01, True, float("inf"), 10**400])
def test_invalid_refusal_rates_are_unknown(arm, rate):
    ev = _ev()
    ev = replace(ev, **{arm: replace(getattr(ev, arm), refusal_rate=rate)})
    c = pr.PromotionController(ev.route, pr.SLOPolicy(max_auto_stage_pct=100.0))
    d = c.evaluate(ev, now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and d.checks["refusal_rate"] == "UNKNOWN"
    assert pr.verify_chain(c.history)


@pytest.mark.parametrize("src", ["UNKNOWN", "unknown", "", "   ", float("nan")])
def test_evidence_with_unknown_source_never_promotes(src):
    c = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0))
    ev = _ev()
    ev = pr.Evidence(**{**ev.__dict__, "source": src})
    d = c.evaluate(ev, now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and "unknown:evidence_source" in d.reasons
    assert c.stage_pct == 1.0


def test_default_source_is_unknown_and_holds():
    ev = _ev()
    d = pr.PromotionController("szl-fast", pr.SLOPolicy(max_auto_stage_pct=100.0)).evaluate(
        pr.Evidence(route=ev.route, stable=ev.stable, canary=ev.canary, heldout_delta=0.0,
                    heldout_samples=300, observed_at=NOW - 10), now=NOW)
    assert d.verdict == pr.VERDICT_HOLD and d.checks["evidence_source"] == "UNKNOWN"


def test_apply_decision_hold_for_unknown_route_returns_zero_not_keyerror():
    pub = _publisher()
    d = pr.PromotionController("szl-fast").evaluate(_ev(), now=NOW)
    d.route = "no-such-route"
    assert d.verdict == pr.VERDICT_HOLD
    assert pr.apply_decision(d, pub) == 0.0


# -- plan authenticity and the data-plane ceiling --

def test_forged_unkeyed_plan_at_100pct_is_refused_when_no_key():
    # Attacker with write access recomputes the sha256 of a 100% plan. No MAC key configured.
    doc = _publisher(weight=100.0, mac_key=KEY).build(now=NOW)
    doc.pop("mac")
    doc["sha256"] = ro.plan_sha256(doc)
    with pytest.raises(ro.RolloutPlanError) as e:
        ro.verify_plan(doc, now=NOW)
    assert e.value.code == "weight_above_ceiling"
    r = ro.Rollout(ro.PlanConsumer(Box(doc), clock=lambda: NOW, refresh_interval_s=0.0))
    sels = _arms(r, 300)
    assert all(s.arm == "stable" and s.reason == "plan_invalid:weight_above_ceiling" for s in sels)


def test_forged_plan_without_valid_mac_is_refused_when_key_configured():
    pub = _publisher(weight=100.0)
    doc = pub.build(now=NOW)
    forged = json.loads(json.dumps(doc))
    forged["routes"]["szl-fast"]["canary"] = "szl-coder"
    forged["sha256"] = ro.plan_sha256(forged)      # attacker can recompute sha256, not the HMAC
    r = _rollout(Box(forged))
    assert {s.reason for s in _arms(r, 200)} == {"plan_invalid:bad_mac"}
    nomac = json.loads(json.dumps(doc)); nomac.pop("mac"); nomac["sha256"] = ro.plan_sha256(nomac)
    assert {s.reason for s in _arms(_rollout(Box(nomac)), 50)} == {"plan_invalid:bad_mac"}
    wrongkey = rp.PlanPublisher(clock=lambda: NOW, mac_key=b"another-key-0123456789abcdef!")
    wrongkey.set_route("szl-fast", stable="szl-fast", canary="szl-large",
                       canary_weight_pct=100.0, approved_by="test")
    assert {s.reason for s in _arms(_rollout(Box(wrongkey.build(now=NOW))), 50)} == {"plan_invalid:bad_mac"}


def test_authentic_keyed_plan_above_one_pct_is_executed():
    r = _rollout(Box(_publisher(weight=50.0).build(now=NOW)))
    assert any(s.arm == "canary" for s in _arms(r, 200))


def test_unkeyed_plan_at_or_below_one_pct_is_allowed():
    doc = _publisher(weight=1.0, mac_key=None).build(now=NOW)
    r = ro.Rollout(ro.PlanConsumer(Box(doc), clock=lambda: NOW, refresh_interval_s=0.0))
    assert r.select("szl-fast", caller_key="t:a", now=NOW).reason in ("weighted",)


def test_publisher_refuses_to_emit_unauthenticated_plan_above_ceiling():
    pub = _publisher(weight=10.0, mac_key=None)
    with pytest.raises(rp.PlanPolicyError):
        pub.build(now=NOW)


def test_mac_helpers_agree_and_ceilings_match():
    doc = _publisher(weight=1.0).build(now=NOW)
    assert doc["mac"] == ro.plan_mac(doc, KEY) == rp.plan_mac(doc, KEY)
    assert ro.MAX_UNAUTHENTICATED_WEIGHT_PCT == rp.MAX_UNAUTHENTICATED_WEIGHT_PCT


def test_short_mac_keys_are_rejected():
    with pytest.raises(rp.PlanPolicyError):
        rp.PlanPublisher(mac_key=b"short")
    with pytest.raises(ValueError):
        ro.PlanConsumer(Box(None), mac_key=b"short")


def test_short_env_key_never_downgrades_to_unauthenticated(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    _publisher(weight=1.0).publish(str(path), now=NOW)
    monkeypatch.setenv(ro.ENV_PLAN_PATH, str(path))
    monkeypatch.setenv(ro.ENV_MAC_KEY, "short")
    s = ro.Rollout.from_env().select("szl-fast", caller_key="t:a", now=NOW)
    assert s.arm == "stable" and s.reason == "plan_invalid:bad_mac"


def test_older_plan_id_cannot_displace_newer_plan_id():
    new = _publisher(weight=1.0)
    old = _publisher(weight=1.0)           # different plan_id
    box = Box(new.build(now=NOW))
    r = _rollout(box)
    assert r.select("szl-fast", caller_key="t:a", now=NOW).reason == "weighted"
    box.set(old.build(now=NOW - 100))      # authentic, but older than what we already accepted
    assert r.select("szl-fast", caller_key="t:a", now=NOW).reason == "plan_invalid:plan_id_older"
    box.set(old.build(now=NOW + 5))        # a genuinely newer plan_id is accepted
    assert r.select("szl-fast", caller_key="t:a", now=NOW + 5).reason == "weighted"


# -- shadow mirror memory --

def test_shadow_mirror_prunes_finished_threads_and_bounds_records():
    m = ro.ShadowMirror(lambda t, p: None, max_inflight=4)
    for _ in range(ro.MAX_SHADOW_RECORDS + 300):
        m.mirror("szl-large", {})
        m.join()
    assert m.stats.started == m.stats.ok == ro.MAX_SHADOW_RECORDS + 300
    assert len(m.stats.records) == ro.MAX_SHADOW_RECORDS
    assert len(m._threads) <= 2


def test_shadow_join_uses_one_overall_budget():
    import time
    gate = threading.Event()
    m = ro.ShadowMirror(lambda t, p: gate.wait(10), max_inflight=8)
    for _ in range(6):
        m.mirror("szl-large", {})
    t0 = time.monotonic()
    m.join(timeout=0.3)
    assert time.monotonic() - t0 < 1.0     # was 6 * 0.3 s
    gate.set(); m.join()


# -- unknown plan target falls back to the verified stable target --

def test_app_unknown_canary_target_serves_plan_stable_not_requested_model(
        stub, monkeypatch, receipt_bodies):
    pub = rp.PlanPublisher(clock=lambda: NOW, max_auto_stage_pct=100.0, mac_key=KEY)
    pub.set_route("szl-fast", stable="szl-large", canary="no-such-model-xyz",
                  canary_weight_pct=100.0, approved_by="test")
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(ro.PlanConsumer(
        Box(pub.build(now=NOW)), clock=lambda: NOW, mac_key=KEY)))
    r = _post(HI, {"x-szl-tenant": "acme"})
    assert r.status_code == 200 and stub == ["szl-large"]
    hdr = json.loads(r.headers["x-szl-rollout"])
    assert hdr["arm"] == "stable" and hdr["target"] == "szl-large"
    assert hdr["reason"] == "target_unknown_fallback_stable"
    assert receipt_bodies[0]["rollout"] == hdr
    assert receipt_bodies[0]["model"] == hdr["target"]


def test_app_unknown_targets_everywhere_fall_back_to_requested_model(stub, monkeypatch):
    pub = rp.PlanPublisher(clock=lambda: NOW, max_auto_stage_pct=100.0, mac_key=KEY)
    pub.set_route("szl-fast", stable="no-such-stable", canary="no-such-canary",
                  canary_weight_pct=100.0, approved_by="test")
    monkeypatch.setattr(app_mod, "_ROLLOUT", ro.Rollout(ro.PlanConsumer(
        Box(pub.build(now=NOW)), clock=lambda: NOW, mac_key=KEY)))
    r = _post(HI, {"x-szl-tenant": "acme"})
    assert r.status_code == 200 and stub == ["szl-fast"]
    assert json.loads(r.headers["x-szl-rollout"])["reason"] == "target_unknown_fallback"

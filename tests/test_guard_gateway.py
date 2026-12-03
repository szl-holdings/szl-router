import hashlib, json
from guard_gateway import GuardGateway, GuardPolicy, TokenBuckets, load_policy
from guard_gateway.policy import _canon

def plan(**kw):
    b = {"plan_id": "p1", "issued_at": 1000.0, "ttl": 60.0, "canary_pct": 100.0, "mode": "enforce"}
    b.update(kw)
    return {**b, "sha": hashlib.sha256(_canon(b)).hexdigest()}

safe = lambda t: {"verdict": "safe", "categories": []}
unsafe = lambda t: {"verdict": "unsafe", "categories": ["S1"]}
def boom(t): raise TimeoutError

def gw(cls, **kw):
    p = load_policy(plan(**kw), now=1010.0)
    return GuardGateway(p, cls)

def chk(g, kind="chat", text="hi"):
    return g.check(text, kind=kind, operator_key="k", ip="1.1.1.1", sticky_key="u", rail="input")

def test_missing_stale_badhash_bypass():
    assert load_policy(None).valid is False
    assert load_policy(plan(), now=2000.0).reason == "stale"
    bad = plan(); bad["mode"] = "shadow"
    assert load_policy(bad, now=1010.0).reason == "bad_hash"
    g = GuardGateway(load_policy(plan(), now=2000.0), unsafe)
    d = chk(g); assert d.action == "allow" and d.receipt["arm"] == "stable"

def test_canary_ceiling_one_pct():
    assert load_policy(plan(canary_pct=50.0), now=1010.0).canary_pct == 1.0

def test_one_pct_canary_denies_about_one_pct():
    from guard_gateway import gateway as gm
    # Rate limit out of the way (huge burst) so the only thing under test is the canary share.
    g = gw(unsafe, burst=10**7, rate_per_min=10**7)
    keys = [str(i) for i in range(20000)]
    in_canary = sum(gm._bucket("p1", k) < 0.01 for k in keys)
    decisions = [g.check("x", kind="tool_call", operator_key="k", ip="i", sticky_key=k) for k in keys]
    denied = sum(d.action == "deny" for d in decisions)
    assert not any(d.action == "rate_limited" for d in decisions)
    assert denied == in_canary          # every in-canary unsafe call is denied; nothing else is
    assert 100 < denied < 300           # ~1% of 20000 (200), and NOT ~0 or ~100%
    assert all(d.receipt["arm"] == "stable" for d in decisions if d.action == "allow")

def test_shadow_rate_limit_never_returns_429(monkeypatch):
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    g = gw(unsafe, mode="shadow", burst=1, rate_per_min=1)
    ds = [chk(g, "tool_call") for _ in range(5)]
    assert all(d.action == "allow" and d.status == 200 for d in ds)
    assert any(d.receipt["verdict"] == "rate_limited" and d.receipt["fail_mode"] == "shadow" for d in ds)
    # enforce mode still 429s on the same load
    ge = gw(unsafe, mode="enforce", burst=1, rate_per_min=1)
    assert any(chk(ge, "tool_call").status == 429 for _ in range(5))

def test_empty_or_bad_classifiers_is_malformed_bypass():
    for bad in ([], "abc", [""], [1], None, {"a": 1}):
        pol = load_policy(plan(classifiers=bad), now=1010.0)
        assert pol.valid is False and pol.reason == "malformed", bad
    g = GuardGateway(load_policy(plan(classifiers=[]), now=1010.0), unsafe)
    d = chk(g, "tool_call")
    assert d.action == "allow" and d.receipt["arm"] == "stable"
    ok = load_policy(plan(classifiers=["a/b", "c/d"]), now=1010.0)
    assert ok.valid and ok.classifiers == ("a/b", "c/d")

def test_nan_and_infinity_plans_are_bypass_not_exceptions():
    import json
    for raw in ('{"plan_id":"p","issued_at":1000,"ttl":NaN,"mode":"enforce","sha":"x"}',
                '{"plan_id":"p","issued_at":1000,"ttl":Infinity,"mode":"enforce","sha":"x"}',
                '{"plan_id":"p","issued_at":1000,"ttl":60,"canary_pct":-Infinity,"sha":"x"}'):
        pol = load_policy(json.loads(raw), now=1010.0)
        assert pol.valid is False and pol.reason == "malformed"
    assert load_policy(["not", "a", "dict"], now=1010.0).reason == "malformed"

def test_hung_classifier_times_out_inside_canary(monkeypatch):
    import threading, time
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    release = threading.Event()
    def hang(t):
        release.wait(5)
        return {"verdict": "safe", "categories": []}
    g = GuardGateway(load_policy(plan(input_timeout_ms=50), now=1010.0), hang)
    try:
        t0 = time.monotonic()
        d = chk(g, "tool_call")
        elapsed = time.monotonic() - t0
    finally:
        release.set(); g.close()
    assert elapsed < 2.0, elapsed             # returned at the deadline, not after the 5 s hang
    assert d.action == "deny" and d.status == 403
    assert d.receipt["verdict"] == "timeout" and d.receipt["categories"] == []

def test_saturated_classifier_fails_closed_without_blocking(monkeypatch):
    import threading
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    release = threading.Event()
    def hang(t):
        release.wait(5); return {"verdict": "safe", "categories": []}
    g = GuardGateway(load_policy(plan(input_timeout_ms=30), now=1010.0), hang, max_inflight=1)
    try:
        d1 = chk(g, "tool_call")   # takes the only slot, times out
        d2 = chk(g, "tool_call")   # no slot left: refused immediately
    finally:
        release.set(); g.close()
    assert d1.receipt["verdict"] == "timeout" and d2.receipt["verdict"] == "timeout"
    assert d1.status == d2.status == 403

def test_plan_timeouts_can_only_tighten():
    pol = load_policy(plan(input_timeout_ms=100, output_timeout_ms=5000), now=1010.0)
    assert pol.input_timeout_ms == 100 and pol.output_timeout_ms == 400
    for bad in (0, -5, "10", True, float("nan")):
        import hashlib
        b = {"plan_id": "p1", "issued_at": 1000.0, "ttl": 60.0, "mode": "enforce", "input_timeout_ms": bad}
        if bad != bad:
            continue  # NaN is covered by the NaN plan test
        assert load_policy({**b, "sha": hashlib.sha256(_canon(b)).hexdigest()}, now=1010.0).reason == "malformed", bad

def test_classifier_exception_is_not_labelled_timeout(monkeypatch):
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    def err(t): raise RuntimeError("down")
    d = chk(gw(err), "tool_call")
    assert d.status == 403 and d.receipt["verdict"] == "classifier_error"
    assert chk(gw(boom), "tool_call").receipt["verdict"] == "timeout"
    assert chk(gw(lambda t: "not a dict"), "tool_call").receipt["verdict"] == "classifier_error"

def test_slow_classifier_result_is_discarded_with_its_categories(monkeypatch):
    import time
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    ticks = iter([0.0, 10.0])  # injected clock reports a 10 s call
    p = load_policy(plan(), now=1010.0)
    g = GuardGateway(p, unsafe, clock=lambda: next(ticks))
    d = chk(g, "tool_call")
    assert d.receipt["verdict"] == "timeout" and d.receipt["categories"] == []

def test_bucket_hash_is_half_open_interval():
    from guard_gateway import gateway as gm
    assert all(0.0 <= gm._bucket("s", str(i)) < 1.0 for i in range(2000))

def test_enforce_paths_inside_canary(monkeypatch):
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)  # everything in canary
    assert chk(gw(unsafe), "tool_call").status == 403
    assert chk(gw(boom), "tool_call").receipt["verdict"] == "timeout"
    assert chk(gw(unsafe), "chat").action == "abstain"
    assert chk(gw(unsafe, chat_mode="pass"), "chat").action == "allow"
    assert chk(gw(safe), "chat").action == "allow"

def test_shadow_does_not_change_verdict(monkeypatch):
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    d = chk(gw(unsafe, mode="shadow"), "tool_call")
    assert d.action == "allow" and d.receipt["verdict"] == "unsafe"

def test_receipt_hashes_input_and_is_unsigned(monkeypatch):
    from guard_gateway import gateway as gm
    monkeypatch.setattr(gm, '_bucket', lambda s, k: 0.0)
    d = chk(gw(safe), text="secret text")
    assert "secret text" not in json.dumps(d.receipt)
    assert d.receipt["signature"] == "UNSIGNED" and d.receipt["plan_id"] == "p1"

def test_rate_limit_429_with_retry_after():
    t = [0.0]
    b = TokenBuckets(60, 2, clock=lambda: t[0])
    assert b.take("k", "i")[0] and b.take("k", "i")[0]
    ok, retry = b.take("k", "i")
    assert not ok and retry >= 1
    t[0] += 5
    assert b.take("k", "i")[0]

def test_ratelimit_memory_is_bounded_under_ip_rotation():
    t = [0.0]
    b = TokenBuckets(60, 2, clock=lambda: t[0], max_keys=50)
    for i in range(500):
        b.take("k", f"10.0.{i // 250}.{i % 250}")
    assert len(b._b) <= 50

def test_ratelimit_prunes_refilled_buckets_and_recovers():
    t = [0.0]
    b = TokenBuckets(60, 2, clock=lambda: t[0], max_keys=10)
    for i in range(4):
        assert b.take(f"k{i}", f"ip{i}")[0]
    assert len(b._b) == 8
    t[0] += 3600  # everything refills to full => prunable
    assert b.take("new", "newip")[0]
    assert len(b._b) <= 10

def test_ratelimit_full_table_refuses_new_keys_but_not_existing():
    t = [0.0]
    b = TokenBuckets(60, 2, clock=lambda: t[0], max_keys=4)
    assert b.take("a", "1")[0] and b.take("b", "2")[0]   # table now full of partly drained buckets
    ok, retry = b.take("c", "3")
    assert not ok and retry >= 1                           # new key refused, no eviction
    assert b.take("a", "1")[0]                             # existing key keeps its own state
    assert not b.take("a", "1")[0]                         # ...and its own limit (burst 2 exhausted)

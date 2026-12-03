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
    g = gw(unsafe)
    n = sum(g.check("x", kind="tool_call", operator_key="k", ip="i", sticky_key=str(i)).action == "deny" for i in range(3000))
    assert 0 < n < 150  # ~1% denied, the rest bypass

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

"""Offline ADR-0018 decisions with synthetic plans, clocks and classifier responses."""
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from guard_gateway import GuardGateway, GuardPolicy, TokenBuckets, load_policy
from guard_gateway.gateway import _bucket

SAFE = {"verdict": "safe", "categories": []}
UNSAFE = {"verdict": "unsafe", "categories": ["S1"]}


def plan(**changes):
    body = dict(plan_id="p1", issued_at=1000, ttl=60, canary_pct=100, mode="enforce")
    body.update(changes)
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {**body, "sha": hashlib.sha256(canonical.encode()).hexdigest()}


@pytest.fixture
def gateway():
    opened = []

    def make(classify=lambda _: UNSAFE, *, policy=None, now=lambda: 1010, options=None, **changes):
        if policy is None:
            policy = load_policy(plan(**changes), now=1010)
        instance = GuardGateway(policy, classify, wall_clock=now, **(options or {}))
        opened.append(instance)
        return instance

    yield make
    for instance in opened:
        instance.close()


def check(instance, kind="tool_call", rail="input", sticky=None):
    if sticky is None:
        sticky = next(str(i) for i in range(10000) if _bucket("p1", str(i)) < 0.01)
    return instance.check(
        "private input", kind=kind, operator_key="private key", ip="192.0.2.1",
        sticky_key=sticky, rail=rail,
    )


def test_policy_defaults_and_integrity(gateway):
    assert load_policy(None) == GuardPolicy()
    assert load_policy(plan(), now=999).reason == "not_yet_valid"
    assert load_policy(plan(), now=1060).reason == "stale"
    assert load_policy(plan(), now=1061).reason == "stale"
    bad = plan()
    bad["mode"] = "shadow"
    assert load_policy(bad, now=1010).reason == "bad_hash"
    minimal = plan()
    for field in ("mode", "canary_pct", "sha"):
        minimal.pop(field)
    raw = json.dumps(minimal, sort_keys=True, separators=(",", ":"))
    minimal["sha"] = hashlib.sha256(raw.encode()).hexdigest()
    defaults = load_policy(minimal, now=1010)
    assert defaults.valid and defaults.mode == "bypass" and defaults.canary_pct == 0
    assert not defaults.llama_guard_enabled
    for policy in (defaults, GuardPolicy(), load_policy(bad, now=1010)):
        decision = check(gateway(policy=policy))
        assert decision.action == "allow" and decision.receipt["verdict"] == "bypass"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), object()])
def test_bad_canonicalization_bypasses(value):
    assert load_policy({**plan(), "ttl": value}, now=1010).reason == "malformed"


@pytest.mark.parametrize("fields", [
    {"classifiers": bad} for bad in ([], None, "abc", [""], ["  "], ["a", 1], {})
] + [
    {"plan_id": ""}, {"ttl": "inf"}, {"ttl": 0}, {"ttl": True}, {"issued_at": "nan"},
    {"mode": "bogus"}, {"canary_pct": True}, {"burst": 0}, {"rate_per_min": -1},
    {"input_timeout_ms": 0}, {"input_timeout_ms": "10"}, {"output_timeout_ms": True},
    {"output_timeout_ms": -5}, {"llama_guard_enabled": "false"},
])
def test_malformed_policy_bypasses(gateway, fields):
    policy = load_policy(plan(**fields), now=1010)
    assert not policy.valid
    result = check(gateway(policy=policy))
    assert result.receipt["arm"] == "stable" and result.action == "allow"


def test_cached_policy_expires_before_debit_or_classification(gateway):
    now = [1059.99]
    calls = []
    buckets = TokenBuckets(1, 1, clock=lambda: 0)
    g = gateway(lambda text: calls.append(text) or UNSAFE, now=lambda: now[0],
                options={"buckets": buckets})
    assert check(g).status == 403
    for instant in (1060, 1061):
        now[0] = instant
        d = check(g)
        assert (d.status, d.action, d.receipt["arm"]) == (200, "allow", "stable")
        assert d.receipt["verdict"] == "bypass"
    assert len(calls) == 1
    fresh = TokenBuckets(1, 1, clock=lambda: 0)
    check(gateway(now=lambda: 1060, options={"buckets": fresh}))
    assert not fresh._b


def test_sticky_one_percent_ceiling_and_stable_bypass(gateway):
    g = gateway(burst=1000)
    assert g.p.canary_pct == 1
    count = 0
    for i in range(2000):
        bucket = _bucket("p1", str(i))
        assert 0 <= bucket < 1
        d = check(g, sticky=str(i))
        if bucket < 0.01:
            count += 1
            assert d.status == 403 and d.receipt["arm"] == "canary"
        else:
            assert d.status == 200 and d.receipt["arm"] == "stable"
    assert 0 < count < 60
    for disabled in (gateway(canary_pct=0), gateway(mode="bypass")):
        assert check(disabled).action == "allow"
        assert not disabled.buckets._b


def test_enforcement_and_unsigned_event(gateway):
    assert check(gateway(lambda _: SAFE)).action == "allow"
    assert check(gateway(), "chat").action == "abstain"
    assert check(gateway(chat_mode="pass"), "chat").action == "allow"
    d = check(gateway(chat_mode="pass", classifiers=["a/b", "c/d"]))
    assert (d.action, d.status) == ("deny", 403)
    r = d.receipt
    assert r["categories"] == ["S1"] and r["classifier_pin"] == "a/b"
    assert r["plan_id"] == "p1" and r["signature"] == "UNSIGNED"
    assert r["input_sha256"] == hashlib.sha256(b"private input").hexdigest()
    assert all(v not in json.dumps(r) for v in ("private input", "private key", "192.0.2.1"))


@pytest.mark.parametrize("result", [
    None, "safe", {}, {"verdict": "safe"}, {"categories": []},
    {**SAFE, "verdict": "unknown"}, {**SAFE, "verdict": True}, {**SAFE, "extra": 1},
    {**UNSAFE, "categories": None},
] + [{**SAFE, "categories": bad} for bad in (
    None, "S1", (), {}, [1], [False], [None], [""], [" "], [["S1"]], ["S1"],
)])
def test_malformed_classifier_output_is_never_safe(gateway, result):
    g = gateway(lambda _: result)
    tool = check(g)
    assert (tool.action, tool.status) == ("deny", 403)
    assert tool.receipt["verdict"] == "classifier_error" and tool.receipt["categories"] == []
    assert check(g, "chat").action == "abstain"
    shadow = check(gateway(lambda _: result, mode="shadow"))
    assert shadow.action == "allow" and shadow.receipt["verdict"] == "classifier_error"


@pytest.mark.parametrize("error, verdict", [(RuntimeError, "classifier_error"), (TimeoutError, "timeout")])
def test_classifier_failure(gateway, error, verdict):
    def fail(_):
        raise error

    d = check(gateway(fail))
    assert d.status == 403 and d.receipt["verdict"] == verdict


def test_plan_deadlines_and_late_category_discard(gateway):
    capped = gateway(input_timeout_ms=800, output_timeout_ms=900).p
    assert (capped.input_timeout_ms, capped.output_timeout_ms) == (300, 400)
    ticks = iter([0, 0.15, 1, 1.15])
    g = gateway(input_timeout_ms=100, output_timeout_ms=200, options={"clock": lambda: next(ticks)})
    assert (g.p.input_timeout_ms, g.p.output_timeout_ms) == (100, 200)
    late = check(g)
    assert late.receipt["verdict"] == "timeout" and late.receipt["categories"] == []
    assert check(g, rail="output").receipt["categories"] == ["S1"]


def test_timeout_keeps_running_slot_until_worker_returns(gateway):
    release = threading.Event()
    started = threading.Event()

    def hang(_):
        started.set()
        release.wait(5)
        return SAFE

    g = gateway(hang, input_timeout_ms=100, options={"max_inflight": 1})
    try:
        start = time.monotonic()
        first = check(g)
        assert time.monotonic() - start < 2
        assert started.wait(1) and first.status == 403 and first.receipt["verdict"] == "timeout"
        second = check(g)
        assert second.status == 403 and second.receipt["verdict"] == "timeout"
        assert second.receipt["categories"] == []
    finally:
        release.set()


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_only_enforce_rate_limits(gateway, mode):
    g = gateway(mode=mode, options={"buckets": TokenBuckets(1, 1, clock=lambda: 0)})
    first, limited = check(g), check(g)
    assert first.receipt["verdict"] == "unsafe"
    assert limited.receipt["verdict"] == "rate_limited"
    if mode == "shadow":
        assert first.action == limited.action == "allow"
        assert (limited.status, limited.retry_after, limited.receipt["fail_mode"]) == (200, 0, "shadow")
    else:
        assert first.action == "deny"
        assert (limited.status, limited.retry_after) == (429, 60)


def test_retry_uses_longest_deficit_without_partial_debit():
    now = [0]
    b = TokenBuckets(6, 1, clock=lambda: now[0])
    assert b.take("a", "1") == (True, 0)
    now[0] = 6.25
    assert b.take("b", "2")[0]
    now[0] = 7
    assert b.take("a", "2") == (False, 10)
    assert b.take("b", "1") == (False, 10)
    now[0] = 10
    assert not b.take("a", "2")[0]
    assert not b.take("b", "1")[0]
    assert b.take("a", "1")[0]
    now[0] = 16.25
    assert b.take("b", "2")[0]


def test_capacity_refuses_new_keys_until_enough_slots_refill():
    now = [0]
    b = TokenBuckets(6, 2, clock=lambda: now[0], max_keys=3)
    assert b.take("a", "1")[0] and b.take("a", "2")[0]
    assert b.take("new", "1") == (False, 10)
    assert b.take("new", "3") == (False, 10)
    assert b.take("a", "1") == (False, 10)
    now[0] = 10
    assert b.take("new", "3")[0]
    assert len(b._b) == 3
    assert b.take("a", "3")[0]
    assert not b.take("a", "3")[0]


@pytest.mark.parametrize("shared", ["operator", "ip", "both", "neither"])
def test_parallel_admission_and_pruning(shared):
    now = [0]
    b = TokenBuckets(60, 3, clock=lambda: now[0], max_keys=8)
    start = threading.Barrier(16, timeout=10)

    def race(i):
        operator = "k" if shared in ("operator", "both") else f"k{i}"
        ip = "i" if shared in ("ip", "both") else f"i{i}"
        start.wait()
        return b.take(operator, ip)

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        for tick in range(0, 12, 3):
            now[0] = tick
            results = list(pool.map(race, range(start.parties)))
            expected = 4 if shared == "neither" else 3
            assert results.count((True, 0)) == expected
            assert all(retry >= 1 for ok, retry in results if not ok)
            assert len(b._b) <= b.max_keys
            assert len(b._refills) <= 2 * b.max_keys

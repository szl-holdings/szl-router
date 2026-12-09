from szl_router.health import health_payload

def test_health_payload():
    p=health_payload()
    assert p["status"]=="ok"
    assert p["service"]=="szl-router"
    assert p["contract"]=="szl.wiring.v1"

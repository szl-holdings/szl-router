"""Read-only health contract for SZL router."""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

def health_payload() -> dict[str, str]:
    try: package_version = version("szl-router")
    except PackageNotFoundError: package_version = "0.0.0+source"
    return {"status":"ok","service":"szl-router","version":package_version,"contract":"szl.wiring.v1"}

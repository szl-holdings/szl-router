"""Read the provider's content permissions for the existing Router flagship."""
from datetime import datetime, timezone
import json
import os

if __package__:
    from .hf_space_bootstrap import TARGET_REPO_ID
else:
    from hf_space_bootstrap import TARGET_REPO_ID


def check_access(api):
    """Return only scope outcomes and an HTTP status, never provider response text."""
    result = {
        "schema": "szl.router-flagship-access/v1",
        "repo_id": TARGET_REPO_ID,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "read": "NOT_CHECKED",
        "content_write": "NOT_CHECKED",
        "status": "CREDENTIAL_MISSING" if api is None else "UNVERIFIED",
        "http_status": None,
    }
    if api is None:
        return result
    for scope, write in (("read", False), ("content_write", True)):
        try:
            api.auth_check(repo_id=TARGET_REPO_ID, repo_type="space", write=write)
        except Exception as error:
            code = getattr(getattr(error, "response", None), "status_code", None)
            result["http_status"] = code if type(code) is int else None
            if code in (401, 403):
                result[scope] = result["status"] = "DENIED"
            else:
                result[scope] = "UNVERIFIED"
            return result
        result[scope] = "ALLOWED"
    result["status"] = "CONTENT_WRITE_ALLOWED"
    return result


if __name__ == "__main__":
    from huggingface_hub import HfApi

    token = os.getenv("HF_TOKEN", "").strip()
    receipt = check_access(HfApi(endpoint="https://huggingface.co", token=token) if token else None)
    print(json.dumps(receipt, sort_keys=True))
    raise SystemExit(0 if receipt["status"] == "CONTENT_WRITE_ALLOWED" else 1)

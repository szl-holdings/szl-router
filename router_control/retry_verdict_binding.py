"""MF3 verdict chain-binding: extends the attempt hash chain with the
verdict and automatic_retry_safe at finalize so a consistent verdict+safe
swap breaks offline verification. Fail-closed.
"""

from __future__ import annotations

import hmac

try:
    from router_control.retry import (
        VERDICTS,
        RECEIPT_FIELDS,
        finalize,
        extend_chain,
        verify_chain,
        _require_hex64,
    )
except ImportError:  # Direct test runs with router_control on sys.path.
    from retry import (
        VERDICTS,
        RECEIPT_FIELDS,
        finalize,
        extend_chain,
        verify_chain,
        _require_hex64,
    )

__all__ = [
    "RECEIPT_BOUND_FIELDS",
    "bind_verdict_head",
    "finalize_chained",
    "verify_chain_chained",
]


RECEIPT_BOUND_FIELDS = frozenset(RECEIPT_FIELDS) | {"verdict_chain_head"}


def bind_verdict_head(
    chain_head,
    request_id,
    pdigest,
    verdict,
    automatic_retry_safe,
) -> str:
    """Bind the final verdict and derived safety flag to the attempt head."""
    _require_hex64(chain_head, "chain_head")
    _require_hex64(pdigest, "policy_digest")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    if not isinstance(automatic_retry_safe, bool):
        raise ValueError("automatic_retry_safe must be a bool")
    return extend_chain(
        chain_head,
        {
            "binding": "verdict-v1",
            "request_id": request_id,
            "policy_digest": pdigest,
            "verdict": verdict,
            "automatic_retry_safe": automatic_retry_safe,
        },
    )


def finalize_chained(
    request_id,
    pdigest,
    attempts,
    chain_head,
    verdict,
    idempotency="idempotent",
) -> dict:
    """Finalize a receipt and extend it with its verdict-binding head."""
    receipt = finalize(
        request_id,
        pdigest,
        attempts,
        chain_head,
        verdict,
        idempotency=idempotency,
    )
    receipt["verdict_chain_head"] = bind_verdict_head(
        chain_head,
        request_id,
        pdigest,
        verdict,
        receipt["automatic_retry_safe"],
    )
    return receipt


def verify_chain_chained(receipt) -> bool:
    """Verify both the base attempt chain and the verdict binding."""
    try:
        if not isinstance(receipt, dict):
            return False
        if set(receipt.keys()) != RECEIPT_BOUND_FIELDS:
            return False

        base_receipt = dict(receipt)
        base_receipt.pop("verdict_chain_head")
        if not verify_chain(base_receipt):
            return False

        expected = bind_verdict_head(
            receipt["chain_head"],
            receipt["request_id"],
            receipt["policy_digest"],
            receipt["verdict"],
            receipt["automatic_retry_safe"],
        )
        return hmac.compare_digest(expected, receipt["verdict_chain_head"])
    except Exception:
        return False

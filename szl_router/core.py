"""
SZL Router — our own unified, OpenAI-compatible LLM router.

Design goals (learned from the leaders — LiteLLM, OpenRouter, RouteLLM — then
made our own, leaner):
  * ONE OpenAI-compatible surface in front of many upstreams.
  * Sovereign-first routing: try our own metal (GPU on our box) before any
    third-party grid tier, before any paid tier.
  * Honest provenance on every answer: served_by, base_url, sovereign,
    energy_source, tier, attempts. Grid candidates are never sovereign or
    presumed free from provider identity alone.
  * Keys ONLY from the environment. Nothing secret is ever written to disk.
  * No half-state: a logical model either resolves to a working upstream or the
    call fails loud with the full attempt trail.

The call layer here is pure stdlib (urllib) on purpose, so it runs anywhere with
zero install and is trivially testable. The HTTP server wrapper lives in app.py.
"""

from __future__ import annotations

import base64
import binascii
import contextvars
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import random
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from . import spend_guard  # Legacy offline paid estimate and advisory ledger.
except ImportError:  # test harness imports `core` top-level (sys.path=szl_router)
    import spend_guard  # type: ignore

try:
    from .request_budget import BudgetStop, RequestBudget
except ImportError:  # test harness imports `core` top-level (sys.path=szl_router)
    from request_budget import BudgetStop, RequestBudget  # type: ignore


# ---------------------------------------------------------------------------
# Provider registry. base_url is the OpenAI-compatible root (ends before /chat).
# sovereign is TRUE only for hardware we own/control. energy_source is honest:
# "grid" for third-party clouds; "self-hosted" for our own metal (still grid
# power today — flip to "solar"/"renewable" only when that is literally true).
# ---------------------------------------------------------------------------
def _normalize_base(url: str) -> str:
    """Normalize an OpenAI-compatible base URL.

    A bare host (scheme://host:port with no path) gets `/v1` appended — this is
    what Ollama / vLLM expose. URLs that already carry a path are left as-is."""
    u = url.strip().rstrip("/")
    if not u:
        return ""
    after = u.split("://", 1)[-1]
    if "/" not in after:  # no path component at all -> bare host:port
        return u + "/v1"
    return u


@dataclass(frozen=True)
class Provider:
    name: str
    base_url_env: str          # env var holding base url, OR ""
    base_url_default: str      # fallback literal base url
    key_env: str               # env var holding the api key ("" = no key needed)
    sovereign: bool
    energy_source: str
    note: str = ""
    enable_env: str = ""      # optional operator opt-in; default disabled

    def base_url(self) -> str:
        if self.base_url_env:
            v = os.environ.get(self.base_url_env, "").strip()
            if v:
                return _normalize_base(v)
        return _normalize_base(self.base_url_default) if self.base_url_default else ""

    def api_key(self) -> Optional[str]:
        if not self.key_env:
            return None
        return os.environ.get(self.key_env, "").strip() or None

    def available(self) -> bool:
        if self.enable_env and os.environ.get(self.enable_env, "").lower() not in {"1", "true", "yes", "on"}:
            return False
        if not self.base_url():
            return False
        if self.key_env:
            return self.api_key() is not None
        return True


PROVIDERS: Dict[str, Provider] = {
    # Explicit opt-in only: local_ollama:<installed-model>. No key, remote URL,
    # model download, or cloud fallback; existing logical routes are unchanged.
    "local_ollama": Provider(
        name="local_ollama", base_url_env="",
        base_url_default="http://127.0.0.1:11434/v1", key_env="",
        sovereign=True, energy_source="self-hosted",
        note="Loopback Ollama; explicit local model, energy unmeasured.",
        enable_env="SZL_LOCAL_OLLAMA_ENABLE",
    ),
    # --- sovereign: our own hardware (preferred) -----------------------------
    "box_gpu": Provider(
        name="box_gpu",
        base_url_env="A11OY_MODEL_BASE_URL",
        base_url_default="",
        key_env="A11OY_GPU_TOKEN",
        sovereign=True,
        energy_source="self-hosted",
        note="Tailscale Ollama on our own GPU node.",
    ),
    "nvidia_gpu": Provider(
        name="nvidia_gpu",
        base_url_env="NVIDIA_GPU_BASE_URL",
        base_url_default="",
        key_env="NVIDIA_GPU_TOKEN",
        sovereign=True,
        energy_source="self-hosted",
        note="Founder's rented NVIDIA GPU (vLLM/NIM/Ollama). Set the two envs to arm.",
    ),
    "omen_gpu": Provider(
        name="omen_gpu",
        base_url_env="OMEN_GPU_BASE_URL",
        base_url_default="",
        key_env="OMEN_GPU_TOKEN",
        sovereign=True,
        energy_source="self-hosted",
        note="Always-on HOME node (OMEN RTX 4060 Ti 8GB) on the founder tailnet. "
             "Set OMEN_GPU_BASE_URL=http://<omen-host>:11434/v1 to arm. Preferred "
             "for low-latency small jobs + embeddings so the TRAVELING laptop is not "
             "the sole worker. Each sovereign node is a SEPARATE worker — placement + "
             "sequential failover only; VRAM is NEVER fused/combined.",
    ),
    # --- third-party grid candidates (not price/quota qualified) -------------
    "groq": Provider(
        name="groq",
        base_url_env="GROQ_BASE_URL",
        base_url_default="https://api.groq.com/openai/v1",
        key_env="GROQ_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Cloud inference candidate; model pricing and quota unverified.",
    ),
    "nvidia_nim": Provider(
        name="nvidia_nim",
        base_url_env="NVIDIA_NIM_BASE_URL",
        base_url_default="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_NIM_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="NVIDIA-hosted NIM catalog; model pricing and quota unverified.",
    ),
    "zhipu": Provider(
        name="zhipu",
        base_url_env="ZHIPU_BASE_URL",
        base_url_default="https://open.bigmodel.cn/api/paas/v4",
        key_env="ZHIPU_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Zhipu GLM API. glm-5.3 and glm-5.3-flash owner-qualified 2026-11-19 (strict pre-call USD reservation); all other models unverified.",
    ),
    "siliconflow": Provider(
        name="siliconflow",
        base_url_env="SILICONFLOW_BASE_URL",
        base_url_default="https://api.siliconflow.com/v1",
        key_env="SILICONFLOW_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Inference API candidate; model pricing, quota, and terms unverified.",
    ),
    "cerebras": Provider(
        name="cerebras",
        base_url_env="CEREBRAS_BASE_URL",
        base_url_default="https://api.cerebras.ai/v1",
        key_env="CEREBRAS_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Cloud inference candidate; model pricing and quota unverified.",
    ),
    "openrouter": Provider(
        name="openrouter",
        base_url_env="OPENROUTER_BASE_URL",
        base_url_default="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Aggregator candidate; :free suffix does not qualify pricing or quota.",
    ),
    "google": Provider(
        name="google",
        base_url_env="GEMINI_BASE_URL",
        base_url_default="https://generativelanguage.googleapis.com/v1beta/openai",
        key_env="GEMINI_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Gemini API candidate; pricing, quota, terms, and data use unverified.",
    ),
    # --- qualified paid grid (owner-qualified 2026-11-16) --------------------
    "openai": Provider(
        name="openai",
        base_url_env="OPENAI_BASE_URL",
        base_url_default="https://api.openai.com/v1",
        key_env="OPENAI_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Owner-qualified paid route; served only under a strict pre-call USD reservation (kill switch, max_tokens ceiling, spend cap).",
    ),
    # --- paid grid candidate (blocked until qualified) -----------------------
    "moonshot": Provider(
        name="moonshot",
        base_url_env="MOONSHOT_BASE_URL",
        base_url_default="https://api.moonshot.ai/v1",
        key_env="KIMI_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="Kimi paid cloud. kimi-k3.1-pro owner-qualified 2026-11-19 (strict pre-call USD reservation); other Kimi models stay blocked paid-grid.",
    ),
    # --- Nemotron via HF Inference Router (owner-qualified 2026-12-07) -------
    "nemotron_hf_router": Provider(
        name="nemotron_hf_router",
        base_url_env="HF_ROUTER_BASE_URL",
        base_url_default="https://router.huggingface.co/v1",
        key_env="HF_ROUTER_TOKEN",
        sovereign=False,
        energy_source="grid",
        note="NVIDIA Nemotron-3-Nano-30B-A3B-BF16 via the HF Inference Router "
             "(metered; rail-tested 2026-12-07 nonce SZL-OPS24-NEMO-TEST-5e31, "
             "HTTP 200 1.69s ~$0.00003/short call). Owner-qualified for PRODUCTION "
             "routing 2026-12-07. NOT sovereign; grid tier; skipped at call time "
             "when HF_ROUTER_TOKEN is unset, never faked.",
    ),
    # --- config-selected SaladCloud serving upstream (org alloyscape) ---------
    # Inert unless the operator selects it with SZL_ROUTER_BACKEND=salad. It is
    # never added to the default logical routes, and a direct salad:<model>
    # override is refused unless salad is the selected backend. Rented Salad
    # GPUs are NOT own metal, so sovereign stays false.
    "salad": Provider(
        name="salad",
        base_url_env="SZL_SALAD_SERVING_BASE_URL",
        base_url_default="",
        key_env="SZL_SALAD_SERVING_API_KEY",
        sovereign=False,
        energy_source="grid",
        note="SaladCloud (org alloyscape) OpenAI-compatible serving endpoint. "
             "Config-selected only (SZL_ROUTER_BACKEND=salad); needs URL, key and "
             "SZL_SALAD_SERVING_MODEL or the call fails closed. Laptop Ollama "
             "(box_gpu) stays the default and the fallback. Key sent as Salad-Api-Key.",
    ),
}


# ---------------------------------------------------------------------------
# Logical model routes. Each logical name resolves to an ORDERED fallback list
# of (provider, upstream_model). Order encodes the doctrine: sovereign first,
# then grid candidates, then paid. Cloud candidates are skipped even if a key
# is present; key availability does not establish price, quota, or a spend cap.
# ---------------------------------------------------------------------------
Route = Tuple[str, str]

MODEL_ROUTES: Dict[str, List[Route]] = {
    # Nemotron production logical model (owner-qualified 2026-12-07): NVIDIA
    # Nemotron-3-Nano-30B-A3B-BF16 through the HF router, NIM as grid fallback.
    "szl-nemotron": [
        ("nemotron_hf_router", "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16"),
        ("nvidia_nim", "nvidia/nemotron-3-nano-30b-a3b"),
    ],
    # Nemotron + Kimi Pro as ONE production route (owner-qualified 2026-12-07):
    # Nemotron-3-Nano-30B-A3B-BF16 first (grid, metered), Kimi Pro as paid fallback
    # under the existing strict pre-call USD reservation (owner-qualified 2026-11-19).
    "szl-nemokimi": [
        ("nemotron_hf_router", "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16"),
        ("moonshot", "kimi-k3.1-pro"),
    ],
    # general brain. Sovereign-first: our own GPU (llama3.1:8b on the laptop)
    # is preferred even though it is smaller than the 70B grid models — running
    # on our own metal is the point. Grid 70Bs are the fallback if the GPU is off.
    "szl-large": [
        # sovereign FIRST (doctrine unchanged): our own metal, even if smaller.
        ("box_gpu", "llama3.1:8b"),
        ("nvidia_gpu", "llama3.1:8b"),
        ("omen_gpu", "llama3.1:8b"),
        # Grid candidates remain listed for later model-specific qualification.
        # They are skipped until pricing and quota are verified.
        ("groq", "deepseek-r1-distill-llama-70b"),
        ("nvidia_nim", "deepseek-ai/deepseek-r1"),
        ("cerebras", "gpt-oss-120b"),
        ("openrouter", "qwen/qwen3-next-80b-a3b-instruct:free"),
        ("google", "gemini-2.5-flash"),
        # Further grid candidates, then the still-blocked paid candidate.
        ("groq", "llama-3.3-70b-versatile"),
        ("nvidia_nim", "meta/llama-3.3-70b-instruct"),
        ("nemotron_hf_router", "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16"),
        # Moonshot's K2 series closed to new users on 2026-10-31 with
        # retirement planned by end of 2026-12 (BenchLM 2026-11-18). The row
        # stays a BLOCKED paid-grid candidate: key presence never qualifies a
        # route.
        ("moonshot", "kimi-k2.5"),
        # OWNER-QUALIFIED paid tail (2026-11-19, owner: "green light to it
        # all"). The 2026-11-19 frontier-board candidates moved here from the
        # unqualified grid after per-model pricing verification and upstream
        # model-ID re-verification (docs.z.ai; platform.kimi.ai). Strictly
        # AFTER every sovereign and grid candidate, and served ONLY under the
        # strict pre-call USD reservation (kill switch, mandatory max_tokens
        # ceiling, spend cap). NOT sovereign. Cheaper reviewed rates first:
        # glm-5.3 $1.40/$4.40, then kimi-k3.1-pro $2/$10 per 1M.
        ("zhipu", "glm-5.3"),
        ("moonshot", "kimi-k3.1-pro"),
        # Owner-qualified paid fallback (2026-11-16). Deliberately LAST in the
        # chain: sovereign first, then grid, and paid only as the last resort,
        # and then only after a strict pre-call USD reservation passes.
        ("openai", "gpt-5.4"),
    ],
    # low-latency small brain. OFFLOAD doctrine: prefer the always-on HOME node
    # (omen_gpu) FIRST for small/fast jobs so the TRAVELING Blackwell laptop
    # (box_gpu) is not the sole worker. If OMEN is not armed/reachable this
    # falls through honestly to the laptop, then grid candidates. Each is a
    # separate sovereign worker (sequential failover, never fused VRAM).
    "szl-fast": [
        ("omen_gpu", "llama3.1:8b"),
        ("box_gpu", "llama3.1:8b"),
        ("nvidia_gpu", "llama3.1:8b"),
        # Grid candidates retained for later model-specific qualification.
        ("cerebras", "gpt-oss-120b"),
        ("groq", "llama-3.1-8b-instant"),
        ("nvidia_nim", "meta/llama-3.1-8b-instruct"),
        ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
        # OWNER-QUALIFIED paid (2026-11-19). GLM-5.3-Flash verified on the
        # official Z.AI pricing page at $0.15/$0.50 per 1M (input/output):
        # the cheapest reviewed paid route for the fast tier. Served ONLY
        # under the strict pre-call USD reservation, strictly after
        # sovereign and grid candidates. NOT sovereign.
        ("zhipu", "glm-5.3-flash"),
        # Owner-qualified paid fallback (2026-11-16), strictly last resort.
        ("openai", "gpt-5-mini"),
    ],
    # coding brain
    "szl-coder": [
        ("box_gpu", "qwen2.5-coder:7b"),
        ("nvidia_gpu", "qwen2.5-coder:7b"),
        ("omen_gpu", "qwen2.5-coder:7b"),
        # Grid candidates retained for later model-specific qualification.
        ("groq", "deepseek-r1-distill-llama-70b"),
        ("openrouter", "qwen/qwen3-next-80b-a3b-instruct:free"),
        ("nvidia_nim", "deepseek-ai/deepseek-coder-6.7b-instruct"),
        ("groq", "llama-3.3-70b-versatile"),
        # Owner-qualified paid fallback (2026-11-16), strictly last resort.
        ("openai", "gpt-5.4"),
    ],
}

# Embeddings routes. Same sovereign-first doctrine, but for embeddings we bias
# the always-on HOME node (omen_gpu) FIRST so the embeddings/RAG lane lives on
# the always-on desktop and the TRAVELING laptop is not pinned as the embeddings
# dependency. Served through the OpenAI-compatible /v1/embeddings surface in
# app.py. Honest provenance is identical to chat. There is no qualified cloud
# embeddings route here, so the sovereign nodes are the route; if none
# is armed the call fails loud (no fabricated vector).
EMBED_ROUTES: Dict[str, List[Route]] = {
    "bge-large": [
        ("omen_gpu", "bge-large"),
        ("box_gpu", "bge-large"),
        ("nvidia_gpu", "bge-large"),
    ],
}

DEFAULT_MODEL = "szl-large"



# ---------------------------------------------------------------------------
# Provenance + result types
# ---------------------------------------------------------------------------
@dataclass
class Attempt:
    provider: str
    upstream_model: str
    ok: bool
    status: Optional[int] = None
    error: Optional[str] = None
    latency_ms: Optional[int] = None


@dataclass
class Provenance:
    served_by: Optional[str] = None        # "provider:upstream_model"
    provider: Optional[str] = None
    upstream_model: Optional[str] = None
    base_url: Optional[str] = None
    sovereign: bool = False
    energy_source: Optional[str] = None
    tier: Optional[str] = None             # sovereign | unqualified-grid | paid-grid | qualified-paid
    attempts: List[Attempt] = field(default_factory=list)
    # Set ONLY for the opt-in "szl-auto" logical model: the honest, deterministic
    # routing decision (complexity heuristic + chosen real logical model). Absent
    # for every other model so their provenance shape stays byte-identical.
    routing: Optional[Dict[str, Any]] = None
    # Honest per-call USD cost block for the SERVED route (see _cost_detail):
    # paid tier -> the spend-guard's auditable estimate (labelled estimated:true);
    # sovereign tier -> $0.00 vendor charge with an explicit basis string.
    # Additive: only present once a route is served.
    cost: Optional[Dict[str, Any]] = None
    # Present only when the caller supplied a RequestBudget. Absent otherwise,
    # so unbudgeted provenance stays the previous shape.
    request_id: Optional[str] = None
    policy_revision: Optional[str] = None
    terminal_reason: Optional[str] = None
    attempt_ceiling: Optional[int] = None
    attempts_reserved: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "served_by": self.served_by,
            "provider": self.provider,
            "upstream_model": self.upstream_model,
            "base_url": self.base_url,
            "sovereign": self.sovereign,
            "energy_source": self.energy_source,
            "tier": self.tier,
            "attempts": [a.__dict__ for a in self.attempts],
        }
        if self.routing is not None:
            d["routing"] = self.routing
        if self.cost is not None:
            d["cost"] = self.cost
        if self.request_id is not None:
            d["request_id"] = self.request_id
            d["policy_revision"] = self.policy_revision
            d["terminal_reason"] = self.terminal_reason
            d["attempt_ceiling"] = self.attempt_ceiling
            d["attempts_reserved"] = self.attempts_reserved
        return d


# Owner-qualified paid routes as (provider_name, upstream_model) pairs.
# Owner 2026-11-19 directive: "give it green light to it all". Per-model
# qualification NEVER qualifies the provider's other models: moonshot
# kimi-k3.1-pro is qualified while the retiring kimi-k2.5 stays a blocked
# paid-grid candidate; zhipu glm-5.3 / glm-5.3-flash are qualified while
# every other zhipu model stays unqualified grid.
QUALIFIED_PAID_ROUTES = {
    ("moonshot", "kimi-k3.1-pro"),
    ("zhipu", "glm-5.3"),
    ("zhipu", "glm-5.3-flash"),
}


def _tier_of(p: Provider, upstream_model: Optional[str] = None) -> str:
    if p.name == "salad":
        # Rented SaladCloud serving, reachable only when config-selected
        # (SZL_ROUTER_BACKEND=salad). Not sovereign: not our own metal. Cost is
        # Salad hourly container billing, not per-token, so never $0-claimed.
        return "salad-serving"
    if p.sovereign:
        return "sovereign"
    if (p.name, upstream_model) in QUALIFIED_PAID_ROUTES:
        # Owner-qualified 2026-11-19: per-model pricing verified against the
        # official vendor pricing pages (Kimi Platform: kimi-k3.1-pro
        # $2/$10 per 1M, $0.20 cache-hit input; Z.AI docs: glm-5.3
        # $1.40/$4.40, glm-5.3-flash $0.15/$0.50 per 1M), and upstream model
        # IDs re-verified at qualification time (platform.kimi.ai; docs.z.ai).
        # Served ONLY under the same strict pre-call USD reservation as the
        # 2026-11-16 OpenAI qualification: kill switch, mandatory max_tokens
        # ceiling, spend cap. NOT sovereign.
        return "qualified-paid"
    if p.name == "openai":
        # Owner-qualified 2026-11-16 ("use the API with money"): exact pricing
        # reviewed, strict pre-call USD reservation implemented. NOT sovereign.
        return "qualified-paid"
    if p.name == "moonshot":
        return "paid-grid"
    # Provider identity (or a :free model suffix) cannot prove model-specific
    # pricing, quota, account eligibility, or terms.
    return "unqualified-grid"


class RouterError(RuntimeError):
    def __init__(self, message: str, attempts: List[Attempt],
                 terminal_reason: Optional[str] = None):
        super().__init__(message)
        self.attempts = attempts
        self.terminal_reason = terminal_reason


# ---------------------------------------------------------------------------
# Config-selected backend: laptop Ollama (default) or SaladCloud serving.
#
#   SZL_ROUTER_BACKEND              unset/""/"laptop" -> laptop Ollama routes,
#                                   unchanged. "salad" -> Salad first, laptop
#                                   Ollama routes after it as fallback.
#                                   Any other value -> fail closed.
#   SZL_SALAD_SERVING_BASE_URL      OpenAI-compatible root on the Salad
#                                   Container Gateway (https://<domain>.salad.cloud[/v1]).
#   SZL_SALAD_SERVING_API_KEY       sent upstream as `Salad-Api-Key`.
#   SZL_SALAD_SERVING_MODEL         upstream model id the Salad endpoint serves.
#
# Values come only from the environment. Nothing here logs or returns them.
# ---------------------------------------------------------------------------
BACKEND_ENV = "SZL_ROUTER_BACKEND"
SALAD_PROVIDER = "salad"
SALAD_MODEL_ENV = "SZL_SALAD_SERVING_MODEL"
SALAD_AUTH_SCHEME_ENV = "SZL_SALAD_SERVING_AUTH_SCHEME"
SALAD_AUTH_SALAD_API_KEY = "salad-api-key"
SALAD_AUTH_BEARER = "bearer"
BACKEND_LAPTOP = "laptop"
BACKEND_SALAD = "salad"
BACKEND_INVALID = "invalid"


class BackendConfigError(RouterError):
    """The selected backend cannot be used as configured. Fail closed: no
    upstream (including the laptop fallback) is contacted."""


def selected_backend() -> str:
    raw = os.environ.get(BACKEND_ENV, "").strip().lower()
    if raw in ("", BACKEND_LAPTOP):
        return BACKEND_LAPTOP
    if raw == BACKEND_SALAD:
        return BACKEND_SALAD
    return BACKEND_INVALID


def _salad_url_problem(url: str) -> Optional[str]:
    """Salad Container Gateway is HTTPS-only; refuse anything else, and refuse
    credentials embedded in the URL (they would leak into logs/provenance).
    Malformed URLs are configuration problems, never call-time failures:
    urlsplit and the hostname/port properties can raise ValueError, which
    must surface here instead of escaping as a transport error."""
    if not url:
        return "SZL_SALAD_SERVING_BASE_URL unset"
    try:
        parts = urllib.parse.urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return "SZL_SALAD_SERVING_BASE_URL has an invalid hostname or port"
    if parts.scheme != "https" or not hostname:
        return "SZL_SALAD_SERVING_BASE_URL must be an https:// URL"
    if any(c.isspace() for c in hostname):
        return "SZL_SALAD_SERVING_BASE_URL must have a valid hostname"
    if port is not None and not 1 <= port <= 65535:
        return "SZL_SALAD_SERVING_BASE_URL port must be between 1 and 65535"
    if parts.username is not None or parts.password is not None:
        return "SZL_SALAD_SERVING_BASE_URL must not embed credentials"
    if parts.query or parts.fragment:
        return "SZL_SALAD_SERVING_BASE_URL must not carry a query or fragment"
    if parts.path not in ("", "/v1"):
        return "SZL_SALAD_SERVING_BASE_URL must point at the /v1 API root"
    return None


def salad_backend_state() -> Dict[str, Any]:
    """Configuration-only view of the Salad upstream. Reports env NAMES and
    booleans, never values."""
    p = PROVIDERS[SALAD_PROVIDER]
    url = p.base_url()
    url_problem = _salad_url_problem(url)
    key_set = p.api_key() is not None
    model = os.environ.get(SALAD_MODEL_ENV, "").strip()
    missing = []
    if url_problem:
        missing.append(url_problem)
    if not key_set:
        missing.append(f"{p.key_env} unset")
    if not model:
        missing.append(f"{SALAD_MODEL_ENV} unset")
    try:
        salad_auth_scheme()
    except BackendConfigError as exc:
        missing.append(str(exc))
    return {
        "selected": selected_backend(),
        "default_backend": BACKEND_LAPTOP,
        "fallback_backend": BACKEND_LAPTOP,
        "salad": {
            "configured": not missing,
            "url_env": p.base_url_env,
            "key_env": p.key_env,
            "model_env": SALAD_MODEL_ENV,
            "url_set": bool(url),
            "key_set": key_set,
            "model_set": bool(model),
            "upstream_auth_header": _salad_auth_header_name(),
            "problems": missing,
        },
    }


def _salad_ready_or_raise(model: str) -> str:
    state = salad_backend_state()
    if state["selected"] == BACKEND_INVALID:
        raise BackendConfigError(
            f"{BACKEND_ENV} has an unknown value; allowed: unset, "
            f"'{BACKEND_LAPTOP}', '{BACKEND_SALAD}'",
            [Attempt(SALAD_PROVIDER, "", ok=False, error="backend selector invalid")],
            terminal_reason="backend_config_invalid")
    if not state["salad"]["configured"]:
        raise BackendConfigError(
            "salad backend selected but not configured: "
            + "; ".join(state["salad"]["problems"]),
            [Attempt(SALAD_PROVIDER, "", ok=False,
                     error="salad backend selected but not configured")],
            terminal_reason="backend_config_missing")
    return os.environ.get(SALAD_MODEL_ENV, "").strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def probe_salad_upstream(timeout: float = 5.0) -> Dict[str, Any]:
    """Read-only health check of the Salad serving upstream: GET {base}/models.

    Never generates tokens. Reports status only; never the URL, key, or body.
    verdict: NOT_CONFIGURED | OK | MODEL_NOT_LISTED | HTTP_<code> | UNREACHABLE.
    """
    state = salad_backend_state()["salad"]
    out: Dict[str, Any] = {
        "backend": SALAD_PROVIDER,
        "configured": state["configured"],
        "selected": selected_backend(),
        "check": "GET {SZL_SALAD_SERVING_BASE_URL}/models",
        "verdict": "NOT_CONFIGURED",
        "http_status": None,
        "model_listed": None,
        "latency_ms": None,
    }
    if not state["configured"]:
        return out
    p = PROVIDERS[SALAD_PROVIDER]
    url = p.base_url() + "/models"
    headers = _upstream_headers(p)
    headers.pop("Content-Type", None)
    req = urllib.request.Request(url, headers=headers, method="GET")
    t0 = time.time()
    try:
        # Never follow redirects: a redirect could carry Salad-Api-Key to
        # another host.
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            status = resp.status
            body = resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        out["http_status"] = e.code
        out["verdict"] = f"HTTP_{e.code}"
        out["latency_ms"] = _latency_ms_safe(t0)
        return out
    except Exception as e:  # noqa: BLE001 - report class only, never the URL
        out["verdict"] = "UNREACHABLE"
        out["error_type"] = type(e).__name__
        out["latency_ms"] = _latency_ms_safe(t0)
        return out
    out["http_status"] = status
    out["latency_ms"] = _latency_ms_safe(t0)
    want = os.environ.get(SALAD_MODEL_ENV, "").strip()
    listed = None
    try:
        data = json.loads(body.decode("utf-8"))
        rows = data.get("data") if isinstance(data, dict) else None
        if isinstance(rows, list):
            listed = any(isinstance(r, dict) and r.get("id") == want for r in rows)
    except (ValueError, UnicodeDecodeError):
        listed = None
    out["model_listed"] = listed
    if not (200 <= status < 300):
        out["verdict"] = f"HTTP_{status}"
    elif listed is False:
        out["verdict"] = "MODEL_NOT_LISTED"
    else:
        out["verdict"] = "OK"
    return out


def _latency_ms_safe(t0: float) -> int:
    return int((time.time() - t0) * 1000)


def apply_backend_selection(model: str, routes: List[Route]) -> List[Route]:
    """Return the ordered routes for `model` under the selected backend.

    laptop (default): routes unchanged, except a direct salad:<model> override
      is refused (Salad is config-selected only).
    salad: [("salad", SZL_SALAD_SERVING_MODEL)] first, then only the laptop
      Ollama route (box_gpu); grid/paid routes are never Salad fallbacks.
      For a direct salad:<model> override the caller's upstream model is kept.
      Missing/invalid Salad config raises BackendConfigError (fail closed)."""
    backend = selected_backend()
    direct_salad = bool(routes) and all(r[0] == SALAD_PROVIDER for r in routes)
    if backend != BACKEND_SALAD:
        if direct_salad:
            raise BackendConfigError(
                f"provider 'salad' is config-selected only: set {BACKEND_ENV}=salad",
                [Attempt(SALAD_PROVIDER, routes[0][1], ok=False,
                         error="salad not selected")],
                terminal_reason="backend_not_selected")
        if backend == BACKEND_INVALID:
            raise BackendConfigError(
                f"{BACKEND_ENV} has an unknown value; allowed: unset, "
                f"'{BACKEND_LAPTOP}', '{BACKEND_SALAD}'",
                [Attempt("router", model, ok=False, error="backend selector invalid")],
                terminal_reason="backend_config_invalid")
        return routes
    salad_model = _salad_ready_or_raise(model)
    if direct_salad:
        return routes
    # Only the laptop Ollama route (box_gpu) is an eligible Salad fallback:
    # grid and paid routes are never contacted on the Salad path.
    rest = [r for r in routes if r[0] != SALAD_PROVIDER and r[0] == "box_gpu"]
    return [(SALAD_PROVIDER, salad_model)] + rest


# ---------------------------------------------------------------------------
# Upstream connection pool (keep-alive).
#
# Replaces per-call urllib.urlopen (fresh TCP+TLS handshake every request) with
# a bounded pool of keep-alive http.client connections, keyed by (scheme, host,
# port). Pure stdlib so it still runs anywhere with zero install. Transport-only:
# the request shape, headers (incl. the Groq Cloudflare User-Agent quirk), and
# JSON contract are byte-for-byte what _post_chat/_post_embeddings sent before.
# A connection that errors or returns a non-keep-alive response is dropped, not
# reused — so correctness never depends on the pool being warm.
# ---------------------------------------------------------------------------
_POOL_MAX_PER_HOST = 4    # idle keep-alive conns kept per (scheme, host, port)
_POOL_MAX_HOSTS = 16      # distinct hosts tracked before we stop caching new ones

# Set only around a budgeted dispatch. While set, request_json must not send
# a second request on its own: that resend would be an uncounted attempt.
_REQUEST_BUDGET: "contextvars.ContextVar[Optional[RequestBudget]]" = contextvars.ContextVar(
    "szl_request_budget", default=None,
)


class _ConnectionPool:
    def __init__(self, max_per_host: int = _POOL_MAX_PER_HOST,
                 max_hosts: int = _POOL_MAX_HOSTS):
        self._max_per_host = max_per_host
        self._max_hosts = max_hosts
        self._idle: Dict[Tuple[str, str, int], List[http.client.HTTPConnection]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(scheme: str, host: str, port: int) -> Tuple[str, str, int]:
        return (scheme, host, port)

    def _new_conn(self, scheme: str, host: str, port: int,
                  timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _checkout(self, scheme: str, host: str, port: int,
                  timeout: float) -> http.client.HTTPConnection:
        key = self._key(scheme, host, port)
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                conn = bucket.pop()
                conn.timeout = timeout
                # http.client applies HTTPConnection.timeout when the socket is
                # created. A kept-alive socket keeps its previous timeout unless
                # it is updated here. Connect and later reads share this one
                # socket timeout; it is not a separate overall deadline.
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    try:
                        sock.settimeout(timeout)
                    except OSError:
                        pass
                return conn
        return self._new_conn(scheme, host, port, timeout)

    def _release(self, scheme: str, host: str, port: int,
                 conn: http.client.HTTPConnection) -> None:
        key = self._key(scheme, host, port)
        with self._lock:
            if key not in self._idle and len(self._idle) >= self._max_hosts:
                conn.close()
                return
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_per_host:
                conn.close()
                return
            bucket.append(conn)

    def request_json(self, url: str, data: bytes, headers: Dict[str, str],
                     timeout: float) -> Dict[str, Any]:
        """POST `data` to `url` and return the parsed JSON body, reusing a pooled
        keep-alive connection when one is available.

        Raises urllib.error.HTTPError on a non-2xx status so the existing
        failover/honesty handling in chat()/embed() is unchanged.

        `timeout` is the socket timeout for both the connection attempt and
        later blocking reads. http.client does not take separate connect and
        read deadlines. It is not an overall request deadline. A timeout does
        not prove the peer cancelled work that may already have been sent.
        When a RequestBudget is active, a failed first send is not repeated
        here; the budget has to reserve any later dispatch."""
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        conn = self._checkout(scheme, host, port, timeout)
        try:
            try:
                conn.request("POST", path, body=data, headers=headers)
                resp = conn.getresponse()
            except (http.client.HTTPException, OSError):
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                if _REQUEST_BUDGET.get() is not None:
                    # The failed send may have left the machine. Do not hide a
                    # second dispatch inside the pool. The request budget records
                    # the outcome as unknown and may reserve another attempt.
                    raise
                # Unbudgeted callers keep the previous behavior: a stale pooled
                # connection can fail at send/recv and is retried once on a fresh
                # connection. That resend is not a separate attempt counter.
                conn = self._new_conn(scheme, host, port, timeout)
                conn.request("POST", path, body=data, headers=headers)
                resp = conn.getresponse()

            status = resp.status
            body = resp.read()
            keep_alive = self._can_keep_alive(resp)
            if status >= 400:
                conn.close()
                raise urllib.error.HTTPError(
                    url, status, resp.reason,
                    resp.headers,  # HTTPMessage preserves repeated header fields
                    io.BytesIO(body),
                )
            if keep_alive:
                self._release(scheme, host, port, conn)
            else:
                conn.close()
            return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except Exception:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise

    @staticmethod
    def _can_keep_alive(resp: http.client.HTTPResponse) -> bool:
        conn_hdr = (resp.getheader("Connection") or "").lower()
        if "close" in conn_hdr:
            return False
        if resp.version == 10 and "keep-alive" not in conn_hdr:
            return False  # HTTP/1.0 defaults to close unless it opts in
        return True


_UPSTREAM_POOL = _ConnectionPool()


# ---------------------------------------------------------------------------
# Transient-error retry with exponential backoff + full jitter.
#
# Distinct from the route-level failover below: the route loop walks DIFFERENT
# providers (sovereign -> free -> paid) and needs no backoff. But a SINGLE
# provider can blip transiently — a rate-limit (429) or an overloaded upstream
# (500/502/503/504), or a dropped connection — where an immediate same-provider
# retry would just hammer it. So before falling through to the next route we
# retry the SAME provider a bounded number of times with exponential backoff and
# FULL jitter (sleep = random(0, base * 2**attempt), capped). Full jitter is the
# AWS-recommended shape: it spreads concurrent clients so they don't retry in
# lockstep and stampede a recovering upstream.
#
# That per-provider cap remains the default. A caller that passes a
# RequestBudget uses one shared attempt ceiling and one absolute monotonic
# deadline for the initial send, every retry, and every fallback. The budget
# does not reserve USD and does not qualify a paid or unqualified route.
#
# Only transient statuses are retried. A 4xx that is NOT 429 (e.g. 400 bad
# request, 401 bad key, 404 model not found) is a permanent error for this
# provider — retrying can't help, so we fail through to the next route at once.
# Honesty is unchanged: every try (including retried ones) is still ultimately
# surfaced through the same attempt trail; we never fabricate a success.
# ---------------------------------------------------------------------------
_RETRY_MAX_ATTEMPTS = int(os.environ.get("SZL_RETRY_MAX_ATTEMPTS", "3") or 3)  # total tries per provider
_RETRY_BASE_DELAY = float(os.environ.get("SZL_RETRY_BASE_DELAY", "0.25") or 0.25)  # seconds
_RETRY_MAX_DELAY = float(os.environ.get("SZL_RETRY_MAX_DELAY", "4.0") or 4.0)  # seconds cap
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_SERVER_RETRY_DELAY = 60.0
_WEEKDAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_HMS = r"[0-9]{2}:[0-9]{2}:[0-9]{2}"
_HTTP_DATE = re.compile(
    rf"{_WEEKDAY}, [0-9]{{2}} {_MONTH} [0-9]{{4}} {_HMS} GMT"
    rf"|(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    rf"[0-9]{{2}}-{_MONTH}-[0-9]{{2}} {_HMS} GMT"
    rf"|{_WEEKDAY} {_MONTH} (?: [0-9]|[0-9]{{2}}) {_HMS} [0-9]{{4}}"
)


def _is_retryable_http(status: Optional[int]) -> bool:
    return status is not None and status in _RETRYABLE_STATUS


def _backoff_sleep_seconds(attempt: int) -> float:
    """Full-jitter exponential backoff for retry number `attempt` (0-based):
    uniform(0, min(cap, base * 2**attempt)). Pure except for the RNG so the
    schedule is easy to reason about and override via env."""
    ceiling = min(_RETRY_MAX_DELAY, _RETRY_BASE_DELAY * (2 ** attempt))
    return random.uniform(0, ceiling) if ceiling > 0 else 0.0


def _retry_after_seconds(exc: Optional[Exception]) -> Optional[float]:
    """Read a 429/503 hint without consuming the response body or saving headers."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code not in (429, 503):
        return None
    # HTTPMessage can contain duplicates. Custom callers can supply plain dicts.
    values = [v for k, v in (exc.headers or {}).items() if k.lower() == "retry-after"]
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    value = values[0].strip()
    if value.isascii() and value.isdigit():
        # float (unlike int) accepts very long digit strings; positive overflow
        # is an excessive server minimum, not permission to retry immediately.
        return float(value)
    # The email date parser also accepts offsets, extra text, and missing
    # zones. Only HTTP-date (including its two obsolete forms) is a hint.
    if not _HTTP_DATE.fullmatch(value):
        return None
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:  # obsolete HTTP asctime format is also UTC
            date = date.replace(tzinfo=timezone.utc)
        now = time.time()
        if "-" in value:
            # RFC 9110 uses a rolling 50-year future limit for rfc850-date,
            # not the email parser's fixed 1969/2068 century boundary.
            utc = datetime.fromtimestamp(now, timezone.utc)
            yy = date.year % 100
            year = (utc.year + 50 - yy) // 100 * 100 + yy
            if year == utc.year + 50 and date.timetuple()[1:6] > utc.timetuple()[1:6]:
                year -= 100
            date = date.replace(year=year)
        return max(0.0, date.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _retry_delay(attempt: int, exc: Optional[Exception], *,
                 budget: Optional[RequestBudget] = None) -> Optional[float]:
    """None means leave this provider, never truncate its requested minimum."""
    minimum = _retry_after_seconds(exc)
    if minimum is None:
        return _backoff_sleep_seconds(attempt)
    if minimum > min(_MAX_SERVER_RETRY_DELAY, _RETRY_MAX_DELAY):
        return None
    jitter = _backoff_sleep_seconds(attempt)
    # A provider can defer another call to itself, not consume the time left
    # for an eligible fallback. When local jitter determines the wait instead,
    # retain the existing request-wide deadline semantics for ordinary backoff.
    if budget is not None and minimum > jitter and minimum >= budget.deadline - budget.clock():
        return None
    return max(minimum, jitter)


def _latency_ms(now: float, started: float) -> int:
    try:
        return max(0, int((now - started) * 1000))
    except (TypeError, ValueError, OverflowError):
        return 0


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8")[:200]
    except Exception:  # noqa: BLE001
        return str(exc)[:200]


def _transport_attempt(provider: Provider, payload: Dict[str, Any], *,
                       ok: bool, status: Optional[int], error: Optional[str],
                       latency_ms: int) -> Attempt:
    name = getattr(provider, "name", "") or ""
    model = ""
    if isinstance(payload, dict) and isinstance(payload.get("model"), str):
        model = payload["model"]
    return Attempt(name, model, ok, status=status, error=error, latency_ms=latency_ms)


def _post_with_retry(poster, provider: Provider, payload: Dict[str, Any],
                     timeout: float, budget: Optional[RequestBudget] = None,
                     on_attempt: Optional[Callable[[Attempt], None]] = None):
    """Call `poster(provider, payload, timeout)` with same-provider transient
    retry (exponential backoff + full jitter).

    Without `budget`, each call has its own cap of `_RETRY_MAX_ATTEMPTS`.
    The caller's existing per-route handling records one attempt row for the
    whole sequence, as before.

    With `budget`, every initiated dispatch reserves one attempt on that
    shared counter, including later providers and retries. `on_attempt` is
    called once per initiated dispatch. The pool's hidden stale-connection
    resend is disabled for the duration of the poster call.
    """
    if budget is None:
        if on_attempt is not None:
            raise ValueError("on_attempt requires a request budget")
        # Salad serving is config-selected with a single transport attempt:
        # a call-time failure falls back to the laptop immediately; the
        # Salad route never gets same-provider retries.
        max_attempts = (1 if provider is not None and provider.name == SALAD_PROVIDER
                        else _RETRY_MAX_ATTEMPTS)
        last_exc: Exception
        for attempt in range(max_attempts):
            try:
                return poster(provider, payload, timeout)
            except urllib.error.HTTPError as e:
                last_exc = e
                if not _is_retryable_http(getattr(e, "code", None)):
                    raise  # permanent (e.g. 400/401/404) — fail through now
            except (http.client.HTTPException, OSError) as e:
                last_exc = e  # connection-level blip — retryable
            if attempt + 1 >= max_attempts:
                break
            delay = _retry_delay(attempt, last_exc)
            if delay is None:
                break
            time.sleep(delay)
        raise last_exc

    last_budget_exc: Optional[Exception] = None
    while True:
        try:
            attempt_no, send_timeout = budget.reserve(timeout)
        except BudgetStop:
            if last_budget_exc is not None:
                raise last_budget_exc
            raise
        started = budget.clock()
        token = _REQUEST_BUDGET.set(budget)
        try:
            try:
                result = poster(provider, payload, send_timeout)
            except urllib.error.HTTPError as e:
                last_budget_exc = e
                budget.note_outcome(attempt_no, "known")
                if on_attempt is not None:
                    on_attempt(_transport_attempt(
                        provider, payload, ok=False, status=getattr(e, "code", None),
                        error=_http_error_text(e),
                        latency_ms=_latency_ms(budget.clock(), started),
                    ))
                if not _is_retryable_http(getattr(e, "code", None)):
                    raise
            except (http.client.HTTPException, OSError) as e:
                last_budget_exc = e
                # The peer may have received the request. Do not call this known.
                budget.note_outcome(attempt_no, "unknown")
                if on_attempt is not None:
                    on_attempt(_transport_attempt(
                        provider, payload, ok=False, status=None,
                        error=f"{type(e).__name__}: {e}"[:200],
                        latency_ms=_latency_ms(budget.clock(), started),
                    ))
            except Exception as e:
                last_budget_exc = e
                budget.note_outcome(attempt_no, "unknown")
                if on_attempt is not None:
                    on_attempt(_transport_attempt(
                        provider, payload, ok=False, status=None,
                        error=f"{type(e).__name__}: {e}"[:200],
                        latency_ms=_latency_ms(budget.clock(), started),
                    ))
                raise
            else:
                budget.note_outcome(attempt_no, "known")
                if on_attempt is not None:
                    on_attempt(_transport_attempt(
                        provider, payload, ok=True, status=200, error=None,
                        latency_ms=_latency_ms(budget.clock(), started),
                    ))
                return result
        finally:
            _REQUEST_BUDGET.reset(token)
        assert last_budget_exc is not None  # successful dispatches returned above
        delay = _retry_delay(attempt_no - 1, last_budget_exc, budget=budget)
        # Even on immediate failover, let the shared budget record exhaustion
        # or cancellation before the outer loop considers another provider.
        if not budget.allow_backoff(0.0 if delay is None else delay) or delay is None:
            raise last_budget_exc
        budget.sleep(delay)


# ---------------------------------------------------------------------------
# Per-upstream failure cooldown (LiteLLM-inspired, made honesty-first).
#
# After a provider fails a route (retry budget spent or permanent error) we put
# it on a SHORT cooldown so the next requests don't pay the same failure
# latency again. Honesty rules:
#   * a cooled provider is only SKIPPED while a WARM candidate (available and
#     not cooling) remains later in the chain — if it is the last real option
#     we still try it, because trying loudly beats refusing silently;
#   * every skip is recorded in the attempt trail ("cooldown-skip ...") so the
#     signed receipt shows exactly why a provider was not consulted;
#   * a successful call clears that provider's cooldown immediately.
# SZL_COOLDOWN_SECONDS=0 disables the mechanism (default 30s).
# ---------------------------------------------------------------------------
_COOLDOWN_LOCK = threading.Lock()
_COOLDOWN_UNTIL: Dict[str, float] = {}


def _cooldown_seconds() -> float:
    try:
        v = os.environ.get("SZL_COOLDOWN_SECONDS", "").strip()
        return float(v) if v else 30.0
    except Exception:
        return 30.0


def _cooldown_remaining(provider_name: str) -> float:
    with _COOLDOWN_LOCK:
        until = _COOLDOWN_UNTIL.get(provider_name, 0.0)
    return max(0.0, until - time.time())


def _set_cooldown(provider_name: str) -> None:
    secs = _cooldown_seconds()
    if secs <= 0:
        return
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL[provider_name] = time.time() + secs


def _clear_cooldown(provider_name: str) -> None:
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL.pop(provider_name, None)


def _warm_candidate_later(routes: List[Route], next_index: int) -> bool:
    """True if any route at/after next_index is available and NOT cooling —
    i.e. skipping the current cooled provider still leaves a real candidate."""
    for provider_name, _up in routes[next_index:]:
        p = PROVIDERS.get(provider_name)
        if (p is not None and p.available()
                and _tier_of(p, _up) not in ("unqualified-grid", "paid-grid")
                and _cooldown_remaining(provider_name) <= 0):
            return True
    return False


def _cost_detail(provider: Provider, result: Dict[str, Any], upstream_model: str) -> Dict[str, Any]:
    """Honest per-call USD cost block for the served route, signed into the receipt.

    * paid-grid  -> offline historical ESTIMATE only; paid routing is blocked
                    until exact pricing and strict pre-call reservation qualify it;
    * qualified-paid -> table-priced ESTIMATE of the ACTUAL served usage; the
                    call was admitted only after a strict pre-call reservation;
    * sovereign  -> $0.00 vendor charge on our own metal (electricity is NOT
                    metered here - we say so instead of inventing a number).
    * unqualified-grid -> unknown vendor charge; never represented as free.
    """
    tier = _tier_of(provider, upstream_model)
    if tier in ("paid-grid", "qualified-paid"):
        detail = spend_guard.estimate_detail(result, upstream_model)
        detail["tier"] = tier
        return detail
    if tier == "sovereign":
        return {"amount_usd": 0.0, "estimated": False,
                "basis": "sovereign-owned-metal; no vendor charge; electricity not metered here",
                "model": upstream_model, "tier": tier}
    return {"amount_usd": None, "estimated": False,
            "basis": "model pricing and quota unverified; vendor charge unknown",
            "model": upstream_model, "tier": tier}


# ---------------------------------------------------------------------------
# Core call
# ---------------------------------------------------------------------------

def _salad_auth_header_name() -> str:
    try:
        scheme = salad_auth_scheme()
    except BackendConfigError:
        return "invalid"
    if scheme == SALAD_AUTH_BEARER:
        return "Authorization"
    return "Salad-Api-Key"



def salad_auth_scheme() -> str:
    """Header scheme for the Salad serving key. Unset or blank keeps today's
    Salad-Api-Key. "bearer" sends Authorization: Bearer. Anything else fails
    closed. The value is a scheme name, never the key."""
    raw = os.environ.get(SALAD_AUTH_SCHEME_ENV, "").strip().lower()
    if raw in ("", SALAD_AUTH_SALAD_API_KEY):
        return SALAD_AUTH_SALAD_API_KEY
    if raw == SALAD_AUTH_BEARER:
        return SALAD_AUTH_BEARER
    raise BackendConfigError(
        f"{SALAD_AUTH_SCHEME_ENV} has an unknown value; allowed: unset, "
        f"{SALAD_AUTH_SALAD_API_KEY}, {SALAD_AUTH_BEARER}",
        [Attempt(SALAD_PROVIDER, "", ok=False, error="salad auth scheme invalid")],
        terminal_reason="backend_config_invalid")


def _upstream_headers(provider: Provider) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        # Some upstreams (e.g. Groq behind Cloudflare) reject the default urllib
        # User-Agent with HTTP 1010. Identify ourselves like a normal client.
        "User-Agent": "szl-router/1.0",
        "Accept": "application/json",
    }
    key = provider.api_key()
    if key:
        if provider.name == SALAD_PROVIDER:
            # Default: SaladCloud Container Gateway (auth enabled) reads the
            # key from the Salad-Api-Key header, not Authorization: Bearer.
            # Opt-in "bearer": a llama.cpp server behind a gateway whose auth
            # is off checks LLAMA_API_KEY as Authorization: Bearer and ignores
            # Salad-Api-Key.
            if salad_auth_scheme() == SALAD_AUTH_BEARER:
                headers["Authorization"] = "Bearer " + key
            else:
                headers["Salad-Api-Key"] = key
        else:
            headers["Authorization"] = "Bearer " + key
    return headers


def _post_chat(provider: Provider, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    url = provider.base_url() + "/chat/completions"
    data = json.dumps(payload).encode("utf-8")
    return _UPSTREAM_POOL.request_json(url, data, _upstream_headers(provider), timeout)


def _chat_response_error(result: Any) -> Optional[str]:
    """Check the answer shape before declaring a route served.

    Empty text, filtered replies and tool-only replies are valid completions.
    Error bodies and malformed choices are failures even when HTTP was 200.
    Diagnostics describe the schema only; upstream content is never echoed.
    """
    if not isinstance(result, dict):
        return "invalid chat response: expected an object"
    if result.get("error") is not None:
        return "invalid chat response: upstream returned an error"
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices:
        return "invalid chat response: choices must be a non-empty array"
    for choice in choices:
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return "invalid chat response: every choice must contain an assistant message"
        if message.get("content") is not None and not isinstance(message["content"], str):
            return "invalid chat response: message content must be a string or null"
        if not any(key in message for key in
                   ("content", "tool_calls", "function_call", "refusal", "audio")):
            return "invalid chat response: assistant message has no output field"
        tool_calls = message.get("tool_calls")
        if tool_calls is not None and (
            not isinstance(tool_calls, list)
            or any(not isinstance(call, dict) or not call for call in tool_calls)
        ):
            return "invalid chat response: tool_calls must contain call objects"
        if message.get("refusal") is not None and not isinstance(message["refusal"], str):
            return "invalid chat response: refusal must be a string or null"
        for key in ("function_call", "audio"):
            if message.get(key) is not None and not isinstance(message[key], dict):
                return "invalid chat response: function_call and audio must be objects"
    return None


def _embedding_response_error(result: Any, payload: Dict[str, Any]) -> Optional[str]:
    """Reject unusable or incomplete vectors before they enter the cache.

    A token array is one input; text arrays and arrays of token arrays are
    batches. Batch order may vary, but every input needs exactly one index.
    Both float vectors and the requested base64 float32 encoding are supported.
    """
    if not isinstance(result, dict):
        return "invalid embeddings response: expected an object"
    if result.get("error") is not None:
        return "invalid embeddings response: upstream returned an error"
    data = result.get("data")
    if not isinstance(data, list) or not data:
        return "invalid embeddings response: data must be a non-empty array"
    input_ = payload.get("input")
    expected_count = (len(input_) if isinstance(input_, list) and input_
                      and isinstance(input_[0], (str, list)) else 1)
    if len(data) != expected_count:
        return "invalid embeddings response: vector count does not match input count"
    indices = set()
    vector_size = None
    for row in data:
        if not isinstance(row, dict):
            return "invalid embeddings response: every vector must be an object"
        index = row.get("index")
        if type(index) is not int or index < 0 or index >= expected_count or index in indices:
            return "invalid embeddings response: indices must cover each input exactly once"
        indices.add(index)
        vector = row.get("embedding")
        if payload.get("encoding_format") == "base64":
            if not isinstance(vector, str) or not vector:
                return "invalid embeddings response: expected a base64 vector"
            try:
                raw = base64.b64decode(vector, validate=True)
            except (ValueError, binascii.Error):
                return "invalid embeddings response: invalid base64 vector"
            if not raw or len(raw) % 4:
                return "invalid embeddings response: invalid float32 vector length"
            size = len(raw) // 4
            finite = all(math.isfinite(value[0]) for value in struct.iter_unpack("<f", raw))
        else:
            if not isinstance(vector, list) or not vector:
                return "invalid embeddings response: expected a non-empty numeric vector"
            size = len(vector)
            try:
                finite = all(type(value) in (int, float) and math.isfinite(value) for value in vector)
            except OverflowError:
                finite = False
        if not finite:
            return "invalid embeddings response: vector values must be finite numbers"
        if vector_size is not None and size != vector_size:
            return "invalid embeddings response: vector dimensions differ within the batch"
        dimensions = payload.get("dimensions")
        if type(dimensions) is int and dimensions > 0 and size != dimensions:
            return "invalid embeddings response: vector dimensions do not match the request"
        vector_size = size
    return None


def resolve_routes(model: str) -> List[Route]:
    """Map a requested model to its ordered fallback routes.

    Accepts our logical names (szl-large/...) OR a raw 'provider:model' override
    OR a bare upstream model (sent to every provider that lists it implicitly is
    NOT done — we require provider:model for raw to stay honest)."""
    if model in MODEL_ROUTES:
        return MODEL_ROUTES[model]
    if ":" in model:
        prov, _, up = model.partition(":")
        if prov in PROVIDERS:
            return [(prov, up)]
    # unknown logical model -> default brain
    return MODEL_ROUTES[DEFAULT_MODEL]


# Documented fallback only — real deployments set SZL_RECEIPT_SINK.
_RECEIPT_SINK_FALLBACK = "https://szlholdings-a11oy.hf.space/api/lake/v1"

# Visibility for the unset-sink skip (ADR-0020): counted on every skip, logged
# once per process. The skip itself is unchanged: still a no-op, still never
# contacts _RECEIPT_SINK_FALLBACK.
_RECEIPT_SINK_UNSET_LOCK = threading.Lock()
_RECEIPT_SINK_UNSET_COUNT = 0
_RECEIPT_SINK_UNSET_LOGGED = False


def receipt_sink_unset_count() -> int:
    """Number of route-receipt emits skipped because SZL_RECEIPT_SINK was unset."""
    with _RECEIPT_SINK_UNSET_LOCK:
        return _RECEIPT_SINK_UNSET_COUNT


def _note_receipt_sink_unset() -> None:
    global _RECEIPT_SINK_UNSET_COUNT, _RECEIPT_SINK_UNSET_LOGGED
    with _RECEIPT_SINK_UNSET_LOCK:
        _RECEIPT_SINK_UNSET_COUNT += 1
        if _RECEIPT_SINK_UNSET_LOGGED:
            return
        _RECEIPT_SINK_UNSET_LOGGED = True
    print(
        "[szl-router] receipt emit skipped: SZL_RECEIPT_SINK unset "
        "(delivery_state=NOT_CONFIGURED; documented fallback is not auto-contacted)",
        file=sys.stderr,
    )


def _emit_route_receipt(
    *,
    model: str,
    decision: str,
    provenance: Optional["Provenance"],
    attempts: List["Attempt"],
) -> None:
    """Fire-and-forget governance receipt for one routing decision.

    POSTs to <SZL_RECEIPT_SINK>/receipts on a daemon thread with a short
    timeout; every error is swallowed. A sink hiccup never blocks or breaks
    routing. No-op when SZL_RECEIPT_SINK is unset — the fallback URL is only a
    documented default and is never contacted unless the env var is set.
    The skip is counted (receipt_sink_unset_count()) and logged once on stderr.
    """
    sink = os.environ.get("SZL_RECEIPT_SINK")
    if not sink:
        _note_receipt_sink_unset()
        return
    prov_dict = provenance.to_dict() if provenance is not None else {}
    served_by = prov_dict.get("served_by")
    canonical = json.dumps(
        {"model": model, "decision": decision, "served_by": served_by},
        sort_keys=True, separators=(",", ":"),
    ).encode()
    rid = hashlib.sha256(canonical + str(time.time_ns()).encode()).hexdigest()
    payload = {
        "id": rid,
        "ts": time.time(),
        "organ": "szl-router",
        "decision": decision,  # served | all-routes-failed
        "governance": {
            # The router computes no Λ score — honest null, never fabricated.
            "lambda": None,
            "gates": {
                "model": model,
                "served_by": served_by,
                "tier": prov_dict.get("tier"),
                "sovereign": prov_dict.get("sovereign"),
                "energy_source": prov_dict.get("energy_source"),
                "attempts": len(attempts),
            },
        },
        # No joules meter in the router — honest UNAVAILABLE, never fabricated.
        "energy": {"label": "UNAVAILABLE", "joules": None},
    }

    def _send() -> None:
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                sink.rstrip("/") + "/receipts",
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=2.0).close()
        except Exception:
            pass  # fire-and-forget: never raise, never block routing

    try:
        threading.Thread(target=_send, daemon=True).start()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# szl-auto: opt-in complexity-aware, sovereign-first smart routing.
#
# "szl-auto" is NOT a route of its own — chat() intercepts it, scores the prompt
# with a deterministic, no-LLM heuristic, and dispatches to the cheapest CAPABLE
# real logical model SOVEREIGN-FIRST: simple -> szl-fast, complex -> szl-large,
# code -> szl-coder. The decision (score, signals, chosen model) is recorded
# HONESTLY in x_szl_provenance.routing and inside the signed receipt. It is a
# routing ESTIMATE, never a quality guarantee, and it costs no upstream call.
# ---------------------------------------------------------------------------
AUTO_MODEL = "szl-auto"
AUTO_SCORER_VERSION = "heuristic-v1"

_CODE_MARKERS = (
    "```", "def ", "return ", "import ", "function", "class ", "();", "});",
    "const ", "let ", " var ", "select ", "#include", "public static",
    "console.log", "print(", "</", "/>", "traceback", "stack trace",
    "npm ", "pip install", "regex",
)
_REASONING_MARKERS = (
    "why", "explain", "compare", "analyze", "analyse", "step by step",
    "prove", "derive", "trade-off", "tradeoff", "design", "architect",
    "evaluate", "reason", "implications", "pros and cons", "in detail",
    "comprehensive", "strategy", "optimize", "refactor", "debug",
)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _coerce_text(content: Any) -> str:
    """Flatten an OpenAI message 'content' (str, list-of-parts, or other) to
    plain text for lexical scoring. Never raises; unknown shapes -> str()."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("text") or ""))
            else:
                parts.append(str(p))
        return " ".join(parts)
    return str(content)


def score_complexity(messages: List[Dict[str, Any]]) -> Tuple[float, List[str], str]:
    """Deterministic, no-LLM heuristic ESTIMATE of prompt complexity.

    Returns (score in [0,1], human-readable signals, chosen logical model). Pure
    and side-effect free, so the same prompt always routes the same way and a
    receipt can be reproduced. This is a routing choice, never a quality claim,
    and makes NO upstream call.
    """
    signals: List[str] = []
    # Fail-safe: an "szl-auto" request whose `messages` is malformed (a JSON
    # object instead of an array, a bare string, null, or any other non-list
    # shape) must still resolve to a route — never crash the smart-router. A
    # non-list `messages` previously reached `msgs[-1]` and raised (e.g. a dict
    # payload -> KeyError), turning a bad request into an unhandled 500. Normalize
    # any non-list to an empty list so the scorer is TOTAL: a malformed payload
    # degrades to the cheap sovereign-first default (szl-fast) and the real
    # upstream call still surfaces the bad body honestly in the attempt trail.
    msgs = messages if isinstance(messages, list) else []
    user_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
    last = user_msgs[-1] if user_msgs else (msgs[-1] if msgs else {})
    text = _coerce_text(last.get("content") if isinstance(last, dict) else last)
    all_text = " ".join(_coerce_text(m.get("content")) for m in msgs
                        if isinstance(m, dict))
    lower = text.lower()
    all_lower = all_text.lower()
    n_chars = len(text)
    n_msgs = len(msgs)

    # Code detection (routes to szl-coder regardless of length).
    code_hits = [mk for mk in _CODE_MARKERS if mk in all_lower]
    is_code = ("```" in all_text) or (len(code_hits) >= 2)

    # Complexity score, baseline 0.30.
    score = 0.30
    if n_chars > 1200:
        score += 0.35
        signals.append("very-long-prompt")
    elif n_chars > 400:
        score += 0.20
        signals.append("long-prompt")
    elif n_chars < 120:
        score -= 0.12
        signals.append("short-prompt")
    if n_msgs >= 6:
        score += 0.15
        signals.append("deep-conversation")
    reasoning = [w for w in _REASONING_MARKERS if w in lower]
    if reasoning:
        score += min(0.30, 0.10 * len(reasoning))
        signals.append("reasoning:" + ",".join(reasoning[:3]))
    if text.count("?") >= 3:
        score += 0.10
        signals.append("multi-question")
    score = max(0.0, min(1.0, round(score, 3)))

    large_threshold = _env_float("SZL_AUTO_LARGE_THRESHOLD", 0.50)
    if is_code:
        chosen = "szl-coder"
        signals.insert(0, "code:" + ",".join(code_hits[:3]) if code_hits else "code-fence")
    elif score >= large_threshold:
        chosen = "szl-large"
    else:
        chosen = "szl-fast"
    return score, signals, chosen


def _auto_routing_block(score: float, signals: List[str], chosen: str) -> Dict[str, Any]:
    return {
        "router": AUTO_MODEL,
        "method": f"{AUTO_SCORER_VERSION}: deterministic lexical scorer, no LLM call",
        "complexity_score": score,
        "signals": signals,
        "chosen_logical": chosen,
        "note": ("heuristic ESTIMATE of prompt complexity to pick a "
                 "sovereign-first route — a routing choice, not a quality "
                 "guarantee"),
    }


def _budget_fields(prov: Provenance, budget: RequestBudget) -> None:
    prov.request_id = budget.request_id
    prov.policy_revision = budget.policy_revision
    prov.terminal_reason = budget.terminal
    prov.attempt_ceiling = budget.max_attempts
    prov.attempts_reserved = budget.reserved


def _closed_reason(attempts: List[Attempt], dispatched: int) -> str:
    """Terminal reason after the route loop ends without a served response.

    A dispatch that already failed is provider_unavailable. No dispatch, and
    every recorded row is a pricing/qualification skip, is policy_blocked.
    """
    if dispatched:
        return "provider_unavailable"
    errors = [(attempt.error or "") for attempt in attempts]
    if errors and all(error.startswith("pricing/") for error in errors):
        return "policy_blocked"
    return "provider_unavailable"


def chat(
    model: str,
    messages: List[Dict[str, Any]],
    *,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    timeout: float = 60.0,
    extra: Optional[Dict[str, Any]] = None,
    request_budget: Optional[RequestBudget] = None,
) -> Dict[str, Any]:
    """Run a chat completion through the sovereign-first fallback chain.

    Returns the upstream OpenAI-shaped response with an added
    `x_szl_provenance` block. Raises RouterError if every route fails.

    `request_budget`, when supplied, is the one attempt counter and absolute
    deadline for every retry and fallback in this call. Omitting it keeps the
    historical per-provider retry cap. The budget does not reserve USD and
    does not qualify a paid or unqualified-grid route.

    The opt-in "szl-auto" model is intercepted here: its prompt is scored by a
    deterministic no-LLM heuristic and dispatched to the cheapest capable real
    logical model (sovereign-first). `model` stays "szl-auto" on the receipt so
    the caller sees WHAT they asked for; the chosen real model and served
    provider are recorded honestly in provenance.routing + served_by."""
    if extra is not None and type(extra) is not dict:
        raise ValueError("chat extra must be an object")
    if extra and {"model", "messages"}.intersection(extra):
        raise ValueError("chat extra cannot override model or messages")
    if request_budget is not None and not isinstance(request_budget, RequestBudget):
        raise TypeError("request_budget must be a RequestBudget")
    if request_budget is not None:
        request_budget.validate_caller_timeout(timeout)
    routing_block: Optional[Dict[str, Any]] = None
    route_model = model
    if model == AUTO_MODEL:
        _score, _signals, _chosen = score_complexity(messages)
        routing_block = _auto_routing_block(_score, _signals, _chosen)
        route_model = _chosen
    routes = resolve_routes(route_model)
    routes = apply_backend_selection(model, routes)
    prov = Provenance(routing=routing_block)
    attempts: List[Attempt] = []

    for _route_i, (provider_name, upstream_model) in enumerate(routes):
        if request_budget is not None and request_budget.terminal is not None:
            break
        provider = PROVIDERS.get(provider_name)
        if provider is None or not provider.available():
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="provider unavailable (no key/url)"))
            continue

        tier = _tier_of(provider, upstream_model)
        if tier == "unqualified-grid":
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="pricing/quota unqualified; grid route disabled"))
            continue

        if tier == "paid-grid":
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="pricing/reservation unqualified; paid route disabled"))
            continue

        if tier == "qualified-paid":
            # STRICT PRE-CALL USD RESERVATION (owner-qualified 2026-11-16).
            # Fails closed: an engaged kill switch, a missing max_tokens
            # ceiling (unbounded paid call), or a reservation that would
            # breach the spend cap refuses the call BEFORE any transport.
            _prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
            _ok, _why, _est_usd = spend_guard.reserve_call(
                upstream_model, prompt_chars=_prompt_chars, max_tokens=max_tokens)
            if not _ok:
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        error="pricing/reservation refused; " + _why))
                continue

        # FAILURE COOLDOWN: skip a recently-failed upstream ONLY while a warm
        # candidate (available, not cooling) remains later in the chain. The
        # skip lands in the attempt trail so the receipt shows why this
        # provider was not consulted. Last-resort routes are always tried.
        _cd_left = _cooldown_remaining(provider_name)
        if _cd_left > 0 and _warm_candidate_later(routes, _route_i + 1):
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="cooldown-skip (%.0fs left after recent "
                                          "failure; warm fallback available)" % _cd_left))
            continue

        payload: Dict[str, Any] = {"model": upstream_model, "messages": messages}
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if extra:
            payload.update(extra)

        t0 = time.time()
        try:
            result = _post_with_retry(
                _post_chat, provider, payload, timeout,
                budget=request_budget,
                on_attempt=attempts.append if request_budget is not None else None,
            )
        except BudgetStop:
            break
        except urllib.error.HTTPError as e:
            dt = int((time.time() - t0) * 1000)
            if request_budget is None:
                try:
                    err_body = e.read().decode("utf-8")[:200]
                except Exception:
                    err_body = str(e)
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        status=e.code, error=err_body, latency_ms=dt))
            _set_cooldown(provider_name)
            if request_budget is not None and request_budget.terminal is not None:
                break
            continue
        except Exception as e:  # noqa: BLE001 - honest catch-all, recorded
            dt = int((time.time() - t0) * 1000)
            if request_budget is None:
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        error=f"{type(e).__name__}: {e}"[:200], latency_ms=dt))
            _set_cooldown(provider_name)
            if request_budget is not None and request_budget.terminal is not None:
                break
            continue

        dt = int((time.time() - t0) * 1000)
        detail = _chat_response_error(result)
        if detail is not None:
            if request_budget is None:
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        status=200, error=detail, latency_ms=dt))
            else:
                failed = attempts[-1]
                failed.ok = False
                failed.status = 200
                failed.error = detail
                failed.latency_ms = dt
            _set_cooldown(provider_name)
            continue
        if request_budget is None:
            attempts.append(Attempt(provider_name, upstream_model, ok=True,
                                    status=200, latency_ms=dt))
        else:
            attempts[-1].latency_ms = dt
            request_budget.mark_success()
            _budget_fields(prov, request_budget)
        _clear_cooldown(provider_name)
        prov.served_by = f"{provider_name}:{upstream_model}"
        prov.provider = provider_name
        prov.upstream_model = upstream_model
        prov.base_url = provider.base_url()
        prov.sovereign = provider.sovereign
        prov.energy_source = provider.energy_source
        prov.tier = tier
        prov.attempts = attempts
        # Honest cost block for the served sovereign route.
        # Signed into the receipt via app.py. This is not a pre-call USD reservation.
        prov.cost = _cost_detail(provider, result, upstream_model)
        if tier == "qualified-paid":
            # Ledger the served call's honest estimate after the fact. A
            # ledger append failure must never break an already-served answer.
            try:
                spend_guard.record(prov.cost.get("amount_usd") or 0.0,
                                   source="qualified-paid:" + provider_name,
                                   meta={"model": upstream_model,
                                         "served_by": prov.served_by})
            except Exception:  # noqa: BLE001 - accounting must not break serving
                pass
        result["x_szl_provenance"] = prov.to_dict()
        _emit_route_receipt(model=model, decision="served",
                            provenance=prov, attempts=attempts)
        return result

    reason = None
    if request_budget is not None:
        if request_budget.terminal is None:
            request_budget.close(_closed_reason(attempts, request_budget.reserved))
        reason = request_budget.terminal
    _emit_route_receipt(model=model, decision="all-routes-failed",
                        provenance=None, attempts=attempts)
    raise RouterError(f"all routes failed for model '{model}'", attempts, reason)


def _post_embeddings(provider: Provider, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    url = provider.base_url() + "/embeddings"
    data = json.dumps(payload).encode("utf-8")
    return _UPSTREAM_POOL.request_json(url, data, _upstream_headers(provider), timeout)


def resolve_embed_routes(model: str) -> List[Route]:
    """Map a requested embeddings model to its ordered routes (HOME-node first).

    Accepts our logical embed name (bge-large) OR a raw 'provider:model'. Unknown
    logical names fall back to the bge-large route so callers stay honest."""
    if model in EMBED_ROUTES:
        return EMBED_ROUTES[model]
    if ":" in model:
        prov, _, up = model.partition(":")
        if prov in PROVIDERS:
            return [(prov, up)]
    return EMBED_ROUTES["bge-large"]


# ---------------------------------------------------------------------------
# Exact-hash embeddings cache.
#
# Cache reuse is scoped to the resolved route and request, not just the logical
# model alias. A hit replays a previously observed vector; it does not prove
# that an upstream's weights have stayed unchanged behind a mutable model name.
# Operators can rotate SZL_EMBED_CACHE_NAMESPACE after such changes, or bypass
# caching. Entries are process-local, time-bounded and size-bounded.
#
# Chat is deliberately NOT cached: it is correctness-sensitive (temperature,
# tools, non-determinism), so caching it could silently change behavior.
#
# On a hit, provenance.served_by is suffixed with the honest ":cache" marker and
# the response carries x_szl_cache so callers can SEE the answer came from cache.
# The cached vectors and the upstream tier/sovereign labels are unchanged.
# ---------------------------------------------------------------------------
_EMBED_CACHE_TTL = float(os.environ.get("SZL_EMBED_CACHE_TTL", "300") or 300)  # seconds
_EMBED_CACHE_MAX = int(os.environ.get("SZL_EMBED_CACHE_MAX", "1024") or 1024)  # entries
_EMBED_CACHE: "Dict[str, Tuple[float, Dict[str, Any]]]" = {}
_EMBED_CACHE_LOCK = threading.Lock()
_EMBED_CACHE_SCOPE_KEY = os.urandom(32)


@dataclass(frozen=True)
class _ResolvedEmbeddingProvider(Provider):
    """Freeze the endpoint and credential used by both identity and transport."""

    _resolved_url: str = field(default="", repr=False)
    _resolved_key: Optional[str] = field(default=None, repr=False)

    def base_url(self) -> str:
        return self._resolved_url

    def api_key(self) -> Optional[str]:
        return self._resolved_key

    @classmethod
    def capture(cls, provider: Provider) -> "_ResolvedEmbeddingProvider":
        return cls(
            name=provider.name, base_url_env=provider.base_url_env,
            base_url_default=provider.base_url_default, key_env=provider.key_env,
            sovereign=provider.sovereign, energy_source=provider.energy_source,
            enable_env=provider.enable_env,
            note=provider.note, _resolved_url=provider.base_url(),
            _resolved_key=provider.api_key(),
        )


def _embedding_json(value: Any) -> str:
    """Canonical strict JSON: never coerce objects or object keys into strings."""
    def validate(item: Any) -> None:
        kind = type(item)
        if item is None or kind in (str, bool, int):
            return
        if kind is float and math.isfinite(item):
            return
        if kind is list:
            for child in item:
                validate(child)
            return
        if kind is dict and all(type(key) is str for key in item):
            for child in item.values():
                validate(child)
            return
        raise ValueError("embeddings request must contain only finite JSON values and string object keys")

    validate(value)
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _embed_cache_key(model: str, payload: Dict[str, Any], provider: Provider,
                     namespace: str, caller_scope: str, route_name: str) -> str:
    # HMAC is process-local and never returned or logged. It invalidates reuse
    # on upstream/shared-bearer credential rotation without placing a secret or
    # a reusable credential fingerprint in cache keys. Shared bearer auth is
    # NOT a tenant identity; callers in that service share this cache.
    auth_scope = hmac.new(
        _EMBED_CACHE_SCOPE_KEY,
        _embedding_json([provider.api_key(), caller_scope]).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    identity = {
        "schema": "szl-embedding-cache/v2", "logical_model": model,
        "payload": payload, "namespace": namespace, "auth_scope": auth_scope,
        "route": {"slot": route_name, "provider": provider.name, "base_url": provider.base_url(),
                  "key_env": provider.key_env, "sovereign": provider.sovereign,
                  "energy_source": provider.energy_source},
    }
    blob = _embedding_json(identity)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _embed_cache_get(key: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _EMBED_CACHE_LOCK:
        hit = _EMBED_CACHE.get(key)
        if hit is None:
            return None
        ts, value = hit
        if (now - ts) >= _EMBED_CACHE_TTL:
            _EMBED_CACHE.pop(key, None)
            return None
        return value


def _embed_cache_put(key: str, value: Dict[str, Any]) -> None:
    now = time.time()
    with _EMBED_CACHE_LOCK:
        if len(_EMBED_CACHE) >= _EMBED_CACHE_MAX and key not in _EMBED_CACHE:
            # Simple bound: drop the oldest entry. Cheap and adequate for an
            # in-process exact-hash cache; not an LRU on purpose (no per-get cost).
            oldest = min(_EMBED_CACHE, key=lambda k: _EMBED_CACHE[k][0])
            _EMBED_CACHE.pop(oldest, None)
        # The first (uncached) caller must not hold a reference to cache storage.
        _EMBED_CACHE[key] = (now, json.loads(json.dumps(value)))


def embed_cache_clear() -> None:
    """Drop all cached embeddings (test/ops helper)."""
    with _EMBED_CACHE_LOCK:
        _EMBED_CACHE.clear()


def _as_cache_hit(cached: Dict[str, Any], attempts: List[Attempt]) -> Dict[str, Any]:
    """Return a cached embeddings response, honestly marked as cache-served.

    Deep-copies so callers can't mutate the stored entry. The vectors (`data`)
    are byte-identical to what the upstream returned. Provenance is preserved
    exactly (same provider/tier/sovereign/energy_source — we don't relabel where
    the vector was actually computed) except served_by gains an honest ":cache"
    suffix, and an `x_szl_cache` block makes the cache hit explicit."""
    out = json.loads(json.dumps(cached))  # cheap deep copy of JSON-shaped data
    prov = out.get("x_szl_provenance")
    origin = prov.get("served_by") if isinstance(prov, dict) else None
    if isinstance(prov, dict):
        if origin and not str(origin).endswith(":cache"):
            prov["served_by"] = f"{origin}:cache"
    out["x_szl_cache"] = {
        "served_by": "cache",
        "hit": True,
        "origin_served_by": origin,
        "lookup_attempts": [a.__dict__ for a in attempts],
        "note": "exact-hash embeddings cache hit; vectors byte-identical to the "
                "upstream result; no recompute, no fabrication.",
    }
    return out


def embed(
    model: str,
    input_: Any,
    *,
    timeout: float = 60.0,
    extra: Optional[Dict[str, Any]] = None,
    use_cache: bool = True,
    request_budget: Optional[RequestBudget] = None,
) -> Dict[str, Any]:
    """Run an embeddings call through the HOME-node-first sovereign chain.

    Mirrors chat(): OpenAI-shaped /v1/embeddings response with an added
    `x_szl_provenance` block (identical honesty contract — served_by, sovereign
    true ONLY for owned metal, tier, full attempts trail). Each sovereign node is
    a SEPARATE worker; this is sequential failover, never fused VRAM. Raises
    RouterError if every route fails (no fabricated vector).

    An exact-hash cache (TTL + size cap) serves byte-identical vectors for a
    repeated request to the same resolved route and marks the answer honestly as
    served_by ...:cache. Set use_cache=False to force a fresh upstream call.
    Hidden upstream weight changes require a cache namespace rotation or bypass;
    neither a model alias nor the configured namespace proves a weights revision.
    Non-JSON inputs and extra overrides of model/input raise ValueError.

    `request_budget`, when supplied, is the same attempt counter and absolute
    deadline as chat(). A cache hit is not a dispatch and does not reserve an
    attempt. Without a budget, each provider keeps its own retry cap."""
    if request_budget is not None and not isinstance(request_budget, RequestBudget):
        raise TypeError("request_budget must be a RequestBudget")
    if request_budget is not None:
        request_budget.validate_caller_timeout(timeout)
    if type(model) is not str or not model:
        raise ValueError("embeddings model must be a non-empty string")
    if extra is not None and type(extra) is not dict:
        raise ValueError("embeddings extra must be an object")
    if extra and {"model", "input"}.intersection(extra):
        raise ValueError("embeddings extra cannot override model or input")
    # Validate and detach before lookup, including on use_cache=False. Hashing
    # unsupported objects via default=str allowed them to alias valid strings.
    request = json.loads(_embedding_json({"input": input_, "extra": extra or {}}))
    namespace = os.environ.get("SZL_EMBED_CACHE_NAMESPACE", "")
    caller_scope = os.environ.get("SZL_ROUTER_TOKEN", "").strip()
    routes = []
    embed_routes = list(resolve_embed_routes(model))
    # Salad is a chat-serving upstream only here. Embeddings never route to it,
    # but an unknown backend selector, or salad selected without its config,
    # fails closed for embeddings too so the posture is consistent.
    if selected_backend() == BACKEND_INVALID or (
            selected_backend() == BACKEND_SALAD
            and not salad_backend_state()["salad"]["configured"]):
        _salad_ready_or_raise(model)
    if any(pn == SALAD_PROVIDER for pn, _ in embed_routes):
        raise BackendConfigError(
            "provider 'salad' serves chat only; embeddings stay on the laptop routes",
            [Attempt(SALAD_PROVIDER, model, ok=False, error="salad not an embeddings route")],
            terminal_reason="backend_not_selected")
    for provider_name, upstream_model in embed_routes:
        configured = PROVIDERS.get(provider_name)
        provider = _ResolvedEmbeddingProvider.capture(configured) if configured else None
        routes.append((provider_name, upstream_model, provider))

    prov = Provenance()
    attempts: List[Attempt] = []

    for provider_name, upstream_model, provider in routes:
        if request_budget is not None and request_budget.terminal is not None:
            break
        if provider is None or not provider.available():
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="provider unavailable (no key/url)"))
            continue

        # Direct provider:model embedding overrides can select chargeable cloud
        # models, but this path has no cloud spend guard or qualified quota data.
        # Reject them before either cache lookup or transport.
        if _tier_of(provider) != "sovereign":
            attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                    error="cloud embeddings pricing/quota unqualified; route disabled"))
            continue

        payload: Dict[str, Any] = {"model": upstream_model, "input": request["input"]}
        payload.update(request["extra"])
        cache_key = (_embed_cache_key(model, payload, provider, namespace, caller_scope, provider_name)
                     if use_cache else None)
        if cache_key is not None:
            cached = _embed_cache_get(cache_key)
            if cached is not None:
                return _as_cache_hit(cached, attempts)

        t0 = time.time()
        try:
            result = _post_with_retry(
                _post_embeddings, provider, payload, timeout,
                budget=request_budget,
                on_attempt=attempts.append if request_budget is not None else None,
            )
        except BudgetStop:
            break
        except urllib.error.HTTPError as e:
            dt = int((time.time() - t0) * 1000)
            if request_budget is None:
                try:
                    err_body = e.read().decode("utf-8")[:200]
                except Exception:
                    err_body = str(e)
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        status=e.code, error=err_body, latency_ms=dt))
            if request_budget is not None and request_budget.terminal is not None:
                break
            continue
        except Exception as e:  # noqa: BLE001 - honest catch-all, recorded
            dt = int((time.time() - t0) * 1000)
            if request_budget is None:
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        error=f"{type(e).__name__}: {e}"[:200],
                                        latency_ms=dt))
            if request_budget is not None and request_budget.terminal is not None:
                break
            continue

        dt = int((time.time() - t0) * 1000)
        detail = _embedding_response_error(result, payload)
        if detail is not None:
            if request_budget is None:
                attempts.append(Attempt(provider_name, upstream_model, ok=False,
                                        status=200, error=detail, latency_ms=dt))
            else:
                failed = attempts[-1]
                failed.ok = False
                failed.status = 200
                failed.error = detail
                failed.latency_ms = dt
            continue
        if request_budget is None:
            attempts.append(Attempt(provider_name, upstream_model, ok=True,
                                    status=200, latency_ms=dt))
        else:
            attempts[-1].latency_ms = dt
            request_budget.mark_success()
            _budget_fields(prov, request_budget)
        prov.served_by = f"{provider_name}:{upstream_model}"
        prov.provider = provider_name
        prov.upstream_model = upstream_model
        prov.base_url = provider.base_url()
        prov.sovereign = provider.sovereign
        prov.energy_source = provider.energy_source
        prov.tier = _tier_of(provider)
        prov.attempts = attempts
        result["x_szl_provenance"] = prov.to_dict()
        if cache_key is not None:
            _embed_cache_put(cache_key, result)
        return result

    reason = None
    if request_budget is not None:
        if request_budget.terminal is None:
            request_budget.close(_closed_reason(attempts, request_budget.reserved))
        reason = request_budget.terminal
    raise RouterError(
        f"all embed routes failed for model '{model}'", attempts, reason)


def status() -> Dict[str, Any]:
    """Configuration/arm snapshot, not live model readiness.

    'available' means required URL, credentials and opt-in are configured;
    no upstream inference is performed here. Model qualification is model-level,
    never provider-level for non-openai providers.
    """
    out = []
    for name, p in PROVIDERS.items():
        out.append({
            "provider": name,
            "available": p.available(),
            # 'available' is an arm/config check, NOT a successful inference probe.
            "availability_basis": "configuration_only",
            "inference_readiness": "NOT_PROBED",
            "sovereign": p.sovereign,
            "tier": _tier_of(p),
            "qualified_models": sorted(
                m for (pn, m) in QUALIFIED_PAID_ROUTES if pn == name),
            "energy_source": p.energy_source,
            "base_url": p.base_url() or None,
            "needs_key": bool(p.key_env),
            "note": p.note,
        })
    return {
        "providers": out,
        "logical_models": {k: v for k, v in MODEL_ROUTES.items()},
        "embed_models": {k: v for k, v in EMBED_ROUTES.items()},
        "default_model": DEFAULT_MODEL,
        "backend": salad_backend_state(),
    }


# energy_source values we are allowed to claim, honestly. "self-hosted" and
# "grid" are the only TRUE ones today (our own metal still runs on grid power;
# third-party clouds are grid). The rest are the Sovereign-Resilience / Stranded-
# Energy roadmap targets — only ever set when verifiably true (no greenwashing).
HONEST_ENERGY_SOURCES = ["self-hosted", "grid"]
ROADMAP_ENERGY_SOURCES = ["solar", "curtailed-wind", "hydro", "flare-mitigated", "biogas"]


# ---------------------------------------------------------------------------
# Wasted-energy harvest signal (R-HARVEST-FABRIC).
#
# Real, no-key, public grid feeds that tell us when the grid is WASTING power —
# i.e. when running our own GPU is effectively free because the grid is paying
# to offload load (negative wholesale price) or renewables exceed demand
# (curtailment). We never invent numbers: each feed is fetched independently and
# tolerantly; a feed that is down is reported "unreachable", not faked. This is
# REAL GRID DATA under the HONEST "grid" source — it NEVER flips the sovereign
# label and joules stay SAMPLE until an on-box hardware meter (NVML) feeds them.
# ---------------------------------------------------------------------------
_HARVEST_FEEDS = {
    "wholesale_price": "https://api.awattar.de/v1/marketdata",          # DE wholesale, EUR/MWh
    "renewable_share": "https://api.energy-charts.info/ren_share?country=de",
    "carbon_intensity": "https://api.carbonintensity.org.uk/intensity",  # UK gCO2/kWh + index
}
_HARVEST_TTL = 300.0  # seconds; don't hammer the public feeds
_HARVEST_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def _get_json(url: str, timeout: float) -> Any:
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "szl-router/1.0 (+harvest)")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_awattar(timeout: float) -> Dict[str, Any]:
    try:
        d = _get_json(_HARVEST_FEEDS["wholesale_price"], timeout)
        rows = d.get("data") or []
        now_ms = time.time() * 1000
        price_now: Optional[float] = None
        nxt: List[float] = []
        for r in rows:
            st, en, mp = r.get("start_timestamp"), r.get("end_timestamp"), r.get("marketprice")
            if st is None or en is None or mp is None:
                continue
            if st <= now_ms < en:
                price_now = mp
            elif st > now_ms:
                nxt.append(mp)
        return {
            "status": "live", "market": "DE", "unit": "EUR/MWh",
            "price_now": price_now,
            "next_min": (min(nxt) if nxt else None),
            "next_max": (max(nxt) if nxt else None),
            "next_negative_windows": sum(1 for p in nxt if p < 0),
            "source": "api.awattar.de",
        }
    except Exception as e:  # noqa: BLE001 - honest unreachable, never faked
        return {"status": "unreachable", "error": f"{type(e).__name__}: {e}"[:120],
                "source": "api.awattar.de"}


def _fetch_ren_share_de(timeout: float) -> Dict[str, Any]:
    try:
        d = _get_json(_HARVEST_FEEDS["renewable_share"], timeout)
        series = d[0] if isinstance(d, list) and d else {}
        data = series.get("data") or []
        vals = [v for v in data if isinstance(v, (int, float))]
        return {"status": "live", "country": "DE",
                "renewable_share_pct": (vals[-1] if vals else None),
                "source": "api.energy-charts.info"}
    except Exception as e:  # noqa: BLE001
        return {"status": "unreachable", "error": f"{type(e).__name__}: {e}"[:120],
                "source": "api.energy-charts.info"}


def _fetch_uk_carbon(timeout: float) -> Dict[str, Any]:
    try:
        d = _get_json(_HARVEST_FEEDS["carbon_intensity"], timeout)
        intensity = ((d.get("data") or [{}])[0] or {}).get("intensity") or {}
        return {"status": "live", "region": "UK",
                "gco2_per_kwh": intensity.get("actual") if intensity.get("actual") is not None
                else intensity.get("forecast"),
                "index": intensity.get("index"),
                "source": "api.carbonintensity.org.uk"}
    except Exception as e:  # noqa: BLE001
        return {"status": "unreachable", "error": f"{type(e).__name__}: {e}"[:120],
                "source": "api.carbonintensity.org.uk"}


# Posture thresholds. Kept as a pure function so the classification is
# deterministic and unit-testable WITHOUT any network.
_CHEAP_EUR_MWH = 30.0
_EXPENSIVE_EUR_MWH = 100.0
_CURTAILMENT_REN_PCT = 100.0  # renewables meeting/exceeding load


def _classify_harvest(
    price_now: Optional[float],
    next_min: Optional[float],
    ren_share_pct: Optional[float],
) -> Tuple[str, bool, bool]:
    """-> (grid_price_posture, wasted_energy_available, next_window_negative).

    Pure. posture in
    {negative-price, curtailed-renewable, cheap, normal, expensive, unknown}."""
    window_ahead = next_min is not None and next_min < 0
    if price_now is not None and price_now < 0:
        return "negative-price", True, window_ahead       # grid PAYING to offload
    if ren_share_pct is not None and ren_share_pct >= _CURTAILMENT_REN_PCT:
        return "curtailed-renewable", True, window_ahead  # clean power > demand
    if price_now is not None and price_now < _CHEAP_EUR_MWH:
        return "cheap", False, window_ahead
    if price_now is not None and price_now > _EXPENSIVE_EUR_MWH:
        return "expensive", False, window_ahead
    if price_now is not None or ren_share_pct is not None:
        return "normal", False, window_ahead
    return "unknown", False, window_ahead


def harvest_status(allow_network: bool = True, timeout: float = 8.0,
                   force: bool = False) -> Dict[str, Any]:
    """Live wasted-energy harvest posture from real public grid feeds.

    Cached for _HARVEST_TTL so /fabric stays cheap. With allow_network=False it
    serves the last cache (or an honest 'not-probed' if none). NEVER fabricates:
    a down feed is reported 'unreachable' and simply doesn't drive the posture."""
    now = time.time()
    cached = _HARVEST_CACHE.get("data")
    if cached is not None and not force and (now - float(_HARVEST_CACHE["ts"])) < _HARVEST_TTL:
        out = dict(cached); out["cached"] = True; return out
    if not allow_network:
        if cached is not None:
            out = dict(cached); out["cached"] = True; return out
        return {
            "status": "not-probed", "grid_price_posture": "unknown",
            "wasted_energy_available": False, "next_window_negative": False,
            "energy_source": "free-public-grid-feeds", "joules_label": "sample",
            "sovereign": False, "note": "offline: no network probe performed",
        }

    awattar = _fetch_awattar(timeout)
    ren = _fetch_ren_share_de(timeout)
    carbon = _fetch_uk_carbon(timeout)
    price_now = awattar.get("price_now") if awattar.get("status") == "live" else None
    next_min = awattar.get("next_min") if awattar.get("status") == "live" else None
    ren_pct = ren.get("renewable_share_pct") if ren.get("status") == "live" else None
    posture, wasted, window_ahead = _classify_harvest(price_now, next_min, ren_pct)
    any_live = any(s.get("status") == "live" for s in (awattar, ren, carbon))

    data = {
        "status": "live" if any_live else "unreachable",
        "grid_price_posture": posture,
        "wasted_energy_available": wasted,
        "next_window_negative": window_ahead,
        "energy_source": "free-public-grid-feeds",
        "joules_label": "sample",   # no on-router meter — MEASURED only on-box via NVML
        "sovereign": False,         # grid data NEVER flips the sovereign label
        "signals": {"wholesale_price": awattar, "renewable_share": ren,
                    "carbon_intensity": carbon},
        "doctrine": ("we soak ALREADY-WASTED grid energy; no free-energy; joules SAMPLE "
                     "until an on-box meter; this grid signal NEVER sets sovereign:true."),
        "cached": False,
    }
    _HARVEST_CACHE["ts"] = now
    _HARVEST_CACHE["data"] = data
    return dict(data)


def should_soak_wasted_energy(allow_network: bool = True) -> bool:
    """PROACTIVE/batch admission gate: True only when the grid is effectively
    paying us to absorb load (negative wholesale price) or renewables exceed
    demand (curtailment). Reactive/user turns NEVER consult this — they always
    serve. Mirrors the platform energy_gate_adapter contract."""
    try:
        return bool(harvest_status(allow_network=allow_network).get("wasted_energy_available"))
    except Exception:  # noqa: BLE001 - fail closed: no soak if we can't read the grid
        return False


def fabric_status(include_harvest: bool = True, allow_network: bool = True) -> Dict[str, Any]:
    """Energy/sovereignty posture of the whole fabric — honest, live.

    Maps the provider registry onto the Sovereign-Resilience tier ladder
    (sovereign own-metal, unqualified cloud candidates, paid grid) and
    reports a single posture: green = a sovereign node is up AND has a fallback;
    yellow = degraded (only one route, or no sovereign node up); red = no
    admitted route. Never claims sovereign/clean-energy that isn't literally true.

    When include_harvest, overlays the live wasted-energy grid-price posture
    (R-HARVEST-FABRIC) under the HONEST grid source. If a real wasted-energy
    window is open AND a sovereign node is up, surfaces a distinct, honest
    HARVESTING display state (real wasted grid power soaked on our own metal —
    not greenwash). The harvest overlay NEVER changes the sovereign label."""
    sovereign, free_grid, paid_grid, unqualified_grid, qualified_paid = [], [], [], [], []
    for name, p in PROVIDERS.items():
        tier = _tier_of(p)
        qual_models = sorted(m for (pn, m) in QUALIFIED_PAID_ROUTES if pn == name)
        rec = {
            "provider": name,
            "armed": p.available() and tier in ("sovereign", "free-grid", "qualified-paid"),
            "sovereign": p.sovereign,
            "energy_source": p.energy_source,
            "note": p.note,
        }
        (sovereign if tier == "sovereign"
         else paid_grid if tier == "paid-grid"
         else free_grid if tier == "free-grid"
         else qualified_paid if tier == "qualified-paid"
         else unqualified_grid).append(rec)
        if qual_models and not p.sovereign and name != "openai":
            # Model-level qualified subset on a provider whose provider-level
            # tier is still paid-grid / unqualified-grid (moonshot with
            # kimi-k3.1-pro qualified but kimi-k2.5 blocked; zhipu with
            # glm-5.3 / glm-5.3-flash qualified but all other models
            # unverified). List the subset here so the ladder never hides a
            # qualified route behind its provider bucket, and never
            # over-claims the provider either.
            qualified_paid.append({
                "provider": name,
                "armed": p.available(),
                "sovereign": False,
                "energy_source": p.energy_source,
                "note": p.note,
                "qualified_models": qual_models,
            })

    sov_armed = [r for r in sovereign if r["armed"]]
    # A configured paid key is not a route while strict pre-call reservation is absent.
    grid_armed = [r for r in free_grid if r["armed"]]
    total_armed = len(sov_armed) + len(grid_armed)
    if sov_armed and total_armed >= 2:
        posture = "green"      # sovereign up + at least one fallback
    elif total_armed >= 1:
        posture = "yellow"     # degraded: no sovereign, or no redundancy
    else:
        posture = "red"        # nothing armed

    harvest = harvest_status(allow_network=allow_network) if include_harvest else None
    wasted = bool(harvest and harvest.get("wasted_energy_available"))
    harvesting = wasted and bool(sov_armed)   # real wasted power + our own metal up
    energy_window = (harvest.get("grid_price_posture") if harvest else "not-probed")
    if harvesting:
        display_state = "HARVESTING"
        harvest_hint = ("real wasted-energy window open AND sovereign GPU up: bias "
                        "proactive/batch routing to own metal now (grid is paying to offload).")
    elif wasted:
        display_state = posture
        harvest_hint = ("wasted-energy window open but no sovereign node up: bring the GPU "
                        "online to soak it; do NOT label grid as sovereign.")
    else:
        display_state = posture
        harvest_hint = "no wasted-energy window; normal sovereign-first routing."

    out: Dict[str, Any] = {
        "posture": posture,            # resilience color (route availability)
        "display_state": display_state,  # HARVESTING overlay when truly harvesting
        "harvesting": harvesting,
        "energy_window": energy_window,  # negative-price | curtailed-renewable | cheap | normal | expensive | unknown | not-probed
        "wasted_energy_available": wasted,
        "prefer_sovereign_for_batch": harvesting,
        "harvest_hint": harvest_hint,
        "sovereign_up": bool(sov_armed),
        "routes_armed": total_armed,
        "ladder": {
            "tier_0_allodial_solar": {
                "status": "roadmap",
                "what": "own weights + own solar + own metal = unkillable, sovereign:true",
                "energy_source": "solar (not yet — claim only when literally true)",
            },
            "tier_1_sovereign_gpu": {
                "status": "live" if sov_armed else "armed-but-down" if sovereign else "absent",
                "providers": sovereign,
                "what": "our own GPU node(s) over Tailscale; sovereign:true, grid power today",
            },
            "tier_2_free_grid_faucets": {
                "status": "armed" if [r for r in free_grid if r["armed"]] else "unqualified",
                "providers": free_grid,
                "what": "No cloud model is currently qualified as free by this source revision.",
            },
            "unqualified_grid_candidates": {
                "status": "blocked",
                "providers": unqualified_grid,
                "what": "Keys and URLs do not prove model pricing, quota, or terms; routes are disabled.",
            },
            "tier_3_paid_grid": {
                "providers": paid_grid,
                "what": "paid cloud candidate (Moonshot K2 series, closing/retiring); blocked until exact pricing and strict pre-call reservation qualify it; sovereign:false",
            },
            "tier_3b_qualified_paid": {
                "status": ("qualified" if [r for r in qualified_paid if r["armed"]]
                           else "keyed-but-blocked" if qualified_paid else "absent"),
                "providers": qualified_paid,
                "what": "owner-qualified paid routes: provider-level openai (2026-11-16) plus the model-level frontier routes moonshot/kimi-k3.1-pro, zhipu/glm-5.3 and zhipu/glm-5.3-flash (2026-11-19); served ONLY under strict pre-call USD reservation (kill switch, max_tokens ceiling, spend cap); strictly last-fallback; sovereign:false",
            },
        },
        "honest_energy_sources": HONEST_ENERGY_SOURCES,
        "roadmap_energy_sources": ROADMAP_ENERGY_SOURCES,
        "doctrine": "sovereign:true ONLY on own metal; energy_source claims must be real; "
                    "unqualified and paid cloud candidates are disabled; owner-qualified paid "
                    "routes (openai provider-level; moonshot/zhipu model-level, 2026-11-19) "
                    "serve only under strict pre-call reservation; harvest is real grid data "
                    "(never sovereign); joules SAMPLE until an on-box meter; no half-state.",
    }
    if harvest is not None:
        out["harvest"] = harvest
    return out

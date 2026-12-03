"""Ingress guard gateway (ADR-0018 #8). Executes policy; router_control publishes it.

Scaffold: classifier is an injected callable. No weights, no network, no deploy.
Default mode is bypass (not enforcing); enforce needs a published, valid policy.
"""
from .policy import GuardPolicy, load_policy
from .ratelimit import TokenBuckets
from .gateway import GuardGateway, Decision
__all__ = ["GuardPolicy", "load_policy", "TokenBuckets", "GuardGateway", "Decision"]

"""Replay and validity-window guard for x402 payments.

A signed x402 payment payload is a bearer credential. Nothing in the
signature stops the same payload being presented again: the facilitator's
`verify` answers "is this signature valid and funded", not "has this service
already honoured it". Without a guard, one real payment buys unlimited calls.

This is measured, not theoretical. Academic testing against live x402
endpoints produced 248 grants from a single payment on servers that did not
record the payment id atomically before releasing the resource
(arXiv 2605.11781, Attack II).

The guard does two things:

1. **Claim before grant.** A payload is claimed atomically before any work is
   done or settled. A second presentation of the same payload is rejected
   while the first claim stands.
2. **Enforce the window.** EIP-3009 authorizations carry validAfter and
   validBefore. They are checked against server time with a small skew
   allowance, independently of whatever the facilitator does.

**Scope limit, stated plainly.** The store is in-process. It protects a
single application instance. Running more than one replica without a shared
store leaves a replay window between replicas, because each keeps its own
set of claims. Set X402_REPLAY_STORE=shared-required to make the service
refuse to serve paid requests when it cannot guarantee that property, rather
than appearing to be protected when it is not.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from typing import Any

import structlog

logger = structlog.get_logger()

# How long a claim is remembered. Must exceed the payment's own validity
# window, otherwise a payload could be replayed after its claim expires but
# while its signature is still live. x402 requirements here use
# max_timeout_seconds=300, so 1 hour leaves a wide margin.
CLAIM_TTL_SECONDS = 3600

# Tolerance for clock skew between the payer and this server, in seconds.
VALIDITY_SKEW_SECONDS = 60

# Refuse to serve paid requests unless a cross-replica store is in place.
REQUIRE_SHARED_STORE = (
    os.environ.get("X402_REPLAY_STORE", "").strip().lower() == "shared-required"
)

_claims: dict[str, float] = {}
_lock = asyncio.Lock()


def payment_key(payload: Any) -> str:
    """Stable identifier for one signed payment.

    Derived from the signed material itself rather than from a scheme-specific
    nonce field, so it works for any x402 mechanism. A replayed header is
    byte-identical in its signed parts, so it produces the same key.
    """
    raw = getattr(payload, "payload", None)
    if not isinstance(raw, dict):
        raw = {"repr": repr(payload)}
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _authorization(payload: Any) -> dict[str, Any]:
    raw = getattr(payload, "payload", None)
    if isinstance(raw, dict):
        auth = raw.get("authorization")
        if isinstance(auth, dict):
            return auth
    return {}


def _as_int(value: Any) -> int | None:
    try:
        return int(str(value), 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return None


def check_validity_window(payload: Any, now: float | None = None) -> str | None:
    """Return a rejection reason if the authorization is outside its window.

    Returns None when the window is satisfied, or when the mechanism carries
    no window (nothing to enforce). Never raises.
    """
    auth = _authorization(payload)
    if not auth:
        return None

    current = int(now if now is not None else time.time())

    valid_after = _as_int(auth.get("validAfter", auth.get("valid_after")))
    if valid_after is not None and current + VALIDITY_SKEW_SECONDS < valid_after:
        return "authorization_not_yet_valid"

    valid_before = _as_int(auth.get("validBefore", auth.get("valid_before")))
    if valid_before is not None and current - VALIDITY_SKEW_SECONDS > valid_before:
        return "authorization_expired"

    return None


def _prune(now: float) -> None:
    expired = [key for key, seen in _claims.items() if now - seen > CLAIM_TTL_SECONDS]
    for key in expired:
        del _claims[key]


async def claim(payload: Any) -> tuple[bool, str]:
    """Atomically claim a payment. Returns (claimed, key).

    `claimed` is False when this payload has already been honoured. The caller
    must do no work and release nothing in that case.
    """
    key = payment_key(payload)
    now = time.time()
    async with _lock:
        _prune(now)
        if key in _claims:
            logger.warning("x402_payment_replay_rejected", payment_key=key[:16])
            return False, key
        _claims[key] = now
    return True, key


async def release(key: str) -> None:
    """Release a claim so the payer can retry.

    Called only when the grant did not happen — settlement failed before any
    resource was served. Never call this after the resource has been returned.
    """
    async with _lock:
        _claims.pop(key, None)
    logger.info("x402_payment_claim_released", payment_key=key[:16])


def claims_held() -> int:
    """Number of live claims. For /v1/health."""
    return len(_claims)

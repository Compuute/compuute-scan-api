"""POST /v1/scan/pay — pay-per-scan via x402 micropayments. No API key required.

Agents pay $0.10 (configurable) in USDC on Base L2 per scan. The 402 body is
x402 v2 PaymentRequired and carries the Bazaar discovery extension, so
facilitators that support it (CDP → Bazaar catalog) index this endpoint when
the first payment settles.
"""
from __future__ import annotations

import structlog
from fastapi import APIRouter, Header, status
from fastapi.responses import JSONResponse
from x402.http.utils import encode_payment_response_header

from api.serializers.scan_serializer import ScanRequest, ScanResponse
from api.services.scan import ScanError, scan_repo
from api.services.payment_guard import (
    REQUIRE_SHARED_STORE,
    check_validity_window,
)
from api.services.payment_guard import claim as claim_payment
from api.services.payment_guard import release as release_payment
from api.services.x402_service import (
    PRICE_PER_SCAN_USD,
    create_payment_required_response,
    decode_payment_header,
    is_x402_configured,
    settle_payment,
    verify_payment,
)

logger = structlog.get_logger()
router = APIRouter()


def _payment_required(extra: dict | None = None) -> JSONResponse:
    """402 with x402 v2 PaymentRequired body (+ optional error fields)."""
    body = create_payment_required_response()
    if extra:
        body = {**extra, **body}
    return JSONResponse(
        status_code=402,
        content=body,
        headers={"X-Payment-Protocol": "x402"},
    )


@router.post(
    "/scan/pay",
    response_model=ScanResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_200_OK,
    summary="Pay-per-scan via x402 (no API key required)",
    description=(
        "Agent-callable scan endpoint billed per-call via x402 micropayments on "
        f"Base L2 USDC. Current price: ${PRICE_PER_SCAN_USD:.2f} per scan.\n\n"
        "**Flow (x402 v2):**\n"
        "1. POST without `X-Payment` header → 402 with x402 payment requirements.\n"
        "2. Agent signs the payment (EIP-3009 USDC transfer) per the `accepts` entry.\n"
        "3. POST with `X-Payment: <base64 PaymentPayload>` header → server verifies "
        "via the facilitator, runs the scan, settles, and returns the result with a "
        "`PAYMENT-RESPONSE` header containing the settlement receipt.\n\n"
        "**When NOT to use:** if the free tier suffices, use `/v1/scan` "
        "instead. This endpoint is for agents paying autonomously."
    ),
    responses={
        200: {"description": "Scan completed successfully."},
        402: {"description": "Payment required. Body is an x402 v2 PaymentRequired object."},
        413: {"description": "Repo exceeds size limit."},
        422: {"description": "Paid request with a missing or invalid body."},
        503: {"description": "x402 not configured on this server."},
    },
)
async def scan_with_x402(
    payload: ScanRequest | None = None,
    x_payment: str | None = Header(default=None, alias="X-Payment"),
):
    """Scan with x402 micropayment.

    The request body is deliberately OPTIONAL so that the payment gate runs
    before body validation. x402 clients discover pricing by probing the
    endpoint with no body (this is what `awal x402 details` does, and what a
    Bazaar crawler does): with a required body, FastAPI answered 422 before
    this function ran, and the client concluded the endpoint takes no
    payment at all. A body is still required once a payment is presented.
    """
    if not is_x402_configured():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "code": "x402_not_configured",
                "message": "x402 payments not configured (X402_WALLET_ADDRESS not set).",
            },
        )

    # No payment header → 402 with requirements + Bazaar discovery extension.
    # Reached with or without a body: this is the discovery path.
    if not x_payment:
        return _payment_required()

    # Paying, but nothing to scan — a real client error, not a discovery probe.
    if payload is None:
        return JSONResponse(
            status_code=422,  # literal: the Starlette constant was renamed and deprecated
            content={
                "code": "missing_body",
                "message": 'Request body is required when paying. Send {"repo_url": "https://github.com/org/repo"}.',
            },
        )

    # The replay guard is in-process. If the deployment has been told that a
    # cross-replica store is mandatory, refuse paid traffic rather than serve
    # it with a protection that only holds on one instance.
    if REQUIRE_SHARED_STORE:
        logger.error("x402_replay_store_unavailable")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "code": "x402_replay_store_unavailable",
                "message": "Paid scans are disabled: no shared replay store is configured.",
            },
        )

    # Decode the base64 PaymentPayload from the header (fail-closed).
    payment = decode_payment_header(x_payment)
    if payment is None:
        return _payment_required(
            {"code": "x402_malformed_payment", "message": "X-Payment header is not a valid x402 v2 payload."}
        )

    # Enforce the authorization's own validity window before spending a
    # facilitator round-trip on it.
    window_reason = check_validity_window(payment)
    if window_reason is not None:
        return _payment_required(
            {"code": "x402_invalid_payment", "message": f"Payment authorization rejected ({window_reason})."}
        )

    # Verify against OUR requirements via the facilitator.
    verification = await verify_payment(payment)
    if not verification.is_valid:
        return _payment_required(
            {
                "code": "x402_invalid_payment",
                "message": verification.invalid_message
                or f"Invalid or insufficient x402 payment ({verification.invalid_reason}).",
            }
        )

    # Claim the payment before anything is settled or served. A verified
    # payload is a bearer credential: without an atomic claim the same header
    # replays into unlimited scans, and the facilitator will not stop it —
    # `verify` answers whether the signature is good, not whether we already
    # honoured it.
    claimed, payment_key = await claim_payment(payment)
    if not claimed:
        return _payment_required(
            {
                "code": "x402_payment_replayed",
                "message": "This payment has already been used. Sign a new one.",
            }
        )

    # Settle BEFORE the resource is produced. Settling after the scan — or
    # treating settlement failure as non-fatal — is the revert-grant pattern:
    # the work is delivered, the money never moves, and nothing in the logs
    # says so. On an irreversible rail there is no chargeback behind it.
    settlement = await settle_payment(payment)
    if settlement is None or not settlement.success:
        await release_payment(payment_key)
        reason = "transport_error" if settlement is None else (settlement.error_reason or "rejected")
        logger.warning("scan_x402_settlement_failed", reason=reason, payer=verification.payer)
        return _payment_required(
            {
                "code": "x402_settlement_failed",
                "message": f"Payment did not settle ({reason}). Nothing was charged for this request.",
            }
        )

    # Paid and settled. From here the payer is owed an answer: a scan failure
    # is returned with the settlement receipt rather than silently swallowing
    # a payment that has already moved on-chain.
    headers = {"X-Payment-Protocol": "x402"}
    receipt = encode_payment_response_header(settlement)
    headers["PAYMENT-RESPONSE"] = receipt
    headers["X-PAYMENT-RESPONSE"] = receipt  # v1-style alias some clients read

    try:
        result = scan_repo(payload.repo_url)
    except ScanError as e:
        logger.warning(
            "scan_x402_failed_after_settlement",
            code=e.code,
            repo=payload.repo_url,
            transaction=settlement.transaction,
        )
        return JSONResponse(
            status_code=e.http_status,
            content={"code": e.code, "message": e.message},
            headers=headers,
        )

    logger.info(
        "scan_x402_complete",
        repo=payload.repo_url,
        score=result["score"],
        critical=result["summary"]["critical"],
        high=result["summary"]["high"],
        payer=verification.payer,
        transaction=settlement.transaction,
    )
    return JSONResponse(status_code=200, content=result, headers=headers)

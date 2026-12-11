"""Public webhook of the input channels (AD-11): ``POST /public/v1/channels/{public_id}/events``.

Called by the messaging platform (e.g. Microsoft Bot Framework), not by API clients: no API key, no origin check
(authentication is the provider's own proof, verified in the service) and not part of the OpenAPI schema. HTTP only:
every rule lives in ``services.input_channels.ingest``. Answers are uniform and fixed, so nothing about the channel,
the request or the sender can leak: 404 ``Not Found``, 401 ``Unauthorized``, 403 ``Forbidden``, 400 ``Bad Request``,
503 ``Service Unavailable``, and 200 without a body.
"""

import time
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated

from db.database import get_db
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from routers.controls.body_limit import BodyReadAborted, read_body_capped
from routers.controls.ip_rate_limit import client_ip_from_request
from services.input_channels import rate_limits
from services.input_channels.ingest import (
    MalformedRequestError,
    build_raw_request,
    canonical_public_id,
    handle_inbound,
)
from sqlalchemy.orm import Session
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

input_channel_events_router = APIRouter()

_RETRY_AFTER_UNAVAILABLE = "5"
# A platform delivers a few KiB in milliseconds; a slow body must not eat the request deadline.
_BODY_READ_TIMEOUT_S = 5.0

DbDep = Annotated[Session, Depends(get_db)]


def get_ingest_cfg() -> InputChannelsConfig:
    """Resolved input channels configuration (overridable in tests)."""
    return get_input_channels_config()


CfgDep = Annotated[InputChannelsConfig, Depends(get_ingest_cfg)]


def _answer(status_code: int, headers: dict[str, str] | None = None) -> Response:
    """Fixed answers: 200 without a body, otherwise ``{"detail": <standard HTTP phrase>}``."""
    if status_code == HTTPStatus.OK:
        return Response(status_code=HTTPStatus.OK)
    extra = dict(headers or {})
    if status_code == HTTPStatus.SERVICE_UNAVAILABLE:
        extra.setdefault("Retry-After", _RETRY_AFTER_UNAVAILABLE)
    return JSONResponse(
        {"detail": HTTPStatus(status_code).phrase}, status_code=status_code, headers=extra
    )


@input_channel_events_router.post(
    "/channels/{public_id}/events", include_in_schema=False
)
async def receive_channel_event(
    public_id: str, request: Request, db: DbDep, cfg: CfgDep
) -> Response:
    started = time.monotonic()  # the request deadline runs from ARRIVAL
    # 1. Kill switch: the endpoint does not exist (even before the IP budget is spent).
    if not cfg.enabled:
        return _answer(HTTPStatus.NOT_FOUND)
    # 2. Per-IP ceiling and the channel's own (ip, id) budget, only PEEKED (no state is created for anything the
    #    caller chooses; budgets are charged in the service once the channel is known), then the capped
    #    body read (bytes actually read). Errors keep the fixed bodies.
    client_ip = client_ip_from_request(request)
    retry_after = rate_limits.preflight(
        client_ip, cfg.ip_rate_limit_per_minute, canonical_public_id(public_id)
    )
    if retry_after is not None:
        return _answer(HTTPStatus.TOO_MANY_REQUESTS, {"Retry-After": str(retry_after)})
    try:
        body = await read_body_capped(
            request, cfg.max_body_bytes, read_timeout_s=_BODY_READ_TIMEOUT_S
        )
    except HTTPException as exc:  # 413 / 408 (body cap, slow client)
        keep = {k: v for k, v in (exc.headers or {}).items() if k.lower() == "retry-after"}
        return _answer(exc.status_code, keep)
    except BodyReadAborted:
        return _answer(HTTPStatus.BAD_REQUEST)
    try:
        raw = build_raw_request(
            method=request.method,
            path=request.url.path,
            headers=request.headers.items(),
            query=dict(request.query_params),
            body=body,
        )
    except MalformedRequestError:
        return _answer(HTTPStatus.BAD_REQUEST)
    result = await handle_inbound(
        db,
        public_id=public_id,
        raw=raw,
        cfg=cfg,
        now=datetime.now(UTC),
        client_ip=client_ip,
        started=started,
    )
    headers = {"Retry-After": str(result.retry_after)} if result.retry_after else None
    return _answer(result.http_status, headers)

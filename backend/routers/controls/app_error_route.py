"""Shared ``APIRoute`` that maps application errors to ``{"detail", "error_code"}`` JSON responses."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute


def app_error_route(
    *exc_types: type[Exception],
    scrub_validation_errors: bool = False,
    message_for: Callable[[Exception], str | None] | None = None,
) -> type[APIRoute]:
    """Build an ``APIRoute`` subclass that turns the given exception types into JSON error bodies.

    Each exception must carry ``status_code`` plus ``message`` (``AppError``) or ``detail``
    (``HTTPException``), and an optional ``error_code`` and ``headers`` (e.g. ``Retry-After``).
    A ``HTTPException`` is only mapped here when it carries an ``error_code``; plain ones keep the
    default handling.

    Args:
        exc_types: Exception classes to map.
        message_for: Optional override of the ``detail`` text (e.g. to force fixed messages); ``None`` keeps the default.
        scrub_validation_errors: When true, request-validation errors (422) are returned with only
            ``type``/``loc``/``msg`` per item, so rejected input (secrets) is never echoed back.

    Returns:
        The route class to pass as ``APIRouter(route_class=...)``.
    """

    class _AppErrorRoute(APIRoute):
        def get_route_handler(
            self,
        ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()

            async def mapped(request: Request) -> Response:
                try:
                    return await handler(request)
                except RequestValidationError as exc:
                    if not scrub_validation_errors:
                        raise
                    items = [
                        {
                            "type": e.get("type"),
                            "loc": list(e.get("loc", ())),
                            "msg": e.get("msg"),
                        }
                        for e in exc.errors()
                    ]
                    return JSONResponse(status_code=422, content={"detail": items})
                except exc_types as exc:
                    if isinstance(exc, HTTPException) and not getattr(
                        exc, "error_code", None
                    ):
                        raise
                    message = (
                        (message_for(exc) if message_for else None)
                        or getattr(exc, "message", None)
                        or getattr(exc, "detail", "")
                    )
                    return JSONResponse(
                        status_code=exc.status_code,  # type: ignore[attr-defined]
                        content={
                            "detail": message,
                            "error_code": getattr(exc, "error_code", None),
                        },
                        headers=getattr(exc, "headers", None),
                    )

            return mapped

    return _AppErrorRoute

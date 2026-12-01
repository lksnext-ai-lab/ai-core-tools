from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.database import get_db


class HealthResponse(BaseModel):
    status: str
    database: str
    version: str


health_router = APIRouter()


@health_router.get("/health", tags=["System"])
def get_health(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> HealthResponse:
    db.execute(select(1))
    return HealthResponse(
        status="healthy",
        database="connected",
        version=request.app.version,
    )

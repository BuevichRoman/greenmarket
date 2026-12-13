from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.orm import Session

from app.admin.admin_access import AdminAccess
from app.api.v1.admin import get_admin_identity
from app.api.v1.prilavok_access import Cursor, PageLimit, PrilavokRoute, RouteId, unauthenticated
from app.application.prilavok_access import (
    MAX_ID, MAX_TELEGRAM_ID, PrilavokAccess, PrilavokAccessError,
    PrilavokGrant, PrilavokMarket, PrilavokSeller,
)
from app.infrastructure.database import get_session

router = APIRouter(prefix="/api/v1/admin/prilavok", tags=["prilavok-admin"], route_class=PrilavokRoute)

TargetId = Annotated[int, Field(strict=True, ge=1, le=MAX_ID)]
TargetFilter = Annotated[int, Query(ge=1, le=MAX_ID)]


def get_prilavok_admin(admin: Annotated[AdminAccess | None, Depends(get_admin_identity)]) -> AdminAccess:
    if admin is None:
        raise unauthenticated()
    return admin


PrilavokAdmin = Annotated[AdminAccess, Depends(get_prilavok_admin)]
DbSession = Annotated[Session, Depends(get_session)]


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    telegram_user_id: Annotated[int, Field(strict=True, ge=1, le=MAX_TELEGRAM_ID)]
    username: Annotated[str, StringConstraints(pattern=r"^[!-?A-~]{1,32}$")] | None = None
    seller_id: TargetId | None = None
    market_id: TargetId | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.seller_id is None) == (self.market_id is None):
            raise ValueError("Укажите один из seller_id и market_id")
        return self


class GrantPage(BaseModel):
    items: list[PrilavokGrant]
    next_after: int | None


class SetSellerMarketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market_id: TargetId | None


class SellerMarketResponse(BaseModel):
    seller_id: int
    market_id: int | None


class MarketPage(BaseModel):
    items: list[PrilavokMarket]
    next_after: int | None


class SellerNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class SellerNameResponse(BaseModel):
    seller_id: int
    name: str


class RegisterMarketSellerRequest(SellerNameRequest):
    market_id: TargetId
    request_id: UUID4


@router.get("/markets", response_model=MarketPage)
def list_admin_markets(
    admin: PrilavokAdmin, session: DbSession, limit: PageLimit = 50, after_id: Cursor | None = None,
) -> MarketPage:
    rows = PrilavokAccess(session).list_admin_markets(admin, after_id=after_id or 0, limit=limit + 1)
    return MarketPage(items=rows[:limit], next_after=rows[limit - 1].market_id if len(rows) > limit else None)


@router.post("/sellers", response_model=PrilavokSeller)
def register_market_seller(
    payload: RegisterMarketSellerRequest, admin: PrilavokAdmin, session: DbSession,
) -> PrilavokSeller:
    seller = PrilavokAccess(session).register_market_seller(
        admin, market_id=payload.market_id, name=payload.name, request_id=str(payload.request_id),
    )
    session.commit()
    return seller


@router.patch("/sellers/{seller_id}", response_model=SellerNameResponse)
def rename_seller(
    seller_id: RouteId, payload: SellerNameRequest, admin: PrilavokAdmin, session: DbSession,
) -> SellerNameResponse:
    """Изменить имя продавца в «Прилавке» без изменения учётной записи платформы.

    Администратор рынка может переименовывать продавцов своих действующих рынков.
    """
    PrilavokAccess(session).rename_seller(admin, seller_id, payload.name)
    session.commit()
    return SellerNameResponse(seller_id=seller_id, name=payload.name)


@router.get("/access", response_model=GrantPage)
def list_grants(
    admin: PrilavokAdmin,
    session: DbSession,
    seller_id: TargetFilter | None = None,
    market_id: TargetFilter | None = None,
    active: bool | None = None,
    limit: PageLimit = 50,
    after_id: Cursor | None = None,
) -> GrantPage:
    if seller_id is not None and market_id is not None:
        raise PrilavokAccessError(422, "VALIDATION_ERROR", "Укажите только один фильтр seller_id или market_id")
    rows = PrilavokAccess(session).list_grants(
        admin, seller_id=seller_id, market_id=market_id, active=active, limit=limit + 1, after_id=after_id or 0,
    )
    return GrantPage(items=rows[:limit], next_after=rows[limit - 1].grant_id if len(rows) > limit else None)


@router.post("/access", response_model=PrilavokGrant, status_code=201, responses={200: {"model": PrilavokGrant}})
def create_grant(payload: GrantRequest, response: Response, admin: PrilavokAdmin, session: DbSession) -> PrilavokGrant:
    grant, created = PrilavokAccess(session).create_grant(
        admin, **payload.model_dump(), update_username="username" in payload.model_fields_set,
    )
    session.commit()
    if not created:
        response.status_code = 200
    return grant


@router.delete("/access/{grant_id}", status_code=204)
def revoke_grant(grant_id: RouteId, admin: PrilavokAdmin, session: DbSession) -> Response:
    PrilavokAccess(session).revoke_grant(admin, grant_id)
    session.commit()
    return Response(status_code=204)


@router.put("/sellers/{seller_id}/market", response_model=SellerMarketResponse)
def set_seller_market(
    seller_id: RouteId, payload: SetSellerMarketRequest, admin: PrilavokAdmin, session: DbSession,
) -> SellerMarketResponse:
    PrilavokAccess(session).set_seller_market(admin, seller_id, payload.market_id)
    session.commit()
    return SellerMarketResponse(seller_id=seller_id, market_id=payload.market_id)

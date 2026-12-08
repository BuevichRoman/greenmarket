import re
from dataclasses import asdict
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from app.application.prilavok_access import (
    MAX_ID,
    MAX_TELEGRAM_ID,
    PrilavokAccess,
    PrilavokAccessError,
    PrilavokMarket,
    PrilavokSeller,
)
from app.core.config import PrilavokCurrency, settings
from app.infrastructure.database import get_session

PageLimit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[int, Query(ge=1, le=MAX_ID)]
RouteId = Annotated[int, Path(ge=1, le=MAX_ID)]


class PrilavokRoute(APIRoute):
    def get_route_handler(self):
        dispatch = super().get_route_handler()

        async def handler(request: Request):
            require_prilavok_enabled()
            try:
                return await dispatch(request)
            except RequestValidationError as exc:
                raise PrilavokAccessError(422, "VALIDATION_ERROR", "Ошибка валидации запроса") from exc
            except (DBAPIError, PoolTimeout) as exc:
                raise PrilavokAccessError(503, "TEMPORARY_FAILURE", "Сервис временно недоступен") from exc

        return handler


router = APIRouter(prefix="/api/v1/prilavok", tags=["prilavok"], route_class=PrilavokRoute)


def require_prilavok_enabled() -> None:
    if not settings.prilavok_enabled:
        raise PrilavokAccessError(404, "PRILAVOK_DISABLED", "Пилот «Прилавок» выключен")


def unauthenticated() -> PrilavokAccessError:
    return PrilavokAccessError(401, "UNAUTHENTICATED", "Требуется действующий токен доступа")


def get_prilavok_actor(
    authorization: Annotated[str | None, Header()] = None,
    telegram_id: Annotated[str | None, Header(alias="X-Prilavok-Telegram-User-Id")] = None,
) -> int:
    require_prilavok_enabled()
    scheme, _, bearer = (authorization or "").partition(" ")
    configured = settings.prilavok_service_token.get_secret_value()
    if not configured or scheme.lower() != "bearer" or not compare_digest(
        bearer.strip().encode("utf-8"), configured.encode("utf-8"),
    ):
        raise unauthenticated()

    if telegram_id is None or re.fullmatch(r"[0-9]{1,16}", telegram_id) is None:
        raise unauthenticated()
    actor = int(telegram_id)
    if not 1 <= actor <= MAX_TELEGRAM_ID:
        raise unauthenticated()
    return actor


PrilavokActor = Annotated[int, Depends(get_prilavok_actor)]


def require_prilavok_seller(
    seller_id: RouteId,
    telegram_user_id: PrilavokActor,
    session: Annotated[Session, Depends(get_session)],
) -> PrilavokSeller:
    """PRL-04 dependency for reads and submissions, before any body is parsed.

    Declare only Request on a multipart endpoint and parse it inside the handler
    after this dependency has run. The same check applies before saved replays.
    """
    return PrilavokAccess(session).require_seller(telegram_user_id, seller_id)


class SellerItem(BaseModel):
    seller_id: int
    name: str
    market_id: int | None
    market_name: str | None
    currency: PrilavokCurrency | None
    market_address: str | None = None


class SellerPage(BaseModel):
    items: list[SellerItem]
    next_after: int | None


class MarketPage(BaseModel):
    items: list[PrilavokMarket]
    next_after: int | None


@router.get("/markets", response_model=MarketPage)
def list_markets(
    telegram_user_id: PrilavokActor,
    session: Annotated[Session, Depends(get_session)],
    limit: PageLimit = 50,
    after_id: Cursor | None = None,
) -> MarketPage:
    rows = PrilavokAccess(session).list_granted_markets(telegram_user_id, after_id=after_id or 0, limit=limit + 1)
    return MarketPage(
        items=rows[:limit],
        next_after=rows[limit - 1].market_id if len(rows) > limit else None,
    )


@router.get("/sellers", response_model=SellerPage, response_model_exclude_unset=True)
def list_sellers(
    telegram_user_id: PrilavokActor,
    session: Annotated[Session, Depends(get_session)],
    limit: PageLimit = 50,
    after_id: Cursor | None = None,
    include_market_address: bool = False,
) -> SellerPage:
    rows = PrilavokAccess(session).list_sellers(telegram_user_id, after_id=after_id or 0, limit=limit + 1)
    items = []
    for row in rows[:limit]:
        fields = asdict(row)
        if not include_market_address:
            fields.pop("market_address", None)
        items.append(SellerItem(**fields, currency=settings.prilavok_market_currencies.get(row.market_id)))
    return SellerPage(
        items=items,
        next_after=rows[limit - 1].seller_id if len(rows) > limit else None,
    )

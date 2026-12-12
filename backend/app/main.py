from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Message, Receive, Scope, Send
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.v1.admin import GlobalAdminRequired, router as admin_router
from app.api.v1.admin_catalog import router as admin_catalog_router
from app.api.v1.admin_markets import router as admin_markets_router
from app.api.v1.admin_moderation import router as admin_moderation_router
from app.api.v1.admin_prilavok import router as admin_prilavok_router
from app.api.v1.admin_profile import router as admin_profile_router
from app.api.v1.catalog import router as catalog_router
from app.api.v1.photos import router as photos_router
from app.api.v1.prilavok_access import router as prilavok_access_router
from app.api.v1.prilavok_catalog import router as prilavok_catalog_router
from app.api.v1.prilavok_manage import router as prilavok_manage_router
from app.api.v1.publications import router as publications_router
from app.api.v1.schemas import error_response
from app.api.v1.seller import router as seller_router
from app.api.v1.stock_operations import router as stock_operations_router
from app.application.prilavok_access import PrilavokAccessError
from app.core.deployed_commit import read_deployed_commit
from app.infrastructure.database import get_session


class OpenAPIDelivery(GZipMiddleware):
    """Stream the schema through nginx even when the client requests identity encoding."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != scope["app"].openapi_url:
            await self.app(scope, receive, send)
            return

        async def send_schema(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Accel-Buffering"] = "no"
            await send(message)

        await super().__call__(scope, receive, send_schema)


app = FastAPI(
    title="GreenMarket Backend",
    version="1.0.0",
)
app.add_middleware(OpenAPIDelivery, compresslevel=5)
app.add_middleware(
    CORSMiddleware,
    # Фронтендов у продукта несколько и они множатся: Customer UI Андрея
    # (green-market-nine), сборка заместителя (basket-ef9u, 11.08.2026),
    # green-market-fiqs и green-market-stage1 (17.08.2026). Поэтому проекты
    # green-market-* разрешены целиком, а не перечислением: каждый новый
    # Vercel-проект фронта иначе упирается в CORS и требует правки бэкенда.
    # Суффикс `-[a-z0-9-]+` покрывает и preview-развёртывания Vercel, которые
    # получают собственный поддомен на каждый коммит.
    allow_origin_regex=r"^https://(green-market|basket-ef9u)(-[a-z0-9-]+)?\.vercel\.app$",
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(publications_router)
app.include_router(catalog_router)
app.include_router(seller_router)
app.include_router(stock_operations_router)
app.include_router(photos_router)
app.include_router(admin_router)
app.include_router(admin_catalog_router)
app.include_router(admin_markets_router)
app.include_router(admin_moderation_router)
app.include_router(admin_profile_router)
app.include_router(prilavok_access_router)
app.include_router(prilavok_catalog_router)
app.include_router(prilavok_manage_router)
app.include_router(admin_prilavok_router)


@app.exception_handler(GlobalAdminRequired)
async def global_admin_required_handler(request, exc: GlobalAdminRequired):
    return error_response(403, "ADMIN_ACCESS_DENIED", "Требуются полномочия администратора GreenMarket")


@app.exception_handler(PrilavokAccessError)
async def prilavok_access_error_handler(request, exc: PrilavokAccessError):
    error = {"code": exc.code, "message": str(exc)}
    if exc.items:
        error["items"] = exc.items
    return JSONResponse(status_code=exc.status, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Ошибка валидации запроса",
                "details": [str(e) for e in exc.errors()],
            }
        },
    )


@app.get("/health")
def health(session: Session = Depends(get_session)):
    # `commit` присутствует всегда, в том числе как null: проверка расхождения
    # снаружи должна отличать «прод не знает своей версии» от «прод не ответил».
    commit = read_deployed_commit()
    try:
        session.execute(text("SELECT 1"))
    except OperationalError as exc:
        detail = str(exc.orig) if exc.orig else str(exc)
        return {"status": "DOWN", "database": detail, "commit": commit}
    return {"status": "UP", "database": "UP", "commit": commit}

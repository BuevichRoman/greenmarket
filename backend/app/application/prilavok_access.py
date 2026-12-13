from dataclasses import dataclass

from sqlalchemy import Boolean, bindparam, text
from sqlalchemy.orm import Session

from app.admin.admin_access import AdminAccess

MAX_ID = 2**53 - 1
MAX_TELEGRAM_ID = 2**52 - 1
FIRST_MARKET_SELLER_ID = 2**52


class PrilavokAccessError(Exception):
    def __init__(
        self, status: int, code: str, message: str, *,
        items: list[dict[str, str]] | None = None, headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.items = items
        self.headers = headers


def access_denied() -> PrilavokAccessError:
    return PrilavokAccessError(403, "ACCESS_DENIED", "Нет доступа к этой операции")


def not_found() -> PrilavokAccessError:
    return PrilavokAccessError(404, "NOT_FOUND", "Запись не найдена")


@dataclass(frozen=True)
class PrilavokSeller:
    seller_id: int
    name: str
    market_id: int | None
    market_name: str | None
    market_address: str | None = None


@dataclass(frozen=True)
class PrilavokMarket:
    market_id: int
    market_name: str
    market_address: str


@dataclass(frozen=True)
class PrilavokGrant:
    grant_id: int
    telegram_user_id: int
    username: str | None
    seller_id: int | None
    market_id: int | None
    active: bool


# Both listing and returning a specific seller use the same permission predicate.
# Direct grants rely on participation. Only operator access depends on an active market.
_VISIBLE_SELLERS = """
    SELECT p.seller_id, COALESCE(d.name, v.name, u.name) AS name,
           p.market_id, m.name AS market_name, m.address AS market_address
    FROM PrilavokSellerMarket p
    LEFT JOIN PrilavokSellerDisplayName d ON d.seller_id = p.seller_id
    LEFT JOIN PrilavokMarketSeller v ON v.seller_id = p.market_seller_id
    LEFT JOIN Seller s ON s.id = p.seller_id AND p.market_seller_id IS NULL
    LEFT JOIN users u ON u.id_user = s.user_id
    LEFT JOIN Market m ON m.id = p.market_id
    WHERE (v.seller_id IS NOT NULL OR s.is_active = TRUE) AND EXISTS (
        SELECT 1 FROM PrilavokGrant g
        WHERE g.telegram_user_id = :telegram_user_id AND g.revoked_at IS NULL
          AND (g.seller_id = p.seller_id OR (m.is_active = TRUE AND g.market_id = p.market_id))
        {grant_lock}
    )
"""

_GRANT_COLUMNS = """
    g.id AS grant_id, g.telegram_user_id, g.username, g.seller_id, g.market_id,
    g.revoked_at IS NULL AS active
"""

# The same scope is applied to lists and to writes. The locking query on writes
# reads current seller/market state even when authentication already used the session.
_DELEGATED_SELLERS = """
    SELECT p.seller_id
    FROM PrilavokSellerMarket p
    LEFT JOIN Seller s ON s.id = p.seller_id AND p.market_seller_id IS NULL
    JOIN Market m ON m.id = p.market_id
    JOIN PrilavokMarketAdminMarket a ON a.market_id = m.id
    WHERE (p.market_seller_id IS NOT NULL OR s.is_active = TRUE)
      AND m.is_active = TRUE AND a.admin_id = :admin_id
"""


_ADMIN_MARKETS = """
    SELECT m.id AS market_id, m.name AS market_name, m.address AS market_address
    FROM Market m
    WHERE m.is_active = TRUE
      AND (:is_market_admin = FALSE OR EXISTS (
          SELECT 1 FROM PrilavokMarketAdminMarket a
          WHERE a.market_id = m.id AND a.admin_id = :admin_id
          {scope_lock}
      ))
"""


class PrilavokAccess:
    def __init__(self, session: Session):
        self.session = session

    def list_granted_markets(self, telegram_user_id: int, *, after_id: int, limit: int) -> list[PrilavokMarket]:
        rows = self.session.execute(text("""
            SELECT m.id AS market_id, m.name AS market_name, m.address AS market_address
            FROM Market m
            WHERE m.is_active = TRUE AND m.id > :after_id AND EXISTS (
                SELECT 1 FROM PrilavokGrant g
                WHERE g.telegram_user_id = :telegram_user_id AND g.market_id = m.id AND g.revoked_at IS NULL
            )
            ORDER BY m.id LIMIT :limit
        """), {"telegram_user_id": telegram_user_id, "after_id": after_id, "limit": limit}).mappings()
        return [PrilavokMarket(**row) for row in rows]

    def list_admin_markets(self, admin: AdminAccess, *, after_id: int, limit: int) -> list[PrilavokMarket]:
        self._lock_admin(admin)
        statement = _ADMIN_MARKETS.format(scope_lock="") + " AND m.id > :after_id ORDER BY m.id LIMIT :limit"
        rows = self.session.execute(text(statement), {
            "admin_id": admin.admin_id, "is_market_admin": admin.is_prilavok_market_admin,
            "after_id": after_id, "limit": limit,
        }).mappings()
        return [PrilavokMarket(**row) for row in rows]

    def register_market_seller(
        self, admin: AdminAccess, *, market_id: int, name: str, request_id: str,
    ) -> PrilavokSeller:
        self._lock_admin(admin)
        statement = _ADMIN_MARKETS.format(scope_lock="FOR SHARE") + " AND m.id = :market_id FOR SHARE"
        market = self.session.execute(text(statement), {
            "admin_id": admin.admin_id, "is_market_admin": admin.is_prilavok_market_admin, "market_id": market_id,
        }).mappings().one_or_none()
        if market is None:
            raise access_denied()
        seller_id = self.session.execute(text("""
            INSERT INTO PrilavokMarketSeller (name, admin_id, request_id)
            VALUES (:name, :admin_id, :request_id)
            ON DUPLICATE KEY UPDATE seller_id = LAST_INSERT_ID(seller_id)
        """), {"admin_id": admin.admin_id, "name": name, "request_id": request_id}).lastrowid
        if not FIRST_MARKET_SELLER_ID <= seller_id <= MAX_ID:
            raise PrilavokAccessError(503, "TEMPORARY_FAILURE", "Закончились ID продавцов рынка")
        self.session.execute(text("""
            INSERT INTO PrilavokSellerMarket (seller_id, market_seller_id, market_id, confirmed_by, confirmed_at)
            VALUES (:seller_id, :seller_id, :market_id, :admin_id, UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE seller_id = PrilavokSellerMarket.seller_id
        """), {"seller_id": seller_id, "market_id": market_id, "admin_id": admin.admin_id})
        previous = self.session.execute(text("""
            SELECT p.market_id, v.name
            FROM PrilavokSellerMarket p JOIN PrilavokMarketSeller v ON v.seller_id = p.market_seller_id
            WHERE p.seller_id = :seller_id FOR SHARE
        """), {"seller_id": seller_id}).one()
        if previous != (market_id, name):
            raise PrilavokAccessError(409, "REQUEST_CONFLICT", "Эта регистрация уже сохранена с другими данными")
        return PrilavokSeller(seller_id=seller_id, name=name, **market)

    def rename_seller(self, admin: AdminAccess, seller_id: int, name: str) -> None:
        self._lock_admin(admin)
        if admin.is_prilavok_market_admin:
            self._require_delegated_seller(admin.admin_id, seller_id)
        elif self.session.execute(text("""
            SELECT seller_id FROM PrilavokSellerMarket WHERE seller_id = :id FOR UPDATE
        """), {"id": seller_id}).scalar_one_or_none() is None:
            raise not_found()

        self.session.execute(text("""
            INSERT INTO PrilavokSellerDisplayName (seller_id, name, updated_by, updated_at)
            VALUES (:seller_id, :name, :admin_id, UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE name = :name, updated_by = :admin_id, updated_at = UTC_TIMESTAMP(6)
        """), {"seller_id": seller_id, "name": name, "admin_id": admin.admin_id})

    def list_sellers(self, telegram_user_id: int, *, after_id: int, limit: int) -> list[PrilavokSeller]:
        rows = self.session.execute(text(_VISIBLE_SELLERS.format(grant_lock="") + """
            AND p.seller_id > :after_id ORDER BY p.seller_id LIMIT :limit
        """), {"telegram_user_id": telegram_user_id, "after_id": after_id, "limit": limit}).mappings()
        return [PrilavokSeller(**row) for row in rows]

    def require_seller(self, telegram_user_id: int, seller_id: int, *, lock: bool = False) -> PrilavokSeller:
        # A locking clause on the outer query alone does not lock a grant
        # read by the subquery. Use both after external I/O, just before commit.
        statement = _VISIBLE_SELLERS.format(grant_lock="FOR SHARE NOWAIT" if lock else "")
        statement += " AND p.seller_id = :seller_id"
        if lock:
            statement += " FOR SHARE OF s, p, m NOWAIT"
        row = self.session.execute(text(statement), {
            "telegram_user_id": telegram_user_id, "seller_id": seller_id,
        }).mappings().one_or_none()
        if row is None:
            raise access_denied()
        return PrilavokSeller(**row)

    def list_grants(
        self, admin: AdminAccess, *, seller_id: int | None, market_id: int | None,
        active: bool | None, after_id: int, limit: int,
    ) -> list[PrilavokGrant]:
        query = f"""
            SELECT {_GRANT_COLUMNS}
            FROM PrilavokGrant g
            WHERE g.id > :after_id
              AND (:seller_id IS NULL OR g.seller_id = :seller_id)
              AND (:market_id IS NULL OR g.market_id = :market_id)
              AND (:active IS NULL OR (g.revoked_at IS NULL) = :active)
        """
        if admin.is_prilavok_market_admin:
            query += f" AND g.seller_id IN ({_DELEGATED_SELLERS})"
        statement = text(query + " ORDER BY g.id LIMIT :limit").columns(active=Boolean)
        rows = self.session.execute(statement, {
            "after_id": after_id, "limit": limit, "seller_id": seller_id, "market_id": market_id,
            "active": active, "admin_id": admin.admin_id,
        }).mappings()
        return [PrilavokGrant(**row) for row in rows]

    def create_grant(
        self, admin: AdminAccess, *, telegram_user_id: int, seller_id: int | None,
        market_id: int | None, username: str | None, update_username: bool,
    ) -> tuple[PrilavokGrant, bool]:
        self._lock_admin(admin)
        if admin.is_prilavok_market_admin:
            self._require_delegated_seller(admin.admin_id, seller_id)

        # Lock the target before looking up the grant so two issuers cannot
        # both create or reactivate it. The unique keys also protect the table.
        if seller_id is not None:
            if seller_id < FIRST_MARKET_SELLER_ID:
                self._lock_seller(seller_id)
            participating = self.session.execute(text("""
                SELECT seller_id FROM PrilavokSellerMarket WHERE seller_id = :id FOR UPDATE
            """), {"id": seller_id}).scalar_one_or_none()
            if participating is None:
                if seller_id >= FIRST_MARKET_SELLER_ID:
                    raise not_found()
                raise PrilavokAccessError(422, "VALIDATION_ERROR", "Подтвердите участие продавца в пилоте")
        else:
            self._lock_market(market_id)

        params = {
            "telegram_user_id": telegram_user_id, "seller_id": seller_id, "market_id": market_id,
            "username": username,
        }
        existing = self.session.execute(text(f"""
            SELECT {_GRANT_COLUMNS} FROM PrilavokGrant g
            WHERE g.telegram_user_id = :telegram_user_id
              AND g.seller_id <=> :seller_id AND g.market_id <=> :market_id
            FOR UPDATE
        """), params).mappings().one_or_none()
        if existing is None:
            grant_id = self.session.execute(text("""
                INSERT INTO PrilavokGrant (telegram_user_id, seller_id, market_id, username)
                VALUES (:telegram_user_id, :seller_id, :market_id, :username)
            """), params).lastrowid
            self._audit(grant_id, admin.admin_id, "grant")
            return PrilavokGrant(grant_id=grant_id, **params, active=True), True

        grant_id = existing["grant_id"]
        if not update_username:
            params["username"] = existing["username"]
        if not existing["active"] or params["username"] != existing["username"]:
            self.session.execute(text("""
                UPDATE PrilavokGrant SET revoked_at = NULL, username = :username WHERE id = :id
            """), {"id": grant_id, "username": params["username"]})
            self._audit(grant_id, admin.admin_id, "rename" if existing["active"] else "reactivate")
        return PrilavokGrant(grant_id=grant_id, **params, active=True), False

    def revoke_grant(self, admin: AdminAccess, grant_id: int) -> None:
        self._lock_admin(admin)
        if admin.is_prilavok_market_admin:
            target = self.session.execute(text("""
                SELECT seller_id FROM PrilavokGrant WHERE id = :id
            """), {"id": grant_id}).scalar_one_or_none()
            self._require_delegated_seller(admin.admin_id, target)

        revoked = self.session.execute(text("""
            SELECT revoked_at IS NOT NULL FROM PrilavokGrant WHERE id = :id FOR UPDATE
        """), {"id": grant_id}).scalar_one_or_none()
        if revoked is None:
            raise not_found()
        if not revoked:
            self.session.execute(text("""
                UPDATE PrilavokGrant SET revoked_at = UTC_TIMESTAMP(6) WHERE id = :id
            """), {"id": grant_id})
            self._audit(grant_id, admin.admin_id, "revoke")

    def set_seller_market(self, admin: AdminAccess, seller_id: int, market_id: int | None) -> None:
        self._lock_admin(admin)
        if admin.is_prilavok_market_admin:
            raise access_denied()
        self._lock_seller(seller_id)
        if market_id is not None:
            self._lock_market(market_id)
        self.session.execute(text("""
            INSERT INTO PrilavokSellerMarket (seller_id, platform_seller_id, market_id, confirmed_by, confirmed_at)
            VALUES (:seller_id, :seller_id, :market_id, :admin_id, UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE
                platform_seller_id = :seller_id, market_id = :market_id,
                confirmed_by = :admin_id, confirmed_at = UTC_TIMESTAMP(6)
        """), {"seller_id": seller_id, "market_id": market_id, "admin_id": admin.admin_id})

    def _lock_admin(self, admin: AdminAccess) -> None:
        row = self.session.execute(text("""
            SELECT is_active, is_prilavok_market_admin FROM Administrator WHERE id = :id FOR SHARE
        """), {"id": admin.admin_id}).one_or_none()
        if row is None or not row.is_active or bool(row.is_prilavok_market_admin) != admin.is_prilavok_market_admin:
            raise access_denied()

    def _require_delegated_seller(self, admin_id: int, seller_id: int | None) -> None:
        if seller_id is None or self.session.execute(text(_DELEGATED_SELLERS + """
            AND p.seller_id = :seller_id FOR UPDATE OF s, p, m
        """), {"admin_id": admin_id, "seller_id": seller_id}).scalar_one_or_none() is None:
            raise access_denied()

    def _lock_seller(self, seller_id: int) -> None:
        if self.session.execute(text("""
            SELECT id FROM Seller WHERE id = :id FOR UPDATE
        """), {"id": seller_id}).scalar_one_or_none() is None:
            raise not_found()

    def _lock_market(self, market_id: int | None) -> None:
        if self.session.execute(text("""
            SELECT id FROM Market WHERE id = :id FOR UPDATE
        """), {"id": market_id}).scalar_one_or_none() is None:
            raise not_found()

    def _audit(self, grant_id: int, admin_id: int, operation: str) -> None:
        self.session.execute(text("""
            INSERT INTO PrilavokGrantAudit (grant_id, admin_id, operation, created_at)
            VALUES (:grant_id, :admin_id, :operation, UTC_TIMESTAMP(6))
        """), {"grant_id": grant_id, "admin_id": admin_id, "operation": operation})


def replace_market_admin_markets(session: Session, admin_id: int, market_ids: list[int]) -> None:
    if session.execute(text("""
        SELECT id FROM Administrator WHERE id = :id FOR UPDATE
    """), {"id": admin_id}).scalar_one_or_none() is None:
        raise not_found()

    markets = sorted(set(market_ids))
    if markets:
        select_markets = text("SELECT id FROM Market WHERE id IN :ids FOR SHARE").bindparams(
            bindparam("ids", expanding=True)
        )
        if sorted(session.scalars(select_markets, {"ids": markets}).all()) != markets:
            raise not_found()

    session.execute(text("""
        UPDATE Administrator SET is_prilavok_market_admin = TRUE WHERE id = :id
    """), {"id": admin_id})
    session.execute(text("DELETE FROM PrilavokMarketAdminMarket WHERE admin_id = :id"), {"id": admin_id})
    if markets:
        session.execute(text("""
            INSERT INTO PrilavokMarketAdminMarket (admin_id, market_id) VALUES (:admin_id, :market_id)
        """), [{"admin_id": admin_id, "market_id": market_id} for market_id in markets])

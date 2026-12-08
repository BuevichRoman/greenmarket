from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.models import Product, ProductGroup
from app.infrastructure.prilavok_models import (
    PrilavokCatalogOperation,
    PrilavokCatalogState,
    PrilavokOffer,
    PrilavokSubmission,
)


@dataclass(frozen=True)
class PrilavokOfferInput:
    """Validated offer fields in manifest order, with the private photo key if any."""

    draft_item_id: str
    name: str
    product_id: int | None = None
    price: Decimal | None = None
    currency: str | None = None
    stock: Decimal | None = None
    unit: str | None = None
    variety: str | None = None
    category_label: str | None = None
    photo_key: str | None = None


class PrilavokCatalogRepository:
    """The caller owns commits, rollbacks and the lifetime of row locks."""

    def __init__(self, session: Session):
        self.session = session

    def list_offers(
        self, seller_id: int, *, after_id: int | None = None, limit: int = 50
    ) -> list[PrilavokOffer]:
        page = self._working_offer_page(select(PrilavokOffer), seller_id, after_id, limit)
        return list(self.session.scalars(page))

    def list_managed_offers(
        self, seller_id: int, *, after_id: int | None, limit: int,
    ) -> list[tuple[PrilavokOffer, datetime]]:
        query = select(PrilavokOffer, PrilavokSubmission.saved_at).join(PrilavokSubmission)
        page = self._working_offer_page(query, seller_id, after_id, limit)
        return [(offer, created_at) for offer, created_at in self.session.execute(page)]

    @staticmethod
    def _working_offer_page(query, seller_id: int, after_id: int | None, limit: int):
        return (
            query.where(PrilavokOffer.seller_id == seller_id, PrilavokOffer.archived_at.is_(None),
                        PrilavokOffer.offer_id > (after_id or 0))
            .order_by(PrilavokOffer.offer_id).limit(limit)
        )

    def lock_offer(self, seller_id: int, offer_id: int) -> PrilavokOffer | None:
        query = (
            select(PrilavokOffer)
            .where(PrilavokOffer.seller_id == seller_id, PrilavokOffer.offer_id == offer_id,
                   PrilavokOffer.archived_at.is_(None))
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )
        return self.session.scalar(query)

    def offer_created_at(self, offer: PrilavokOffer) -> datetime:
        return self.session.execute(
            select(PrilavokSubmission.saved_at).where(PrilavokSubmission.id == offer.submission_id)
        ).scalar_one()

    def catalog_state(self, seller_id: int, *, lock: bool = False) -> PrilavokCatalogState | None:
        query = select(PrilavokCatalogState).where(PrilavokCatalogState.seller_id == seller_id)
        if lock:
            query = query.with_for_update(nowait=True).execution_options(populate_existing=True)
        return self.session.scalar(query)

    def get_operation(self, seller_id: int, key: str) -> PrilavokCatalogOperation | None:
        # Call after locking the seller's participation row in a fresh
        # transaction. A gap lock here would block inserts for other sellers.
        statement = select(PrilavokCatalogOperation).where(
            PrilavokCatalogOperation.seller_id == seller_id,
            PrilavokCatalogOperation.idempotency_key == key,
        )
        return self.session.scalar(statement)

    def list_operations(self, seller_id: int, offer_id: int | None) -> list[PrilavokCatalogOperation]:
        statement = select(PrilavokCatalogOperation).where(
            PrilavokCatalogOperation.seller_id == seller_id, func.json_length(PrilavokCatalogOperation.events) > 0,
        )
        if offer_id is not None:
            statement = statement.where(PrilavokCatalogOperation.offer_id == offer_id)
        return list(self.session.scalars(statement.order_by(PrilavokCatalogOperation.id.desc()).limit(100)))

    def suggest_products(self, search: str, limit: int) -> list[tuple[Product, ProductGroup]]:
        name = Product.name.collate("utf8mb4_0900_ai_ci")
        literal = search.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        query = (
            select(Product, ProductGroup)
            .join(ProductGroup)
            .where(Product.is_active.is_(True), ProductGroup.is_active.is_(True), name.like(f"%{literal}%", escape="!"))
            .order_by(name, Product.id)
            .limit(limit)
        )
        return [(product, group) for product, group in self.session.execute(query)]

    def active_product_ids(self, product_ids: set[int], *, lock: bool = False) -> set[int]:
        if not product_ids:
            return set()
        query = (
            select(Product.id)
            .join(ProductGroup)
            .where(Product.id.in_(product_ids), Product.is_active.is_(True), ProductGroup.is_active.is_(True))
        )
        if lock:
            query = query.suffix_with("FOR SHARE NOWAIT", dialect="mysql")
        return set(self.session.scalars(query))

    def get_submission(self, seller_id: int, submission_id: str) -> PrilavokSubmission | None:
        return self.session.scalar(_submission_query(seller_id, submission_id))

    def reserve_submission(
        self, *, seller_id: int, submission_id: str, telegram_user_id: int, fingerprint: str
    ) -> PrilavokSubmission:
        """Insert a pending row. On duplicate key, roll back and read the winner.

        Commit this reservation before uploading objects. A duplicate never
        overwrites the original fingerprint or Telegram sender ID.
        """
        submission = PrilavokSubmission(
            seller_id=seller_id,
            submission_id=submission_id,
            telegram_user_id=telegram_user_id,
            fingerprint=fingerprint,
        )
        self.session.add(submission)
        self.session.flush()
        return submission

    @contextmanager
    def short_lock_wait(self):
        """Bound DML waits on both unique and foreign keys without changing pooled defaults."""
        connection = self.session.connection()
        previous = connection.exec_driver_sql("SELECT @@SESSION.innodb_lock_wait_timeout").scalar_one()
        connection.exec_driver_sql("SET SESSION innodb_lock_wait_timeout = 2")
        try:
            with self.session.begin_nested():
                yield
        finally:
            if not connection.invalidated:
                connection.exec_driver_sql("SET SESSION innodb_lock_wait_timeout = %s", (previous,))

    def lock_submission(self, seller_id: int, submission_id: str) -> PrilavokSubmission | None:
        """Lock and refresh the row. MySQL error 3572 signals contention."""
        query = (
            _submission_query(seller_id, submission_id)
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )
        return self.session.scalar(query)

    def record_attempt(self, submission: PrilavokSubmission) -> None:
        """Update a locked pending row. Commit separately to retain failed attempts."""
        submission.last_attempt_at = datetime.now(UTC).replace(tzinfo=None)
        self.session.flush()

    def save_offers(
        self, submission: PrilavokSubmission, items: Sequence[PrilavokOfferInput]
    ) -> list[PrilavokOffer]:
        """Write the full batch and saved state in the transaction holding the row lock."""
        if submission.status != "pending":
            raise ValueError("Only a pending submission can be saved")
        if not items:
            raise ValueError("A submission must contain at least one offer")
        offers = [
            PrilavokOffer(submission_id=submission.id, seller_id=submission.seller_id, **asdict(item))
            for item in items
        ]
        self.session.add_all(offers)
        submission.status = "saved"
        submission.saved_at = datetime.now(UTC).replace(tzinfo=None)
        self.session.flush()
        return offers

    def list_submission_offers(self, seller_id: int, submission_id: str) -> list[PrilavokOffer]:
        """Read the batch in manifest order for replay. MySQL error 3572 signals contention."""
        # A nonlocking read can still see the earlier pending snapshot under
        # REPEATABLE READ, even after lock_submission saw a concurrent commit.
        query = (
            select(PrilavokOffer)
            .join(PrilavokSubmission)
            .where(
                PrilavokOffer.seller_id == seller_id,
                PrilavokSubmission.submission_id == submission_id,
                PrilavokSubmission.status == "saved",
            )
            .order_by(PrilavokOffer.offer_id)
            .suffix_with("FOR SHARE NOWAIT", dialect="mysql")
        )
        return list(self.session.scalars(query))


def _submission_query(seller_id: int, submission_id: str):
    return select(PrilavokSubmission).where(
        PrilavokSubmission.seller_id == seller_id,
        PrilavokSubmission.submission_id == submission_id,
    )

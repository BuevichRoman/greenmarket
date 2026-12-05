from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infrastructure.prilavok_models import PrilavokOffer, PrilavokSubmission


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
        offers = select(PrilavokOffer).where(PrilavokOffer.seller_id == seller_id)
        if after_id is not None:
            offers = offers.where(PrilavokOffer.offer_id > after_id)
        return list(self.session.scalars(offers.order_by(PrilavokOffer.offer_id).limit(limit)))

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

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from time import monotonic

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.application.prilavok_access import PrilavokAccess, PrilavokAccessError
from app.infrastructure.repositories.prilavok_catalog_repository import (
    PrilavokCatalogRepository,
    PrilavokOfferInput,
)
from app.platform.photo_storage import PrilavokPhotoStorage


@dataclass(frozen=True)
class SubmissionPhoto:
    data: bytes
    content_type: str
    sha256: str


@dataclass(frozen=True)
class SubmissionItem:
    offer: PrilavokOfferInput
    photo: SubmissionPhoto | None


@dataclass(frozen=True)
class SavedSubmission:
    created: bool
    items: list[tuple[str, int]]


def submission_fingerprint(seller_id: int, items: Sequence[SubmissionItem]) -> str:
    normalized = []
    for item in items:
        fields = asdict(item.offer)
        del fields["photo_key"]
        for field in ("price", "stock"):
            if fields[field] is not None:
                fields[field] = format(fields[field], "f")
        fields["photo"] = (
            {"content_type": item.photo.content_type, "sha256": item.photo.sha256} if item.photo else None
        )
        normalized.append(fields)
    document = {"seller_id": seller_id, "items": normalized}
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def invalid_submission(items: list[dict[str, str]] | None = None) -> PrilavokAccessError:
    return PrilavokAccessError(422, "VALIDATION_ERROR", "Исправьте поля черновика", items=items)


def temporary_failure() -> PrilavokAccessError:
    return PrilavokAccessError(503, "TEMPORARY_FAILURE", "Сервис временно недоступен")


def in_progress() -> PrilavokAccessError:
    return PrilavokAccessError(
        503, "SUBMISSION_IN_PROGRESS", "Отправка уже обрабатывается", headers={"Retry-After": "2"},
    )


def conflict() -> PrilavokAccessError:
    return PrilavokAccessError(409, "SUBMISSION_CONFLICT", "UUID уже используется другой отправкой")


def check_budget(deadline: float, *, reserve: float = 0) -> None:
    if deadline - monotonic() <= reserve:
        raise temporary_failure()


def ensure_private_photos(
    storage: PrilavokPhotoStorage, photos: Sequence[tuple[str, SubmissionPhoto]],
    deadline: float, *, reserve: float = 0,
) -> None:
    operation_budget = storage.connect_timeout + storage.read_timeout + reserve

    def matches(entry: tuple[str, SubmissionPhoto]) -> bool:
        key, photo = entry
        check_budget(deadline, reserve=operation_budget)
        return storage.matches(key, content_type=photo.content_type, size=len(photo.data), sha256=photo.sha256)

    # Recheck stable objects in bounded parallel batches so a large retry
    # reaches missing photos within the request budget.
    with ThreadPoolExecutor(max_workers=storage.verification_workers) as checks:
        reusable = list(checks.map(matches, photos))
    for (key, photo), is_reusable in zip(photos, reusable, strict=True):
        if not is_reusable:
            check_budget(deadline, reserve=operation_budget)
            storage.put(key, photo.data, content_type=photo.content_type, sha256=photo.sha256)


def mysql_error(exc: DBAPIError) -> int | None:
    return exc.orig.args[0] if exc.orig.args else None


class PrilavokSubmissionService:
    def __init__(self, session: Session, storage: Callable[[], PrilavokPhotoStorage]):
        self.session = session
        self.catalog = PrilavokCatalogRepository(session)
        self.storage = storage

    def save(
        self, seller_id: int, submission_id: str, actor: int,
        items: Sequence[SubmissionItem], deadline: float,
    ) -> SavedSubmission:
        fingerprint = submission_fingerprint(seller_id, items)
        try:
            # Refresh the access check after reading the body, even for an idempotent retry.
            check_budget(deadline)
            PrilavokAccess(self.session).require_seller(actor, seller_id)
            existing = self.catalog.get_submission(seller_id, submission_id)
            if existing is None:
                self._validate_products(items)
                check_budget(deadline, reserve=2)
                self._reserve(seller_id, submission_id, actor, fingerprint)
            elif existing.fingerprint != fingerprint:
                raise conflict()
            return self._finish(seller_id, submission_id, fingerprint, items, deadline)
        except DBAPIError as exc:
            raise temporary_failure() from exc
        finally:
            # Saved results are already committed. Release any remaining read or failed transaction.
            self.session.rollback()

    def _reserve(self, seller_id: int, submission_id: str, actor: int, fingerprint: str) -> None:
        try:
            with self.catalog.short_lock_wait():
                self.catalog.reserve_submission(
                    seller_id=seller_id, submission_id=submission_id, telegram_user_id=actor, fingerprint=fingerprint,
                )
            self.session.commit()
        except IntegrityError as exc:
            if mysql_error(exc) != 1062:
                raise
            self.session.rollback()
        except DBAPIError as exc:
            if mysql_error(exc) == 1205:
                raise in_progress() from exc
            raise

    def _finish(
        self, seller_id: int, submission_id: str, fingerprint: str,
        items: Sequence[SubmissionItem], deadline: float,
    ) -> SavedSubmission:
        check_budget(deadline)
        try:
            submission = self.catalog.lock_submission(seller_id, submission_id)
        except DBAPIError as exc:
            if mysql_error(exc) in (1205, 3572):
                raise in_progress() from exc
            raise
        if submission is None:
            raise temporary_failure()
        if submission.fingerprint != fingerprint:
            raise conflict()
        if submission.status == "saved":
            offers = self.catalog.list_submission_offers(seller_id, submission_id)
            check_budget(deadline)
            return SavedSubmission(False, [(offer.draft_item_id, offer.offer_id) for offer in offers])

        self._validate_products(items)
        self.catalog.record_attempt(submission)
        try:
            offers_input = self._prepare_photos(seller_id, submission_id, items, deadline)
            # Recheck mutable references under short shared locks before inserting rows.
            self._validate_products(items, lock=True)
            check_budget(deadline, reserve=2)
        except PrilavokAccessError:
            # The only database write in this transaction is last_attempt_at.
            self.session.commit()
            raise

        with self.catalog.short_lock_wait():
            state = self.catalog.catalog_state(seller_id, lock=True)
            if state is None:
                raise temporary_failure()
            offers = self.catalog.save_offers(submission, offers_input)
            state.catalog_version += 1
            result = SavedSubmission(True, [(offer.draft_item_id, offer.offer_id) for offer in offers])
        check_budget(deadline)
        self.session.commit()
        return result

    def _validate_products(self, items: Sequence[SubmissionItem], *, lock: bool = False) -> None:
        product_ids = {item.offer.product_id for item in items if item.offer.product_id is not None}
        unavailable = product_ids - self.catalog.active_product_ids(product_ids, lock=lock)
        if unavailable:
            raise invalid_submission([
                {"draft_item_id": item.offer.draft_item_id, "field": "product_id", "code": "PRODUCT_UNAVAILABLE"}
                for item in items if item.offer.product_id in unavailable
            ])

    def _prepare_photos(
        self, seller_id: int, submission_id: str, items: Sequence[SubmissionItem], deadline: float,
    ) -> list[PrilavokOfferInput]:
        if not any(item.photo for item in items):
            return [item.offer for item in items]
        try:
            check_budget(deadline)
            storage = self.storage()
            offers = []
            photos = []
            for item in items:
                if item.photo is None:
                    offers.append(item.offer)
                    continue
                photo = item.photo
                key = storage.key(seller_id, submission_id, item.offer.draft_item_id, photo.content_type)
                photos.append((key, photo))
                offers.append(replace(item.offer, photo_key=key))

            ensure_private_photos(storage, photos, deadline)
            return offers
        except (BotoCoreError, ClientError, ValueError) as exc:
            raise temporary_failure() from exc

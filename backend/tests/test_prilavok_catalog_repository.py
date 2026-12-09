import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.infrastructure.database import SessionLocal
from app.infrastructure.repositories.catalog_publication_repository import CatalogPublicationRepository
from app.infrastructure.repositories.prilavok_catalog_repository import (
    PrilavokCatalogRepository,
    PrilavokOfferInput,
)
from app.infrastructure.repositories.product_group_repository import ProductGroupRepository
from app.infrastructure.repositories.product_repository import ProductRepository
from app.infrastructure.repositories.seller_product_photo_repository import SellerProductPhotoRepository
from app.infrastructure.repositories.seller_product_repository import SellerProductRepository
from app.mapping.publication_model import PublicationMetadata, PublicationModel, PublicationProduct
from app.platform.photo_gateway import PhotoGateway
from app.platform.seller_gateway import SellerGateway
from app.publication.publication_service import PublicationService


SUBMISSION_ID = "4150193a-a9c2-4aa3-8717-7ce579a42e12"
FINGERPRINT = "7ec5e18514cf33d4da580ed0301e2853f4bd4177aaa1c80ea54f3c5c60cfea4a"
TELEGRAM_USER_ID = 4_503_599_627_370_495


def insert_seller(session, name):
    user_id = session.execute(text("INSERT INTO users (name) VALUES (:name)"), {"name": name}).lastrowid
    seller_id = session.execute(
        text("INSERT INTO Seller (user_id) VALUES (:user_id)"), {"user_id": user_id}
    ).lastrowid
    admin_id = session.execute(
        text("INSERT INTO Administrator (user_id) VALUES (:user_id)"), {"user_id": user_id}
    ).lastrowid
    session.execute(text("""
        INSERT INTO PrilavokSellerMarket (seller_id, platform_seller_id, confirmed_by, confirmed_at)
        VALUES (:seller_id, :seller_id, :admin_id, UTC_TIMESTAMP(6))
    """), {"seller_id": seller_id, "admin_id": admin_id})
    return seller_id, user_id


def insert_product(session):
    group_id = session.execute(
        text("INSERT INTO ProductGroup (name) VALUES ('PRL-02 group')")
    ).lastrowid
    return session.execute(
        text("INSERT INTO Product (product_group_id, name) VALUES (:group_id, 'PRL-02 tomatoes')"),
        {"group_id": group_id},
    ).lastrowid


def reserve(repo, seller_id):
    return repo.reserve_submission(
        seller_id=seller_id,
        submission_id=SUBMISSION_ID,
        telegram_user_id=TELEGRAM_USER_ID,
        fingerprint=FINGERPRINT,
    )


def offer_values(offer):
    return (
        offer.offer_id,
        offer.product_id,
        offer.name,
        offer.price,
        offer.currency,
        offer.stock,
        offer.unit,
        offer.variety,
        offer.category_label,
        offer.photo_key,
    )


def test_catalog_is_seller_scoped_and_keeps_fixture_values_in_offer_order(session):
    fixture_path = Path(__file__).resolve().parents[2] / "docs/superpowers/fixtures/prilavok-v1/cases.json"
    success = json.loads(fixture_path.read_text(encoding="utf-8"))["gm_success"]
    seller_id, _ = insert_seller(session, "PRL-02 seller")
    other_seller_id, _ = insert_seller(session, "PRL-02 other seller")
    product_id = insert_product(session)
    repo = PrilavokCatalogRepository(session)
    submission = reserve(repo, seller_id)
    photo_prefix = f"prilavok/{seller_id}/{SUBMISSION_ID}/"
    items = [
        PrilavokOfferInput(
            draft_item_id=item["draft_item_id"],
            name=item["name"],
            product_id=product_id if item.get("product_id") else None,
            price=Decimal(item["price"]) if item.get("price") is not None else None,
            currency=item.get("currency"),
            stock=Decimal(item["stock"]) if item.get("stock") is not None else None,
            unit=item.get("unit"),
            photo_key=f"{photo_prefix}{item['draft_item_id']}.png",
        )
        for item in success["manifest"]["items"]
    ]
    # Reverse the manifest to make draft ID order distinguishable from insertion order.
    saved = repo.save_offers(repo.lock_submission(seller_id, SUBMISSION_ID), items[::-1])
    other = repo.save_offers(
        reserve(repo, other_seller_id),
        [PrilavokOfferInput("p_fixture_2", "Other seller", price=Decimal("0"), currency="RUB")],
    )[0]
    saved_ids = [offer.offer_id for offer in saved]
    other_id = other.offer_id
    session.expire_all()

    assert submission.status == "saved"
    offers = repo.list_offers(seller_id)
    assert [offer.offer_id for offer in offers] == saved_ids
    assert [offer.offer_id for offer in repo.list_offers(seller_id, limit=1)] == saved_ids[:1]
    assert [offer.offer_id for offer in repo.list_offers(seller_id, after_id=saved_ids[0], limit=1)] == saved_ids[1:]
    assert [(offer.draft_item_id, offer.offer_id) for offer in repo.list_submission_offers(seller_id, SUBMISSION_ID)] == [
        ("p_fixture_2", saved_ids[0]), ("p_fixture_1", saved_ids[1]),
    ]
    assert offer_values(offers[0]) == (
        saved_ids[0], None, "Мята с рынка", None, None, Decimal("0.000"), None, None, None,
        f"{photo_prefix}p_fixture_2.png",
    )
    assert offer_values(offers[1]) == (
        saved_ids[1], product_id, "Томаты", Decimal("12.50"), "MAD", None, "кг", None, None,
        f"{photo_prefix}p_fixture_1.png",
    )
    assert str(offers[0].stock) == "0.000"
    assert str(offers[1].price) == "12.50"
    [other_offer] = repo.list_offers(other_seller_id)
    assert offer_values(other_offer) == (
        other_id, None, "Other seller", Decimal("0.00"), "RUB", None, None, None, None, None,
    )
    assert str(other_offer.price) == "0.00"
    assert [offer.offer_id for offer in repo.list_submission_offers(other_seller_id, SUBMISSION_ID)] == [other_id]
    assert repo.list_offers(max(seller_id, other_seller_id) + 1) == []


def test_legacy_publication_preserves_prilavok_offer(committing_session):
    session = committing_session
    seller_id, user_id = insert_seller(session, "PRL-02 shared seller")
    product_id = insert_product(session)
    repo = PrilavokCatalogRepository(session)
    pilot_photo = f"prilavok/{seller_id}/{SUBMISSION_ID}/shared.png"
    pilot_offer = repo.save_offers(
        reserve(repo, seller_id),
        [PrilavokOfferInput(
            "shared", "Прилавок", product_id=product_id, price=Decimal("12.50"), currency="MAD",
            stock=Decimal("1.125"), unit="кг", variety="Сливка", category_label="Овощи", photo_key=pilot_photo,
        )],
    )[0]
    pilot_id = pilot_offer.offer_id
    legacy_products = SellerProductRepository(session)
    legacy_photos = SellerProductPhotoRepository(session)
    service = PublicationService(
        session, SellerGateway(session), legacy_products, ProductRepository(session),
        ProductGroupRepository(session), CatalogPublicationRepository(session), legacy_photos,
    )
    photo_gateway = PhotoGateway(session)
    first_photo = photo_gateway.create(s3_key="prl02/legacy-first.jpg", seller_id=seller_id)
    second_photo = photo_gateway.create(s3_key="prl02/legacy-second.jpg", seller_id=seller_id)
    metadata = PublicationMetadata(seller_id=seller_id, template_version="1.0", template_id="prl02")
    first = PublicationProduct(
        seller_product_id=None, seller_name="GreenMarket",
        product_name="PRL-02 tomatoes", product_group_name="PRL-02 group",
        price=130, stock=8, unit="кг", description=None, attributes=None, photo_ids=[first_photo],
    )
    created = service.publish(
        PublicationModel(metadata=metadata, products=[first]), user_id,
        publication_key="prl02-first", catalog_hash="a" * 64,
    )
    assert created.created_count == 1
    legacy_offer = legacy_products.list_by_seller(seller_id)[0]
    legacy_id = legacy_offer.id
    assert (legacy_offer.product_id, legacy_offer.price, legacy_offer.stock) == (product_id, Decimal("130.00"), Decimal("8.000"))
    assert photo_gateway.list_by_seller_products([legacy_id]) == {legacy_id: ["prl02/legacy-first.jpg"]}

    second = replace(first, seller_product_id=legacy_id, price=145.5, stock=9, photo_ids=[second_photo])
    published = service.publish(
        PublicationModel(metadata=metadata, products=[second]), user_id,
        publication_key="prl02-second", catalog_hash="b" * 64,
    )

    assert published.updated_count == 1
    assert CatalogPublicationRepository(session).latest_version(seller_id) == 2
    legacy_offer = legacy_products.find_by_id(legacy_id)
    assert (legacy_offer.product_id, legacy_offer.price, legacy_offer.stock) == (product_id, Decimal("145.50"), Decimal("9.000"))
    assert photo_gateway.list_by_seller_products([legacy_id]) == {legacy_id: ["prl02/legacy-second.jpg"]}
    assert [offer_values(offer) for offer in repo.list_offers(seller_id)] == [
        (pilot_id, product_id, "Прилавок", Decimal("12.50"), "MAD", Decimal("1.125"), "кг", "Сливка", "Овощи", pilot_photo),
    ]


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"price": Decimal("-0.01"), "currency": "MAD"}, "chk_PrilavokOffer_price"),
        ({"stock": Decimal("-0.001")}, "chk_PrilavokOffer_stock"),
        ({"price": Decimal("0")}, "chk_PrilavokOffer_currency"),
        ({"currency": "MAD"}, "chk_PrilavokOffer_currency"),
    ],
)
def test_offer_rejects_invalid_values(session, changes, constraint):
    seller_id, _ = insert_seller(session, "PRL-02 invalid offer")
    repo = PrilavokCatalogRepository(session)
    submission = reserve(repo, seller_id)
    offer = replace(PrilavokOfferInput("item", "Товар"), **changes)
    with pytest.raises(DBAPIError, match=constraint) as error:
        repo.save_offers(submission, [offer])
    assert error.value.orig.args[0] == 3819


def test_database_rejects_duplicate_seller_submission_key(session):
    seller_id, _ = insert_seller(session, "PRL-02 duplicate submission")
    repo = PrilavokCatalogRepository(session)
    reserve(repo, seller_id)
    with pytest.raises(DBAPIError) as error:
        reserve(repo, seller_id)
    assert error.value.orig.args[0] == 1062


def test_draft_item_key_is_case_sensitive_and_unique_within_submission(session):
    seller_id, _ = insert_seller(session, "PRL-02 draft IDs")
    repo = PrilavokCatalogRepository(session)
    submission = reserve(repo, seller_id)
    lower = PrilavokOfferInput("line", "Первая")
    upper = PrilavokOfferInput("Line", "Вторая")
    saved = repo.save_offers(submission, [lower, upper])
    assert [offer.draft_item_id for offer in saved] == ["line", "Line"]
    with pytest.raises(DBAPIError) as error:
        session.execute(
            text("""
                INSERT INTO PrilavokOffer (submission_id, seller_id, draft_item_id, name)
                VALUES (:submission_id, :seller_id, 'line', 'Duplicate draft item')
            """),
            {"submission_id": submission.id, "seller_id": seller_id},
        )
    assert error.value.orig.args[0] == 1062


def test_product_deletion_keeps_offer_name_and_replay_id(session):
    seller_id, _ = insert_seller(session, "PRL-02 product deletion")
    product_id = insert_product(session)
    repo = PrilavokCatalogRepository(session)
    offer = repo.save_offers(
        reserve(repo, seller_id), [PrilavokOfferInput("item", "Название продавца", product_id=product_id)]
    )[0]
    offer_id = offer.offer_id
    session.execute(text("DELETE FROM Product WHERE id = :id"), {"id": product_id})
    session.expire_all()

    [stored] = repo.list_submission_offers(seller_id, SUBMISSION_ID)
    assert (stored.offer_id, stored.draft_item_id, stored.name, stored.product_id) == (
        offer_id, "item", "Название продавца", None,
    )


def test_offer_cannot_reference_another_sellers_submission(session):
    seller_id, _ = insert_seller(session, "PRL-02 owner")
    other_seller_id, _ = insert_seller(session, "PRL-02 another seller")
    repo = PrilavokCatalogRepository(session)
    submission = reserve(repo, seller_id)

    assert repo.get_submission(other_seller_id, SUBMISSION_ID) is None
    assert repo.lock_submission(other_seller_id, SUBMISSION_ID) is None
    with pytest.raises(DBAPIError) as error:
        session.execute(
            text("""
                INSERT INTO PrilavokOffer (submission_id, seller_id, draft_item_id, name)
                VALUES (:submission_id, :seller_id, 'item', 'Wrong seller')
            """),
            {"submission_id": submission.id, "seller_id": other_seller_id},
        )
    assert error.value.orig.args[0] == 1452


def test_seller_with_pending_submission_cannot_be_deleted(session):
    seller_id, _ = insert_seller(session, "PRL-02 restricted seller deletion")
    reserve(PrilavokCatalogRepository(session), seller_id)
    with pytest.raises(DBAPIError) as error:
        session.execute(text("DELETE FROM Seller WHERE id = :id"), {"id": seller_id})
    assert error.value.orig.args[0] == 1451


def test_rolling_back_offers_keeps_reserved_submission_pending(committing_session):
    session = committing_session
    seller_id, _ = insert_seller(session, "PRL-02 recoverable submission")
    repo = PrilavokCatalogRepository(session)
    submission = reserve(repo, seller_id)
    submission_pk = submission.id
    assert submission.last_attempt_at is not None
    assert submission.status == "pending"
    assert submission.telegram_user_id == TELEGRAM_USER_ID
    assert submission.fingerprint == FINGERPRINT
    assert submission.created_at is not None
    assert submission.saved_at is None
    submission.last_attempt_at = datetime(2000, 1, 1)
    session.commit()

    submission = repo.lock_submission(seller_id, SUBMISSION_ID)
    repo.record_attempt(submission)
    assert submission.last_attempt_at > datetime(2000, 1, 1)
    session.commit()

    item = PrilavokOfferInput("item", "Название продавца")
    repo.save_offers(repo.lock_submission(seller_id, SUBMISSION_ID), [item])
    session.rollback()

    submission = repo.lock_submission(seller_id, SUBMISSION_ID)
    assert (submission.id, submission.status, submission.saved_at) == (submission_pk, "pending", None)
    assert repo.list_offers(seller_id) == []
    [saved] = repo.save_offers(submission, [item])
    saved_id = saved.offer_id
    session.commit()
    submission = repo.get_submission(seller_id, SUBMISSION_ID)
    assert submission.status == "saved"
    assert submission.saved_at >= submission.created_at
    assert [offer.offer_id for offer in repo.list_submission_offers(seller_id, SUBMISSION_ID)] == [saved_id]
    with pytest.raises(ValueError, match="pending"):
        repo.save_offers(submission, [PrilavokOfferInput("new", "Повтор")])


def test_busy_submission_lock_returns_nowait_error():
    with SessionLocal.begin() as setup:
        seller_id, user_id = insert_seller(setup, "PRL-02 locked submission")
        reserve(PrilavokCatalogRepository(setup), seller_id)

    try:
        with SessionLocal() as first, SessionLocal() as second:
            owner = PrilavokCatalogRepository(first)
            contender = PrilavokCatalogRepository(second)
            assert contender.get_submission(seller_id, SUBMISSION_ID).status == "pending"
            submission = owner.lock_submission(seller_id, SUBMISSION_ID)
            with pytest.raises(DBAPIError) as error:
                contender.lock_submission(seller_id, SUBMISSION_ID)
            assert error.value.orig.args[0] == 3572
            second.rollback()

            # A locking read must refresh the earlier consistent read in this session.
            stale = contender.get_submission(seller_id, SUBMISSION_ID)
            [saved] = owner.save_offers(submission, [PrilavokOfferInput("item", "Товар")])
            saved_id = saved.offer_id
            first.commit()
            refreshed = contender.lock_submission(seller_id, SUBMISSION_ID)
            assert refreshed is stale
            assert refreshed.status == "saved"
            assert [
                (offer.draft_item_id, offer.offer_id)
                for offer in contender.list_submission_offers(seller_id, SUBMISSION_ID)
            ] == [("item", saved_id)]
    finally:
        with SessionLocal.begin() as cleanup:
            cleanup.execute(text("DELETE FROM PrilavokOffer WHERE seller_id = :id"), {"id": seller_id})
            cleanup.execute(text("DELETE FROM PrilavokSubmission WHERE seller_id = :id"), {"id": seller_id})
            cleanup.execute(text("DELETE FROM PrilavokSellerMarket WHERE seller_id = :id"), {"id": seller_id})
            cleanup.execute(text("DELETE FROM Seller WHERE id = :id"), {"id": seller_id})
            cleanup.execute(text("DELETE FROM Administrator WHERE user_id = :id"), {"id": user_id})
            cleanup.execute(text("DELETE FROM users WHERE id_user = :id"), {"id": user_id})

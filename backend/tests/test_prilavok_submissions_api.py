import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from app.api.v1.prilavok_catalog import Part, validate_parts
from app.application.prilavok_submission import submission_fingerprint
from app.core.config import settings
from app.infrastructure.database import SessionLocal, engine
from app.main import app
from app.platform.photo_storage import PrilavokPhotoStorage

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "docs/superpowers/fixtures/prilavok-v1"
CASES = json.loads((FIXTURE_DIR / "cases.json").read_text(encoding="utf-8"))
SUCCESS = CASES["gm_success"]
TELEGRAM_ID = CASES["actors"]["seller_a1"]["telegram_user_id"]
TOKEN = "test-prl04-service"


def insert(session, query, **params):
    return session.execute(text(query), params).lastrowid


@pytest.fixture
def pilot():
    # Committed fixtures allow HTTP requests to use independent, real MySQL sessions.
    label = f"PRL04 {uuid4().hex}"
    with SessionLocal.begin() as session:
        user = insert(session, "INSERT INTO users (name) VALUES (:name)", name=label)
        seller = insert(session, "INSERT INTO Seller (user_id) VALUES (:user)", user=user)
        admin = insert(session, "INSERT INTO Administrator (user_id) VALUES (:user)", user=user)
        group = insert(session, "INSERT INTO ProductGroup (name) VALUES (:name)", name=label)
        product = insert(session, """
            INSERT INTO Product (product_group_id, name) VALUES (:group, :name)
        """, group=group, name=f"{label} Café%_ du marché")
        insert(session, """
            INSERT INTO PrilavokSellerMarket (seller_id, confirmed_by, confirmed_at)
            VALUES (:seller, :admin, UTC_TIMESTAMP(6))
        """, seller=seller, admin=admin)
        insert(session, """
            INSERT INTO PrilavokGrant (seller_id, telegram_user_id) VALUES (:seller, :actor)
        """, seller=seller, actor=TELEGRAM_ID)
    yield seller, product, group
    with SessionLocal.begin() as session:
        for table in ("PrilavokCatalogOperation", "PrilavokOffer", "PrilavokSubmission", "PrilavokGrant",
                      "PrilavokSellerMarket"):
            session.execute(text(f"DELETE FROM {table} WHERE seller_id = :seller"), {"seller": seller})
        session.execute(text("DELETE FROM Seller WHERE id = :seller"), {"seller": seller})
        session.execute(text("DELETE FROM Administrator WHERE id = :admin"), {"admin": admin})
        session.execute(text("DELETE FROM users WHERE id_user = :user"), {"user": user})
        session.execute(text("DELETE FROM Product WHERE product_group_id = :group"), {"group": group})
        session.execute(text("DELETE FROM ProductGroup WHERE id = :group"), {"group": group})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "prilavok_enabled", True)
    monkeypatch.setattr(settings, "prilavok_service_token", SecretStr(TOKEN))
    with TestClient(app, headers={
        "Authorization": f"Bearer {TOKEN}", "X-Prilavok-Telegram-User-Id": str(TELEGRAM_ID),
    }) as test_client:
        yield test_client


def endpoint(pilot, route):
    return f"/api/v1/prilavok/sellers/{pilot[0]}/{route}"


def fixture_manifest(pilot, case=SUCCESS):
    manifest = deepcopy(case["manifest"])
    manifest["items"][0]["product_id"] = pilot[1]
    return manifest


def multipart(manifest, photos=SUCCESS["photos"]):
    return {"manifest": (None, json.dumps(manifest, ensure_ascii=False), "application/json"), **{
        name: (photo["filename"], (FIXTURE_DIR / photo["filename"]).read_bytes(), photo["content_type"])
        for name, photo in photos.items()
    }}


def test_card_without_price_and_photo_keeps_explicit_zero_stock(client, pilot):
    manifest = fixture_manifest(pilot)
    manual = manifest["items"][1]
    manual.pop("photo_field")
    manifest["items"] = [manual]
    response = client.post(endpoint(pilot, "submissions"), files=multipart(manifest, {}))
    assert response.status_code == 201, response.text
    offer_id = response.json()["items"][0]["offer_id"]
    assert client.get(endpoint(pilot, "offers")).json() == {"items": [{
        **SUCCESS["expected_offers_without_signed_urls"][1], "offer_id": offer_id, "photo_url": None,
    }], "next_after": None}


def test_price_patch_keeps_offer_photo_and_original_submission(client, pilot, storage, monkeypatch):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    assert saved.status_code == 201, saved.text
    result = saved.json()
    offer_id = result["items"][0]["offer_id"]
    offers = endpoint(pilot, "offers")
    route = f"{offers}/{offer_id}/price"
    monkeypatch.setattr("botocore.auth.get_current_datetime", lambda **kwargs: datetime(2026, 12, 8, tzinfo=UTC))
    before = client.get(offers).json()
    assert before["items"][0]["photo_url"]
    persisted_before = submission_state(pilot, manifest)
    photos_before = storage.objects.copy()

    for _ in range(2):
        response = client.patch(route, json={"price": "0"})
        assert response.status_code == 200, response.text
        assert response.json() == {"offer_id": offer_id, "price": "0.00", "currency": before["items"][0]["currency"]}

    replay = client.post(endpoint(pilot, "submissions"), files=files)
    assert replay.status_code == 200, replay.text
    assert replay.json() == result
    before["items"][0]["price"] = "0.00"
    assert client.get(offers).json() == before
    assert submission_state(pilot, manifest) == persisted_before
    assert storage.objects == photos_before
    assert storage.put_keys == keys_for(pilot, manifest)


def test_price_patch_sets_and_clears_an_unknown_price(client, pilot):
    manifest = fixture_manifest(pilot)
    manual = manifest["items"][1]
    manual.pop("photo_field")
    manifest["items"] = [manual]
    saved = client.post(endpoint(pilot, "submissions"), files=multipart(manifest, {}))
    assert saved.status_code == 201, saved.text
    offer_id = saved.json()["items"][0]["offer_id"]
    offers = endpoint(pilot, "offers")
    route = f"{offers}/{offer_id}/price"
    assert client.get(offers).json()["items"][0]["price"] is None
    error_is(client.patch(route, json={"price": "1"}), 422, "VALIDATION_ERROR")

    for _ in range(2):
        response = client.patch(route, json={"price": "9999999999.99", "currency": "UZS"})
        assert response.status_code == 200, response.text
        assert response.json() == {"offer_id": offer_id, "price": "9999999999.99", "currency": "UZS"}
    error_is(client.patch(route, json={"price": "1", "currency": "EUR"}), 422, "VALIDATION_ERROR")
    assert client.get(offers).json()["items"][0]["price"] == "9999999999.99"

    for clear in ({"price": None}, {"price": None, "currency": None}):
        response = client.patch(route, json=clear)
        assert response.status_code == 200, response.text
        assert response.json() == {"offer_id": offer_id, "price": None, "currency": None}
    item = client.get(offers).json()["items"][0]
    assert (item["price"], item["currency"], item["stock"]) == (None, None, "0.000")


@pytest.mark.parametrize("body", [
    {}, {"price": 1}, {"price": "-0"}, {"price": " 1"}, {"price": "1e2"}, {"price": "1.001"},
    {"price": "10000000000"}, {"price": "١"}, {"price": True}, {"price": "1", "currency": "ZZZ"},
    {"price": "1", "currency": None}, {"price": None, "currency": "RUB"},
    {"price": "1", "stock": "0"}, {"price": "1", "offer_id": 1}, {"price": "1", "photo_url": None},
])
def test_price_patch_rejects_invalid_and_unsupported_fields(client, pilot, storage, body):
    saved = client.post(endpoint(pilot, "submissions"), files=multipart(fixture_manifest(pilot)))
    assert saved.status_code == 201, saved.text
    offer_id = saved.json()["items"][0]["offer_id"]
    offers = endpoint(pilot, "offers")
    old_price = client.get(offers).json()["items"][0]["price"]
    error_is(client.patch(f"{offers}/{offer_id}/price", json=body), 422, "VALIDATION_ERROR")
    assert client.get(offers).json()["items"][0]["price"] == old_price


def test_busy_offer_price_returns_temporary_failure_and_can_be_retried(client, pilot, storage):
    saved = client.post(endpoint(pilot, "submissions"), files=multipart(fixture_manifest(pilot)))
    assert saved.status_code == 201, saved.text
    offer_id = saved.json()["items"][0]["offer_id"]
    route = endpoint(pilot, f"offers/{offer_id}/price")
    with SessionLocal.begin() as writer:
        writer.execute(text('SELECT offer_id FROM PrilavokOffer WHERE offer_id = :id FOR UPDATE'), {"id": offer_id})
        error_is(client.patch(route, json={"price": "12.34"}), 503, "TEMPORARY_FAILURE")
    response = client.patch(route, json={"price": "12.34"})
    assert response.status_code == 200, response.text
    assert response.json()["price"] == "12.34"


def test_submission_requires_token_before_receiving_the_body(client):
    def body():
        raise AssertionError("the unauthorized request body was read")
        yield b""

    response = client.post("/api/v1/prilavok/sellers/101/submissions", content=body(), headers={
        "Authorization": "Bearer wrong-token", "Content-Type": "multipart/form-data; boundary=example",
    })
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


class ObjectStore:
    def __init__(self):
        self.objects = {}
        self.put_keys = []
        self.before_put = lambda key: None
        self.signer = boto3.client(
            "s3", region_name="us-east-1", endpoint_url="https://objects.example.test",
            aws_access_key_id="fixture-key", aws_secret_access_key="fixture-secret",
            config=Config(signature_version="s3v4"),
        )

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
        data, content_type, metadata = self.objects[Bucket, Key]
        return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": content_type, "Metadata": metadata}

    def put_object(self, *, Bucket, Key, Body, ContentType, Metadata):
        self.put_keys.append(Key)
        self.before_put(Key)
        self.objects[Bucket, Key] = (Body, ContentType, Metadata)

    def generate_presigned_url(self, *args, **kwargs):
        return self.signer.generate_presigned_url(*args, **kwargs)


@pytest.fixture
def storage(monkeypatch):
    objects = ObjectStore()
    pilot_storage = PrilavokPhotoStorage(bucket="private-pilot", client=objects)
    monkeypatch.setattr("app.api.v1.prilavok_catalog.private_photo_storage", lambda: pilot_storage)
    return objects


def keys_for(pilot, manifest):
    prefix = f"prilavok/{pilot[0]}/{manifest['submission_id']}"
    return [f"{prefix}/{item['draft_item_id']}.png" for item in manifest["items"]]


def submission_state(pilot, manifest):
    # This observation must use a separate transaction to detect partial commits.
    with SessionLocal() as observer:
        row = observer.execute(text("""
            SELECT id, status, saved_at, last_attempt_at
            FROM PrilavokSubmission WHERE seller_id = :seller AND submission_id = :uuid
        """), {"seller": pilot[0], "uuid": manifest["submission_id"]}).one_or_none()
        rows = observer.execute(text("""
            SELECT draft_item_id, offer_id, submission_id, photo_key
            FROM PrilavokOffer WHERE seller_id = :seller ORDER BY offer_id
        """), {"seller": pilot[0]}).all()
    return row, rows


def error_is(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def assert_pending_without_offers(client, pilot, manifest):
    submission, rows = submission_state(pilot, manifest)
    assert submission.status == "pending" and submission.saved_at is None
    assert submission.last_attempt_at is not None
    assert rows == []
    catalog = client.get(endpoint(pilot, "offers"))
    assert catalog.status_code == 200
    assert catalog.json() == {"items": [], "next_after": None}
    return submission.id


def assert_saved_batch(client, pilot, manifest, response, reservation_id, files):
    assert response.status_code == 201, response.text
    result = response.json()
    offer_ids = [item["offer_id"] for item in result["items"]]
    assert result == {"submission_id": manifest["submission_id"], "items": [
        {"draft_item_id": item["draft_item_id"], "offer_id": offer_id}
        for item, offer_id in zip(manifest["items"], offer_ids, strict=True)
    ]}
    assert len(set(offer_ids)) == len(manifest["items"])
    submission, rows = submission_state(pilot, manifest)
    assert (submission.id, submission.status) == (reservation_id, "saved")
    assert submission.saved_at is not None
    assert rows == [
        (item["draft_item_id"], offer_id, reservation_id, key)
        for item, offer_id, key in zip(manifest["items"], offer_ids, keys_for(pilot, manifest), strict=True)
    ]
    assert [offer["offer_id"] for offer in client.get(endpoint(pilot, "offers")).json()["items"]] == offer_ids
    replay = client.post(endpoint(pilot, "submissions"), files=files)
    assert replay.status_code == 200, replay.text
    assert replay.json() == result
    assert submission_state(pilot, manifest) == (submission, rows)
    return offer_ids


def test_second_photo_failure_retry_and_success_replay(client, pilot, storage):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    first_key, second_key = keys_for(pilot, manifest)

    def fail_second_photo(key):
        if key == second_key:
            raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "PutObject")

    storage.before_put = fail_second_photo
    failed = client.post(endpoint(pilot, "submissions"), files=files)
    error_is(failed, 503, "TEMPORARY_FAILURE")
    reservation_id = assert_pending_without_offers(client, pilot, manifest)
    assert set(storage.objects) == {("private-pilot", first_key)}
    assert storage.put_keys == [first_key, second_key]

    storage.before_put = lambda key: None
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    offer_ids = assert_saved_batch(client, pilot, manifest, saved, reservation_id, files)
    assert storage.put_keys == [first_key, second_key, second_key]
    for key, fixture in zip((first_key, second_key), SUCCESS["photos"].values(), strict=True):
        data, content_type, metadata = storage.objects["private-pilot", key]
        assert content_type == fixture["content_type"]
        assert sha256(data).hexdigest() == metadata["sha256"] == fixture["sha256"]
    print(f"second photo: 503, 0 offers, 1 object; retry 201 and replay 200, offer_id={offer_ids}")


def test_failure_after_offer_flush_before_commit_reuses_both_photos(client, pilot, storage):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    keys = keys_for(pilot, manifest)
    flushed = []

    def fail_commit(session):
        if session.in_nested_transaction():
            return
        status = session.scalar(text("""
            SELECT status FROM PrilavokSubmission WHERE seller_id = :seller AND submission_id = :uuid
        """), {"seller": pilot[0], "uuid": manifest["submission_id"]})
        if status == "saved":
            flushed.extend(session.scalars(text("""
                SELECT offer_id FROM PrilavokOffer WHERE seller_id = :seller ORDER BY offer_id
            """), {"seller": pilot[0]}))
            assert set(storage.objects) == {("private-pilot", key) for key in keys}
            raise OperationalError("COMMIT", None, OSError("controlled failure before commit"))

    event.listen(Session, "before_commit", fail_commit)
    try:
        failed = client.post(endpoint(pilot, "submissions"), files=files)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    error_is(failed, 503, "TEMPORARY_FAILURE")
    assert len(flushed) == 2
    reservation_id = assert_pending_without_offers(client, pilot, manifest)
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    offer_ids = assert_saved_batch(client, pilot, manifest, saved, reservation_id, files)
    assert storage.put_keys == keys
    print(f"before commit: 503, 2 flushed and 0 committed, 2 objects; retry/replay offer_id={offer_ids}")


def test_parallel_requests_use_two_mysql_connections_and_only_one_batch(client, pilot, storage):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    keys = keys_for(pilot, manifest)
    uploading, unblock = Event(), Event()
    connection_ids = []

    def hold_first_request(key):
        if key == keys[1]:
            uploading.set()
            assert unblock.wait(12), "parallel request did not release its peer"

    def remember_mysql_connection(connection, _cursor, statement, _parameters, _context, _many):
        if "FOR UPDATE NOWAIT" in statement and "PrilavokSubmission" in statement:
            connection_ids.append(connection.connection.driver_connection.thread_id())

    storage.before_put = hold_first_request
    event.listen(engine, "before_cursor_execute", remember_mysql_connection)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.post, endpoint(pilot, "submissions"), files=files)
            try:
                assert uploading.wait(8), "first request did not reach photo storage"
                reservation_id = assert_pending_without_offers(client, pilot, manifest)
                started = monotonic()
                contender = client.post(endpoint(pilot, "submissions"), files=files)
                elapsed = monotonic() - started
                error_is(contender, 503, "SUBMISSION_IN_PROGRESS")
                assert contender.headers["Retry-After"] == "2"
                assert elapsed < 2.5
            finally:
                unblock.set()
            saved = first.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", remember_mysql_connection)
    assert len(connection_ids) == len(set(connection_ids)) == 2
    offer_ids = assert_saved_batch(client, pilot, manifest, saved, reservation_id, files)
    assert storage.put_keys == keys
    print(f"parallel: MySQL connections={connection_ids}, contender 503 in {elapsed:.3f}s; offer_id={offer_ids}")


def test_shared_fixture_fingerprint_matches_contract():
    parts = {name: Part(photo[2], photo[1].encode() if isinstance(photo[1], str) else photo[1])
             for name, photo in multipart(SUCCESS["manifest"]).items()}
    _, items = validate_parts(parts)
    assert submission_fingerprint(SUCCESS["seller_id"], items) == SUCCESS["expected_fingerprint"]


def test_replay_conflict_removed_product_and_revoked_access(client, pilot, storage):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    assert saved.status_code == 201, saved.text
    keys = keys_for(pilot, manifest)

    changed = deepcopy(manifest)
    changed["items"][1]["stock"] = "1"
    error_is(client.post(endpoint(pilot, "submissions"), files=multipart(changed)), 409, "SUBMISSION_CONFLICT")
    changed_bytes = {**files, "photo_1": ("same.png", files["photo_1"][1] + b"!", "image/png")}
    error_is(client.post(endpoint(pilot, "submissions"), files=changed_bytes), 409, "SUBMISSION_CONFLICT")

    transport = deepcopy(manifest)
    item = transport["items"][0]
    item.update(price="12.50", name=f"  {item['name']}  ", photo_field="photo_3")
    equivalent = multipart(transport, {"photo_2": SUCCESS["photos"]["photo_2"]})
    equivalent["photo_3"] = ("renamed.png", files["photo_1"][1], "IMAGE/PNG")
    with SessionLocal.begin() as writer:
        writer.execute(text("DELETE FROM Product WHERE id = :id"), {"id": pilot[1]})
    replay = client.post(endpoint(pilot, "submissions"), files=equivalent)
    assert replay.status_code == 200, replay.text
    assert replay.json() == saved.json()
    catalog = client.get(endpoint(pilot, "offers")).json()
    assert [offer["product_id"] for offer in catalog["items"]] == [None, None]
    assert storage.put_keys == keys

    with SessionLocal.begin() as writer:
        writer.execute(text("UPDATE PrilavokGrant SET revoked_at = UTC_TIMESTAMP(6) WHERE seller_id = :seller"),
                       {"seller": pilot[0]})
    error_is(client.post(endpoint(pilot, "submissions"), files=files), 403, "ACCESS_DENIED")
    error_is(client.get(endpoint(pilot, "offers")), 403, "ACCESS_DENIED")


def test_catalog_pagination_and_renewed_fifteen_minute_photo_urls(client, pilot, storage, monkeypatch):
    manifest = fixture_manifest(pilot)
    response = client.post(endpoint(pilot, "submissions"), files=multipart(manifest))
    assert response.status_code == 201, response.text
    first_id, second_id = [item["offer_id"] for item in response.json()["items"]]
    first_time = datetime(2026, 12, 5, 10, tzinfo=UTC)
    monkeypatch.setattr("botocore.auth.get_current_datetime", lambda **kwargs: first_time)
    first_page = client.get(endpoint(pilot, "offers"), params={"limit": 1})
    assert first_page.status_code == 200, first_page.text
    first = first_page.json()["items"][0]
    assert first_page.json()["next_after"] == first_id
    assert first_page.headers["Cache-Control"] == "private, no-store"
    tail = client.get(endpoint(pilot, "offers"), params={"after_id": first_id}).json()
    assert tail["next_after"] is None
    second = tail["items"][0]
    assert [offer.pop("offer_id") for offer in (first, second)] == [first_id, second_id]
    first_url = first.pop("photo_url")
    second.pop("photo_url")
    expected_first, expected_second = deepcopy(SUCCESS["expected_offers_without_signed_urls"])
    expected_first["product_id"] = pilot[1]
    for expected in (expected_first, expected_second):
        expected.pop("offer_id")
    assert [first, second] == [expected_first, expected_second]

    past_expiry = first_time + timedelta(minutes=16)
    monkeypatch.setattr("botocore.auth.get_current_datetime", lambda **kwargs: past_expiry)
    current = client.get(endpoint(pilot, "offers")).json()["items"][0]["photo_url"]
    old_parts, new_parts = urlsplit(first_url), urlsplit(current)
    old_signature, new_signature = parse_qs(old_parts.query), parse_qs(new_parts.query)
    assert new_parts.scheme == old_parts.scheme == "https"
    assert new_parts.path == old_parts.path == f"/private-pilot/{keys_for(pilot, manifest)[0]}"
    assert old_signature["X-Amz-Expires"] == new_signature["X-Amz-Expires"] == ["900"]
    assert old_signature["X-Amz-Date"] == ["20261205T100000Z"]
    assert new_signature["X-Amz-Date"] == ["20261205T101600Z"]
    assert old_signature["X-Amz-Signature"] != new_signature["X-Amz-Signature"]


def test_inactive_product_returns_contract_row_error_before_reserving(client, pilot):
    case = CASES["gm_rejected"]
    manifest = fixture_manifest(pilot, case)
    with SessionLocal.begin() as writer:
        writer.execute(text("UPDATE Product SET is_active = FALSE WHERE id = :id"), {"id": pilot[1]})
    response = client.post(endpoint(pilot, "submissions"), files=multipart(manifest))
    assert response.status_code == case["status"], response.text
    assert response.json() == case["response"]
    assert submission_state(pilot, manifest) == (None, [])


def test_product_suggestions_match_literal_substring_and_exclude_inactive_rows(client, pilot):
    seller, product, group = pilot
    path = endpoint(pilot, "product-suggestions")
    with SessionLocal.begin() as writer:
        group_name = writer.scalar(text("SELECT name FROM ProductGroup WHERE id = :id"), {"id": group})
        new_product = insert(writer, "INSERT INTO Product (product_group_id, name) VALUES (:group, :name)",
                             group=group, name=f"{group_name} A Cafe%_ du marché")
        insert(writer, "INSERT INTO Product (product_group_id, name) VALUES (:group, :name)",
               group=group, name=f"{group_name} Z CaféXX du marché")
        insert(writer, "INSERT INTO Product (product_group_id, name, is_active) VALUES (:group, :name, FALSE)",
               group=group, name=f"{group_name} M Café%_ du marché")
    result = client.get(path, params={"q": "  CAFE%_ DU  "})
    assert result.status_code == 200, result.text
    assert result.json() == {"items": [
        {"product_id": new_product, "name": f"{group_name} A Cafe%_ du marché", "product_group_id": group,
         "product_group_name": group_name},
        {"product_id": product, "name": f"{group_name} Café%_ du marché", "product_group_id": group,
         "product_group_name": group_name},
    ]}
    assert client.get(path, params={"q": "du cafe%_"}).json() == {"items": []}
    assert len(client.get(path, params={"q": "CAFE%_ DU", "limit": 1}).json()["items"]) == 1
    error_is(client.get(path, params={"q": "  x "}), 422, "VALIDATION_ERROR")
    with SessionLocal.begin() as writer:
        writer.execute(text("UPDATE ProductGroup SET is_active = FALSE WHERE id = :id"), {"id": group})
    assert client.get(path, params={"q": "CAFE%_ DU"}).json() == {"items": []}


@pytest.mark.parametrize(("field", "value", "code"), [
    ("name", " \t ", "REQUIRED"), ("price", "12.501", "INVALID_DECIMAL"),
    ("price", 12.5, "INVALID_DECIMAL"), ("stock", "0.0000", "INVALID_DECIMAL"),
    ("stock", "+1", "INVALID_DECIMAL"), ("currency", None, "REQUIRED"),
    ("product_id", True, "INVALID_VALUE"), ("unrecognized", "x", "INVALID_VALUE"),
])
def test_invalid_manifest_fields_report_row_and_do_not_reserve(client, pilot, field, value, code):
    manifest = fixture_manifest(pilot)
    manifest["items"][0][field] = value
    response = client.post(endpoint(pilot, "submissions"), files=multipart(manifest))
    error_is(response, 422, "VALIDATION_ERROR")
    assert response.json()["error"]["items"] == [
        {"draft_item_id": "p_fixture_1", "field": field, "code": code},
    ]
    assert submission_state(pilot, manifest) == (None, [])


@pytest.mark.parametrize(("content_type", "file_data", "status", "code"), [
    ("text/plain", b"invalid", 415, "UNSUPPORTED_CONTENT_TYPE"),
    ("image/png", b"invalid", 422, "INVALID_IMAGE_PAYLOAD"),
    ("image/png", b"\x89PNG\r\n\x1a\n" + b"\0" * (10 * 1024 * 1024), 413, "FILE_TOO_LARGE"),
])
def test_photo_type_signature_and_size_errors_do_not_reserve(client, pilot, content_type, file_data, status, code):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    files["photo_2"] = ("photo.png", file_data, content_type)
    response = client.post(endpoint(pilot, "submissions"), files=files)
    error_is(response, status, "VALIDATION_ERROR" if status == 422 else code)
    assert response.json()["error"]["items"] == [
        {"draft_item_id": "p_fixture_2", "field": "photo_field", "code": code},
    ]
    assert submission_state(pilot, manifest) == (None, [])


def test_invalid_multipart_manifest_and_duplicate_payload_do_not_reserve(client, pilot):
    manifest = fixture_manifest(pilot)
    path = endpoint(pilot, "submissions")
    files = multipart(manifest)
    for invalid_files in (
        {**files, "photo_3": files["photo_1"]},
        {key: value for key, value in files.items() if key != "photo_1"},
        [*files.items(), ("manifest", files["manifest"])],
        [*files.items(), ("photo_1", files["photo_1"])],
        {**files, "manifest": (None, b'{"name":"\xff"}', "application/json")},
        {**files, "manifest": (None, b'{"items":[],"items":[]}', "application/json")},
    ):
        error_is(client.post(path, files=invalid_files), 422, "VALIDATION_ERROR")
    for duplicate in ("draft_item_id", "photo_field"):
        repeated = deepcopy(manifest)
        repeated["items"][1][duplicate] = repeated["items"][0][duplicate]
        response = client.post(path, files=multipart(repeated))
        error_is(response, 422, "VALIDATION_ERROR")
        assert response.json()["error"]["items"][0]["code"] == "DUPLICATE"
    wrong_type = {**files, "manifest": (None, files["manifest"][1], "text/plain")}
    error_is(client.post(path, files=wrong_type), 415, "UNSUPPORTED_CONTENT_TYPE")
    for filename in (None, "manifest.json"):
        too_large = {**files, "manifest": (filename, b" " * (64 * 1024 + 1), "application/json")}
        error_is(client.post(path, files=too_large), 413, "PAYLOAD_TOO_LARGE")
    assert submission_state(pilot, manifest) == (None, [])


def test_total_body_limit_with_and_without_content_length(client, pilot):
    manifest = fixture_manifest(pilot)
    path = endpoint(pilot, "submissions")
    boundary = "prl04"
    content_type = f"multipart/form-data; boundary={boundary}"
    body = b"\0" * (32 * 1024 * 1024 + 1)
    error_is(client.post(path, content=body, headers={"Content-Type": content_type}), 413, "PAYLOAD_TOO_LARGE")
    response = client.post(path, content=iter([body[:1024], body[1024:]]), headers={"Content-Type": content_type})
    assert "content-length" not in response.request.headers
    error_is(response, 413, "PAYLOAD_TOO_LARGE")
    assert submission_state(pilot, manifest) == (None, [])


def test_first_reservation_race_caps_mysql_unique_key_wait(client, pilot):
    manifest = fixture_manifest(pilot)
    item = manifest["items"][1]
    item.pop("photo_field")
    manifest["items"] = [item]
    files = multipart(manifest, {})
    inserted, unblock = Event(), Event()

    def hold_first_reservation(session):
        if inserted.is_set() or session.in_nested_transaction():
            return
        status = session.scalar(text("""
            SELECT status FROM PrilavokSubmission WHERE seller_id = :seller AND submission_id = :uuid
        """), {"seller": pilot[0], "uuid": manifest["submission_id"]})
        if status == "pending":
            inserted.set()
            assert unblock.wait(10), "reservation was not released"

    event.listen(Session, "before_commit", hold_first_reservation)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.post, endpoint(pilot, "submissions"), files=files)
            try:
                assert inserted.wait(8), "first request did not insert its reservation"
                assert submission_state(pilot, manifest) == (None, [])
                started = monotonic()
                contender = client.post(endpoint(pilot, "submissions"), files=files)
                elapsed = monotonic() - started
                error_is(contender, 503, "SUBMISSION_IN_PROGRESS")
                assert contender.headers["Retry-After"] == "2"
                assert elapsed < 3.5
            finally:
                unblock.set()
            saved = first.result(timeout=8)
    finally:
        event.remove(Session, "before_commit", hold_first_reservation)
    assert saved.status_code == 201, saved.text
    replay = client.post(endpoint(pilot, "submissions"), files=files)
    assert replay.status_code == 200 and replay.json() == saved.json()
    assert len(submission_state(pilot, manifest)[1]) == 1
    print(f"parallel first reservation: 503 in {elapsed:.3f}s, one offer after 201/200")


def test_request_deadline_responds_without_waiting_for_stalled_photo_io(client, pilot, storage, monkeypatch):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)
    called, release, finished = Event(), Event(), Event()
    monkeypatch.setattr("app.api.v1.prilavok_catalog.PROCESSING_SECONDS", 2.2)
    monkeypatch.setattr(PrilavokPhotoStorage, "connect_timeout", 0.01)
    monkeypatch.setattr(PrilavokPhotoStorage, "read_timeout", 0.01)

    def hold_upload(key):
        called.set()
        release.wait(4.5)

    def observe_late_completion(_session):
        if release.is_set():
            finished.set()

    storage.before_put = hold_upload
    event.listen(Session, "after_commit", observe_late_completion)
    try:
        started = monotonic()
        response = client.post(endpoint(pilot, "submissions"), files=files)
        elapsed = monotonic() - started
        assert called.is_set(), "request expired before reaching photo I/O"
        error_is(response, 503, "TEMPORARY_FAILURE")
        assert elapsed < 3.8, f"response waited {elapsed:.2f}s for stalled I/O"
        reservation_id = assert_pending_without_offers(client, pilot, manifest)
    finally:
        release.set()
        worker_finished = finished.wait(3)
        event.remove(Session, "after_commit", observe_late_completion)
    assert worker_finished, "worker retained the transaction after the storage call returned"
    storage.before_put = lambda key: None
    monkeypatch.setattr("app.api.v1.prilavok_catalog.PROCESSING_SECONDS", 55)
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    assert_saved_batch(client, pilot, manifest, saved, reservation_id, files)


def test_stored_photo_with_wrong_checksum_is_replaced(client, pilot, storage):
    manifest = fixture_manifest(pilot)
    first_key, second_key = keys_for(pilot, manifest)
    files = multipart(manifest)
    expected = files["photo_1"][1]
    wrong = expected[:-1] + bytes([expected[-1] ^ 1])
    storage.objects["private-pilot", first_key] = (wrong, "image/png", {"sha256": sha256(expected).hexdigest()})
    response = client.post(endpoint(pilot, "submissions"), files=files)
    assert response.status_code == 201, response.text
    assert storage.put_keys == [first_key, second_key]
    assert storage.objects["private-pilot", first_key][0] == expected


def test_large_retry_reaches_missing_tail_despite_slow_photo_checks(client, pilot, storage, monkeypatch):
    manifest = fixture_manifest(pilot)
    fixture = SUCCESS["photos"]["photo_1"]
    image = (FIXTURE_DIR / fixture["filename"]).read_bytes()
    manifest["items"] = [
        {"draft_item_id": f"item-{index}", "name": "Товар", "photo_field": f"photo_{index}"}
        for index in range(1, 51)
    ]
    files = {"manifest": (None, json.dumps(manifest), "application/json"), **{
        item["photo_field"]: (fixture["filename"], image, fixture["content_type"]) for item in manifest["items"]
    }}
    keys = keys_for(pilot, manifest)
    for key in keys[:-1]:
        storage.objects["private-pilot", key] = (image, "image/png", {"sha256": fixture["sha256"]})
    monkeypatch.setattr("app.api.v1.prilavok_catalog.PROCESSING_SECONDS", 3.0)
    monkeypatch.setattr(PrilavokPhotoStorage, "connect_timeout", 0.01)
    monkeypatch.setattr(PrilavokPhotoStorage, "read_timeout", 0.01)
    get_object = storage.get_object

    def slow_check(**kwargs):
        sleep(0.10)
        return get_object(**kwargs)

    monkeypatch.setattr(storage, "get_object", slow_check)
    response = client.post(endpoint(pilot, "submissions"), files=files)
    assert response.status_code == 201, response.text
    assert len(response.json()["items"]) == 50
    assert storage.put_keys == keys[-1:]


def test_offer_fk_contention_releases_submission_lock_before_http_deadline(client, pilot, storage, monkeypatch):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)

    def storage_failure(_key):
        raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "PutObject")

    storage.before_put = storage_failure
    error_is(client.post(endpoint(pilot, "submissions"), files=files), 503, "TEMPORARY_FAILURE")
    reservation_id = assert_pending_without_offers(client, pilot, manifest)
    storage.before_put = lambda key: None
    monkeypatch.setattr("app.api.v1.prilavok_catalog.PROCESSING_SECONDS", 4.5)
    monkeypatch.setattr(PrilavokPhotoStorage, "connect_timeout", 0.01)
    monkeypatch.setattr(PrilavokPhotoStorage, "read_timeout", 0.01)
    with SessionLocal() as holder:
        holder.execute(text("SELECT seller_id FROM PrilavokSellerMarket WHERE seller_id = :id FOR UPDATE"),
                       {"id": pilot[0]})
        started = monotonic()
        failed = client.post(endpoint(pilot, "submissions"), files=files)
        elapsed = monotonic() - started
        error_is(failed, 503, "TEMPORARY_FAILURE")
        assert elapsed < 3.8, f"offer insert held the submission lock for {elapsed:.2f}s"
        with SessionLocal() as observer:
            assert observer.scalar(text("SELECT id FROM PrilavokSubmission WHERE id = :id FOR UPDATE NOWAIT"),
                                   {"id": reservation_id}) == reservation_id
    assert_pending_without_offers(client, pilot, manifest)
    saved = client.post(endpoint(pilot, "submissions"), files=files)
    assert_saved_batch(client, pilot, manifest, saved, reservation_id, files)


def test_pool_timeout_is_a_temporary_failure_in_authentication_and_submission(client, pilot, monkeypatch):
    manifest = fixture_manifest(pilot)
    files = multipart(manifest)

    def pool_exhausted(*args, **kwargs):
        raise PoolTimeout("controlled timeout waiting for MySQL connection pool")

    with monkeypatch.context() as auth:
        auth.setattr("app.application.prilavok_access.PrilavokAccess.require_seller", pool_exhausted)
        error_is(client.get(endpoint(pilot, "offers")), 503, "TEMPORARY_FAILURE")
    monkeypatch.setattr("app.api.v1.prilavok_catalog.SessionLocal", pool_exhausted)
    error_is(client.post(endpoint(pilot, "submissions"), files=files), 503, "TEMPORARY_FAILURE")
    assert submission_state(pilot, manifest) == (None, [])


def test_manage_reads_and_edits_existing_offer_with_optimistic_version(client, pilot, storage):
    files = multipart(fixture_manifest(pilot))
    submitted = client.post(endpoint(pilot, "submissions"), files=files).json()
    offer_id, second_offer = [item["offer_id"] for item in submitted["items"]]
    manage = endpoint(pilot, "manage")
    page = client.get(manage, params={"limit": 1})
    assert page.status_code == 200, page.text
    assert page.headers["cache-control"] == "private, no-store"
    before = page.json()["items"][0]
    assert page.json()["next_after"] == offer_id
    assert client.get(manage, params={"after_id": offer_id}).json()["items"][0]["offer_id"] == second_offer
    assert before["version"] == 1
    assert before["photos"][0]["photo_id"] == "legacy"
    assert before["photo_url"] == before["photos"][0]["url"]
    assert parse_qs(urlsplit(before["photo_url"]).query)["X-Amz-Expires"] == ["900"]
    assert before["created_at"] == before["updated_at"]

    route = f"{manage}/offers/{offer_id}"
    patch = {
        "expected_version": 1, "idempotency_key": "test_update_offer",
        "name": "  Яблоки  ", "price": "0", "stock": "0", "stock_unit": "pcs",
        "availability_status": "OUT_OF_STOCK", "unit": "шт", "variety": "  Голден  ", "category_label": None,
    }
    error_is(client.patch(route, json={**patch, "photo_url": "https://example.test/x"}), 422, "VALIDATION_ERROR")
    error_is(client.patch(route, json={**patch, "price": "0.001"}), 422, "VALIDATION_ERROR")
    error_is(client.patch(route, json={**patch, "currency": "USD"}), 422, "VALIDATION_ERROR")
    for equivalent_price in ("0", "0.00"):
        result = client.patch(route, json={**patch, "price": equivalent_price})
        assert result.status_code == 200, result.text
        assert result.json() == {"offer_id": offer_id}
    error_is(client.patch(route, json={**patch, "name": "Груши"}), 409, "IDEMPOTENCY_CONFLICT")
    error_is(client.patch(route, json={**patch, "idempotency_key": "stale_update"}), 409, "VERSION_CONFLICT")
    error_is(client.patch(f"{manage}/offers/9007199254740991", json=patch | {"idempotency_key": "other"}), 404, "NOT_FOUND")

    changed = client.get(manage).json()["items"][0]
    assert {key: changed[key] for key in ("offer_id", "product_id", "currency", "created_at")} == {
        key: before[key] for key in ("offer_id", "product_id", "currency", "created_at")
    }
    assert urlsplit(changed["photo_url"]).path == urlsplit(before["photo_url"]).path
    assert {key: changed[key] for key in ("name", "price", "stock", "stock_unit", "availability_status",
                                        "unit", "variety", "category_label", "version")} == {
        "name": "Яблоки", "price": "0.00", "stock": "0.000", "stock_unit": "pcs",
        "availability_status": "OUT_OF_STOCK", "unit": "шт", "variety": "Голден", "category_label": None, "version": 2,
    }
    history = client.get(f"{manage}/history", params={"offer_id": offer_id}).json()["items"]
    assert {entry["event_type"] for entry in history} == {
        "PRODUCT_UPDATED", "PRICE_CHANGED", "STOCK_CHANGED", "AVAILABILITY_CHANGED",
    }
    assert len(history) == 4 and len({entry["event_id"] for entry in history}) == 4
    assert all(entry["actor_id"] == TELEGRAM_ID and entry["offer_id"] == offer_id for entry in history)

    narrow = client.patch(endpoint(pilot, f"offers/{offer_id}/price"), json={"price": "1.25"})
    assert narrow.status_code == 200, narrow.text
    same_narrow = client.patch(endpoint(pilot, f"offers/{offer_id}/price"), json={"price": "1.25"})
    assert same_narrow.status_code == 200, same_narrow.text
    assert client.get(manage).json()["items"][0]["version"] == 3
    error_is(client.patch(route, json={"expected_version": 2, "idempotency_key": "other_price", "price": "2"}), 409,
             "VERSION_CONFLICT")

    removal = {"expected_version": 3, "idempotency_key": "archive_offer"}
    for _ in range(2):
        deleted = client.request("DELETE", route, json=removal)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"offer_id": offer_id}
    error_is(client.patch(endpoint(pilot, f"offers/{offer_id}/price"), json={"price": "1"}), 404, "NOT_FOUND")
    for page_url in (manage, endpoint(pilot, "offers")):
        assert [item["offer_id"] for item in client.get(page_url).json()["items"]] == [second_offer]
    replay = client.post(endpoint(pilot, "submissions"), files=files)
    assert replay.status_code == 200, replay.text
    assert replay.json() == submitted
    assert submission_state(pilot, fixture_manifest(pilot))[1][0].offer_id == offer_id
    assert len(storage.put_keys) == 2


def test_manage_creates_offer_and_controls_private_gallery(client, pilot, storage):
    manage = endpoint(pilot, "manage")
    fields = {"idempotency_key": "add_card", "name": "Картофель", "price": None, "stock": "1.200", "stock_unit": "kg"}
    request_files = multipart(fields, {"photo_1": SUCCESS["photos"]["photo_1"]})
    created = client.post(f"{manage}/offers", files=request_files)
    assert created.status_code == 201, created.text
    offer_id = created.json()["offer_id"]
    replay = client.post(f"{manage}/offers", files=request_files)
    assert replay.status_code == 200, replay.text
    assert replay.json() == created.json()
    error_is(client.post(f"{manage}/offers", files=multipart(fields, {"photo_1": SUCCESS["photos"]["photo_2"]})), 409,
             "IDEMPOTENCY_CONFLICT")

    offer_path = f"{manage}/offers/{offer_id}"
    price = {"expected_version": 1, "idempotency_key": "known_price", "price": "10"}
    error_is(client.patch(offer_path, json=price), 422, "VALIDATION_ERROR")
    priced = client.patch(offer_path, json={**price, "currency": "UZS"})
    assert priced.status_code == 200, priced.text

    gallery = f"{offer_path}/photos"
    upload = multipart({"idempotency_key": "add_photo", "expected_version": 2}, {"photo_1": SUCCESS["photos"]["photo_2"]})
    bad_upload = dict(upload, photo_1=("broken.png", b"not an image", "image/png"))
    error_is(client.post(gallery, files=bad_upload), 422, "VALIDATION_ERROR")
    for _ in range(2):
        added = client.post(gallery, files=upload)
        assert added.status_code == 200, added.text
        assert added.json() == {"offer_id": offer_id}

    def current_card():
        cards = client.get(manage).json()["items"]
        assert len(cards) == 1
        return cards[0]

    card = current_card()
    assert card["version"] == 3
    assert card["product_id"] is None
    assert (card["price"], card["stock"], card["stock_unit"]) == ("10.00", "1.200", "kg")
    first, second = [photo["photo_id"] for photo in card["photos"]]
    assert first != second
    assert card["photo_url"] == card["photos"][0]["url"]
    for photo in card["photos"]:
        assert "X-Amz-Signature" in parse_qs(urlsplit(photo["url"]).query)

    order_patch = {"expected_version": 3, "idempotency_key": "reorder", "order": [second, first]}
    error_is(client.patch(gallery, json={**order_patch, "primary": second}), 422, "VALIDATION_ERROR")
    error_is(client.patch(gallery, json={**order_patch, "order": [first, first]}), 422, "VALIDATION_ERROR")
    reordered = client.patch(gallery, json=order_patch)
    assert reordered.status_code == 200, reordered.text
    card = current_card()
    assert [photo["photo_id"] for photo in card["photos"]] == [second, first]
    assert [photo["sort_order"] for photo in card["photos"]] == [0, 1]
    assert [photo["is_primary"] for photo in card["photos"]] == [False, True]

    selected = client.patch(gallery, json={"expected_version": 4, "idempotency_key": "new_primary", "primary": second})
    assert selected.status_code == 200, selected.text
    card = current_card()
    assert card["photo_url"] == card["photos"][0]["url"]
    old_read = client.get(endpoint(pilot, "offers")).json()["items"][0]["photo_url"]
    assert urlsplit(old_read).path == urlsplit(card["photo_url"]).path
    removed = client.patch(gallery, json={"expected_version": 5, "idempotency_key": "remove_primary", "remove": second})
    assert removed.status_code == 200, removed.text
    photo, = current_card()["photos"]
    assert (photo["photo_id"], photo["is_primary"]) == (first, True)
    assert len(storage.put_keys) == len(storage.objects) == 2
    history = client.get(f"{manage}/history").json()["items"]
    assert {entry["event_type"] for entry in history} == {"PRODUCT_CREATED", "PRICE_CHANGED", "PRODUCT_UPDATED"}
    assert "private-pilot" not in json.dumps(history) and "X-Amz-" not in json.dumps(history)


def test_manage_status_and_history_require_current_actor_scope(client, pilot):
    manage = endpoint(pilot, "manage")
    page = client.get(manage)
    assert page.status_code == 200, page.text
    assert (page.json()["status"], page.json()["version"]) == ("ACTIVE", 1)
    route = f"{manage}/status"
    pause = {"status": "PAUSED", "expected_version": 1, "idempotency_key": "pause"}
    for _ in range(2):
        response = client.patch(route, json=pause)
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
    stale = {"status": "ARCHIVED", "expected_version": 1, "idempotency_key": "archive"}
    error_is(client.patch(route, json=stale), 409, "VERSION_CONFLICT")
    archived = client.patch(route, json={**stale, "expected_version": 2})
    assert archived.status_code == 200, archived.text
    page = client.get(manage).json()
    assert (page["status"], page["version"]) == ("ARCHIVED", 3)
    history = client.get(f"{manage}/history").json()["items"]
    assert [(entry["event_type"], entry["offer_id"], entry["new_value"]) for entry in history] == [
        ("CATALOG_STATUS_CHANGED", None, "ARCHIVED"), ("CATALOG_STATUS_CHANGED", None, "PAUSED"),
    ]

    error_is(client.patch(route, json=pause, headers={"Authorization": "Bearer invalid"}), 401, "UNAUTHENTICATED")
    error_is(client.get(manage, headers={"X-Prilavok-Telegram-User-Id": "invalid"}), 401, "UNAUTHENTICATED")
    error_is(client.get(manage, headers={"X-Prilavok-Telegram-User-Id": str(TELEGRAM_ID + 1)}), 403, "ACCESS_DENIED")
    with SessionLocal.begin() as writer:
        writer.execute(text("UPDATE PrilavokGrant SET revoked_at = UTC_TIMESTAMP(6) WHERE seller_id = :id"), {
            "id": pilot[0],
        })
    error_is(client.patch(route, json=pause), 403, "ACCESS_DENIED")
    error_is(client.get(f"{manage}/history"), 403, "ACCESS_DENIED")


def test_manage_failed_gallery_batch_keeps_legacy_photo_and_recovers_without_duplicates(client, pilot, storage):
    saved = client.post(endpoint(pilot, "submissions"), files=multipart(fixture_manifest(pilot)))
    assert saved.status_code == 201, saved.text
    offer_id = saved.json()["items"][0]["offer_id"]
    manage = endpoint(pilot, "manage")
    route = f"{manage}/offers/{offer_id}/photos"
    files = multipart({"idempotency_key": "gallery_recover", "expected_version": 1})
    original_keys = set(storage.objects)

    def fail_last_photo(key):
        if "/manage-" in key and key.endswith("/photo_2.png"):
            raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "PutObject")

    storage.before_put = fail_last_photo
    error_is(client.post(route, files=files), 503, "TEMPORARY_FAILURE")
    card = client.get(manage).json()["items"][0]
    assert card["version"] == 1
    assert [photo["photo_id"] for photo in card["photos"]] == ["legacy"]
    assert original_keys < set(storage.objects)
    assert not client.get(f"{manage}/history", params={"offer_id": offer_id}).json()["items"]

    storage.before_put = lambda key: None
    for _ in range(2):
        retried = client.post(route, files=files)
        assert retried.status_code == 200, retried.text
        assert retried.json() == {"offer_id": offer_id}

    updated = client.get(manage).json()["items"][0]
    assert updated["version"] == 2
    assert [photo["is_primary"] for photo in updated["photos"]] == [True, False, False]
    assert updated["photos"][0]["photo_id"] == "legacy"
    assert urlsplit(updated["photo_url"]).path == urlsplit(card["photo_url"]).path
    assert len(set(storage.objects) - original_keys) == 2
    assert sum("/manage-" in key and key.endswith("/photo_1.png") for key in storage.put_keys) == 1
    assert len(client.get(f"{manage}/history", params={"offer_id": offer_id}).json()["items"]) == 1


def test_manage_same_key_race_replays_after_catalog_lock(client, pilot, storage):
    starting_upload = Event()
    release_upload = Event()
    route = endpoint(pilot, "manage/offers")
    files = multipart({"idempotency_key": "same_create", "name": "Яблоки"}, {"photo_1": SUCCESS["photos"]["photo_1"]})

    def hold_upload(_key):
        starting_upload.set()
        assert release_upload.wait(5), "the concurrent request did not release the photo upload"

    storage.before_put = hold_upload
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(client.post, route, files=files)
        try:
            assert starting_upload.wait(5), "the first request never reached photo storage"
            error_is(client.post(route, files=files), 503, "TEMPORARY_FAILURE")
        finally:
            release_upload.set()
        created = first.result(timeout=5)
    assert created.status_code == 201, created.text

    replay = client.post(route, files=files)
    assert replay.status_code == 200, replay.text
    assert replay.json() == created.json()
    items = client.get(endpoint(pilot, "manage")).json()["items"]
    assert [item["offer_id"] for item in items] == [created.json()["offer_id"]]
    assert len(storage.put_keys) == 1


def test_manage_large_gallery_retry_reaches_missing_tail(client, pilot, storage, monkeypatch):
    route = endpoint(pilot, "manage/offers")
    photos = {f"photo_{index}": SUCCESS["photos"]["photo_1"] for index in range(1, 51)}
    files = multipart({"idempotency_key": "large_retry", "name": "Яблоки"}, photos)

    def fail_last_photo(key):
        if key.endswith("/photo_50.png"):
            raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "PutObject")

    storage.before_put = fail_last_photo
    error_is(client.post(route, files=files), 503, "TEMPORARY_FAILURE")
    assert len(storage.objects) == 49
    storage.before_put = lambda key: None
    get_object = storage.get_object

    def slow_check(**kwargs):
        sleep(0.10)
        return get_object(**kwargs)

    monkeypatch.setattr(storage, "get_object", slow_check)
    monkeypatch.setattr("app.api.v1.prilavok_catalog.PROCESSING_SECONDS", 3.0)
    monkeypatch.setattr(PrilavokPhotoStorage, "connect_timeout", 0.01)
    monkeypatch.setattr(PrilavokPhotoStorage, "read_timeout", 0.01)
    saved = client.post(route, files=files)
    assert saved.status_code == 201, saved.text
    card, = client.get(endpoint(pilot, "manage")).json()["items"]
    assert card["offer_id"] == saved.json()["offer_id"]
    assert len(card["photos"]) == 50
    assert len(set(storage.put_keys)) == 50 and len(storage.put_keys) == 51


@pytest.mark.parametrize("operation", ["create", "add_photos"])
@pytest.mark.parametrize("grant_scope", ["direct", "market"])
def test_manage_rejects_revoke_committed_during_private_upload(client, pilot, storage, operation, grant_scope):
    seller_id = pilot[0]
    market_id = None
    if grant_scope == "market":
        with SessionLocal.begin() as writer:
            market_id = insert(writer, "INSERT INTO Market (name, address) VALUES ('PRL race', 'Fixture')")
            writer.execute(text("UPDATE PrilavokSellerMarket SET market_id = :market WHERE seller_id = :seller"), {
                "market": market_id, "seller": seller_id,
            })
            writer.execute(text("""
                UPDATE PrilavokGrant SET seller_id = NULL, market_id = :market WHERE seller_id = :seller
            """), {"market": market_id, "seller": seller_id})
    try:
        manage = endpoint(pilot, "manage")
        if operation == "create":
            route = f"{manage}/offers"
            manifest = {"idempotency_key": "revoke_during_upload", "name": "Апельсины"}
        else:
            saved = client.post(endpoint(pilot, "submissions"), files=multipart(fixture_manifest(pilot)))
            assert saved.status_code == 201, saved.text
            offer_id = saved.json()["items"][0]["offer_id"]
            route = f"{manage}/offers/{offer_id}/photos"
            manifest = {"idempotency_key": "revoke_during_upload", "expected_version": 1}
        before = client.get(manage).json()
        files = multipart(manifest, {"photo_1": SUCCESS["photos"]["photo_1"]})
        upload_started = Event()
        finish_upload = Event()

        def hold_upload(_key):
            upload_started.set()
            assert finish_upload.wait(4), "revocation did not finish during photo upload"

        storage.before_put = hold_upload
        grant_filter = "market_id = :target" if market_id else "seller_id = :target"
        target = market_id or seller_id
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.post, route, files=files)
            try:
                assert upload_started.wait(4), "request never reached photo storage"
                with SessionLocal.begin() as writer:
                    writer.execute(text(f"""
                        UPDATE PrilavokGrant SET revoked_at = UTC_TIMESTAMP(6) WHERE {grant_filter}
                    """), {"target": target})
            finally:
                finish_upload.set()
            error_is(pending.result(timeout=5), 403, "ACCESS_DENIED")
        error_is(client.post(route, files=files), 403, "ACCESS_DENIED")

        with SessionLocal.begin() as writer:
            writer.execute(text(f"UPDATE PrilavokGrant SET revoked_at = NULL WHERE {grant_filter}"), {"target": target})
        after = client.get(manage).json()
        assert after["version"] == before["version"]
        assert [(item["offer_id"], item["version"], len(item["photos"])) for item in after["items"]] == [
            (item["offer_id"], item["version"], len(item["photos"])) for item in before["items"]
        ]
        assert client.get(f"{manage}/history").json()["items"] == []
        storage.before_put = lambda key: None
        uploaded_keys = storage.put_keys.copy()
        retry = client.post(route, files=files)
        assert retry.status_code == (201 if operation == "create" else 200), retry.text
        assert storage.put_keys == uploaded_keys
    finally:
        if market_id:
            with SessionLocal.begin() as writer:
                writer.execute(text("""
                    UPDATE PrilavokGrant SET seller_id = :seller, market_id = NULL WHERE market_id = :market
                """), {"seller": seller_id, "market": market_id})
                writer.execute(text("UPDATE PrilavokSellerMarket SET market_id = NULL WHERE seller_id = :seller"), {
                    "seller": seller_id,
                })
                writer.execute(text("DELETE FROM Market WHERE id = :market"), {"market": market_id})


def test_manage_busy_grant_returns_retryable_failure_and_leaves_catalog_unchanged(client, pilot, storage):
    manage = endpoint(pilot, "manage")
    files = multipart({"idempotency_key": "busy_grant", "name": "Яблоки"}, {"photo_1": SUCCESS["photos"]["photo_1"]})
    with SessionLocal() as revoker:
        revoker.execute(text("UPDATE PrilavokGrant SET revoked_at = UTC_TIMESTAMP(6) WHERE seller_id = :seller"), {
            "seller": pilot[0],
        })
        error_is(client.post(f"{manage}/offers", files=files), 503, "TEMPORARY_FAILURE")
    page = client.get(manage).json()
    assert (page["version"], page["items"]) == (1, [])
    assert client.get(f"{manage}/history").json()["items"] == []
    saved = client.post(f"{manage}/offers", files=files)
    assert saved.status_code == 201, saved.text
    assert len(storage.put_keys) == 1


def test_manage_distinct_sellers_can_mutate_while_an_upload_is_waiting(client, pilot, storage):
    with SessionLocal.begin() as writer:
        user_id = insert(writer, "INSERT INTO users (name) VALUES ('Separate PRL seller')")
        other_seller_id = insert(writer, "INSERT INTO Seller (user_id) VALUES (:user)", user=user_id)
        writer.execute(text("""
            INSERT INTO PrilavokSellerMarket (seller_id, confirmed_by, confirmed_at)
            SELECT :other_seller, confirmed_by, UTC_TIMESTAMP(6) FROM PrilavokSellerMarket WHERE seller_id = :seller
        """), {"other_seller": other_seller_id, "seller": pilot[0]})
        writer.execute(text("INSERT INTO PrilavokGrant (seller_id, telegram_user_id) VALUES (:seller, :actor)"), {
            "seller": other_seller_id, "actor": TELEGRAM_ID,
        })

    started = Event()
    release = Event()

    def hold_upload(_key):
        started.set()
        assert release.wait(5), "the separate seller did not complete during the first upload"

    try:
        storage.before_put = hold_upload
        files = multipart({"idempotency_key": "separate_scope", "name": "Яблоки"}, {"photo_1": SUCCESS["photos"]["photo_1"]})
        with ThreadPoolExecutor(max_workers=2) as executor:
            original = executor.submit(client.post, endpoint(pilot, "manage/offers"), files=files)
            try:
                assert started.wait(5), "the first request never reached photo storage"
                other = executor.submit(
                    client.patch, endpoint((other_seller_id,), "manage/status"),
                    json={"status": "PAUSED", "expected_version": 1, "idempotency_key": "separate_scope"},
                )
                changed = other.result(timeout=3)
                assert changed.status_code == 200, changed.text
            finally:
                release.set()
            saved = original.result(timeout=5)
        assert saved.status_code == 201, saved.text
        assert client.get(endpoint(pilot, "manage")).json()["status"] == "ACTIVE"
        assert client.get(endpoint((other_seller_id,), "manage")).json()["status"] == "PAUSED"
    finally:
        with SessionLocal.begin() as writer:
            for table in ("PrilavokCatalogOperation", "PrilavokGrant", "PrilavokSellerMarket"):
                writer.execute(text(f"DELETE FROM {table} WHERE seller_id = :seller"), {"seller": other_seller_id})
            writer.execute(text("DELETE FROM Seller WHERE id = :seller"), {"seller": other_seller_id})
            writer.execute(text("DELETE FROM users WHERE id_user = :user"), {"user": user_id})

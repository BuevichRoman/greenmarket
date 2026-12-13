import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from app.admin.admin_activation import issue_admin_activation_code
from app.core.config import settings
from app.infrastructure.database import get_session
from app.infrastructure.repositories.prilavok_catalog_repository import (
    PrilavokCatalogRepository,
    PrilavokOfferInput,
)
from app.main import app

ADMIN = "/api/v1/admin"
ACCESS = f"{ADMIN}/prilavok/access"
SELLERS = "/api/v1/prilavok/sellers"
MARKETS = "/api/v1/prilavok/markets"
SERVICE_TOKEN = "test-prilavok-service"
FIXTURE_PATH = Path(__file__).resolve().parents[2] / "docs/superpowers/fixtures/prilavok-v1/cases.json"
CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
ACTORS = CASES["actors"]
ACCESS_CASES = CASES["access_cases"]


def insert(session, query, **params):
    return session.execute(text(query), params).lastrowid


def user(session, name):
    return insert(session, "INSERT INTO users (name) VALUES (:name)", name=name)


def admin_id(session, name):
    return insert(session, "INSERT INTO Administrator (user_id) VALUES (:id)", id=user(session, name))


def activate_admin(client, session, admin):
    code = issue_admin_activation_code(admin, session=session)
    response = client.post(f"{ADMIN}/activate", json={"activation_code": code})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def bot(actor, token=SERVICE_TOKEN):
    return {
        "Authorization": f"Bearer {token}",
        "X-Prilavok-Telegram-User-Id": str(ACTORS[actor]["telegram_user_id"]),
    }


def set_market(client, headers, seller, market):
    return client.put(f"{ADMIN}/prilavok/sellers/{seller}/market", json={"market_id": market}, headers=headers)


def grants(client, headers, **filters):
    return client.get(ACCESS, params=filters, headers=headers)


def grant(client, headers, actor, **target):
    return client.post(ACCESS, json={"telegram_user_id": ACTORS[actor]["telegram_user_id"], **target}, headers=headers)


def revoke(client, headers, grant_id):
    return client.delete(f"{ACCESS}/{grant_id}", headers=headers)


def error_is(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


@pytest.fixture
def client(committing_session, monkeypatch):
    def session_override():
        yield committing_session

    monkeypatch.setitem(settings.__dict__, "prilavok_enabled", True)
    monkeypatch.setitem(settings.__dict__, "prilavok_service_token", SecretStr(SERVICE_TOKEN))
    monkeypatch.setitem(app.dependency_overrides, get_session, session_override)
    with TestClient(app) as test_client:
        yield test_client


def test_seller_list_accepts_a_verified_unlinked_actor(client):
    response = client.get(SELLERS, headers=bot("unlinked"))
    assert response.status_code == 200
    assert response.json() == {"items": [], "next_after": None}


def test_seller_list_can_include_market_address_without_changing_the_default(monkeypatch):
    from dataclasses import make_dataclass

    seller = make_dataclass("SellerLocation", ["seller_id", "name", "market_id", "market_name", "market_address"])(
        101, "Продавец", 10, "Даниловский рынок", "Москва, Мытная улица, 74",
    )
    monkeypatch.setitem(settings.__dict__, "prilavok_enabled", True)
    monkeypatch.setitem(settings.__dict__, "prilavok_service_token", SecretStr(SERVICE_TOKEN))
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: None)
    with patch("app.application.prilavok_access.PrilavokAccess.list_sellers", return_value=[seller]), TestClient(app) as api:
        default = api.get(SELLERS, headers=bot("operator_a"))
        with_address = api.get(SELLERS, params={"include_market_address": True}, headers=bot("operator_a"))

    assert default.status_code == with_address.status_code == 200
    assert "market_address" not in default.json()["items"][0]
    assert with_address.json()["items"][0]["market_address"] == "Москва, Мытная улица, 74"


@pytest.fixture
def pilot(client, committing_session, monkeypatch):
    from app.application.prilavok_access import replace_market_admin_markets

    session = committing_session
    market_ids = {
        row["market_id"]: insert(
            session, "INSERT INTO Market (name, address) VALUES (:name, 'Pilot')", name=row["name"]
        )
        for row in CASES["markets"]
    }
    monkeypatch.setattr(settings, "prilavok_market_currencies", {
        market_ids[row["market_id"]]: row["currency"] for row in CASES["markets"]
    })
    seller_ids = {
        row["seller_id"]: insert(
            session, "INSERT INTO Seller (user_id, access_token) VALUES (:user, :token)",
            user=user(session, row["name"]), token=f"prl03a-seller-{row['seller_id']}",
        )
        for row in CASES["sellers"]
    }
    admins = {name: admin_id(session, name) for name in ("admin_gm", "admin_a", "admin_b")}
    for name in ("admin_a", "admin_b"):
        replace_market_admin_markets(session, admins[name], [market_ids[i] for i in ACTORS[name]["market_ids"]])
    gm, admin_a, admin_b = (activate_admin(client, session, admins[name]) for name in admins)
    for row in CASES["sellers"]:
        response = set_market(client, gm, seller_ids[row["seller_id"]], market_ids[row["market_id"]])
        assert response.json() == {
            "seller_id": seller_ids[row["seller_id"]], "market_id": market_ids[row["market_id"]],
        }
    grant_ids = {}
    for actor, data in ACTORS.items():
        if "telegram_user_id" not in data:
            continue
        if "seller_id" in data:
            response = grant(client, gm, actor, seller_id=seller_ids[data["seller_id"]])
            assert response.status_code == 201
            grant_ids[actor] = response.json()["grant_id"]
        for market in data.get("market_ids", []):
            response = grant(client, gm, actor, market_id=market_ids[market])
            assert response.status_code == 201
            grant_ids[actor, market] = response.json()["grant_id"]
    return market_ids, seller_ids, admins, gm, admin_a, admin_b, grant_ids


def read_catalog(client, seller_id, actor):
    return client.get(f"{SELLERS}/{seller_id}/offers", headers=bot(actor))


def test_market_admin_registers_seller_without_platform_account(client, pilot, committing_session):
    markets, sellers, _, gm, admin_a, admin_b, _ = pilot
    path = f"{ADMIN}/prilavok/sellers"
    payload = {
        "market_id": markets[10],
        "name": "  Овощная лавка  ",
        "request_id": "d4c08277-1369-49d5-8338-8f66d576e5dc",
    }

    listed = client.get(f"{ADMIN}/prilavok/markets", headers=admin_a).json()["items"]
    assert [market["market_id"] for market in listed] == [markets[10]]
    error_is(client.post(path, json=payload), 401, "UNAUTHENTICATED")
    error_is(client.post(path, json=payload, headers=admin_b), 403, "ACCESS_DENIED")
    error_is(client.post(path, json={**payload, "name": "   "}, headers=admin_a), 422, "VALIDATION_ERROR")
    count_users = text("SELECT COUNT(*) FROM users")
    count_sellers = text("SELECT COUNT(*) FROM Seller")
    before = [committing_session.scalar(query) for query in (count_users, count_sellers)]

    response = client.post(path, json=payload, headers=admin_a)
    assert response.status_code == 200, response.text
    seller = response.json()
    seller_id = seller["seller_id"]
    assert 2**52 <= seller_id < 2**53
    assert seller["name"] == "Овощная лавка"
    assert seller["market_id"] == markets[10]
    assert client.post(path, json=payload, headers=admin_a).json() == seller
    error_is(client.post(path, json={**payload, "name": "Другая лавка"}, headers=admin_a), 409, "REQUEST_CONFLICT")
    assert [committing_session.scalar(query) for query in (count_users, count_sellers)] == before

    visible = client.get(SELLERS, headers=bot("operator_a")).json()["items"]
    assert [row["seller_id"] for row in visible if row["name"] == seller["name"]] == [seller_id]
    assert sellers[101] in {row["seller_id"] for row in visible}
    assert read_catalog(client, seller_id, "operator_a").status_code == 200
    error_is(read_catalog(client, seller_id, "operator_b"), 403, "ACCESS_DENIED")

    with patch("app.api.v1.prilavok_manage.SessionLocal", return_value=nullcontext(committing_session)):
        created = client.post(
            f"{SELLERS}/{seller_id}/manage/offers", headers=bot("operator_a"),
            files={"manifest": (
                "manifest.json", json.dumps({"name": "Томаты", "idempotency_key": "new-market-seller"}),
                "application/json",
            )},
        )
    assert created.status_code == 201, created.text
    assert [offer["name"] for offer in read_catalog(client, seller_id, "operator_a").json()["items"]] == ["Томаты"]
    assert grant(client, admin_a, "seller_a1", seller_id=seller_id).status_code == 201
    assert read_catalog(client, seller_id, "seller_a1").status_code == 200
    error_is(grant(client, admin_b, "unlinked", seller_id=seller_id), 403, "ACCESS_DENIED")

    committing_session.execute(text("UPDATE Market SET is_active = FALSE WHERE id = :id"), {"id": markets[10]})
    error_is(client.post(path, json={**payload, "request_id": "62d5c781-334e-44a7-ae52-41663b66417a"},
                         headers=gm), 403, "ACCESS_DENIED")
    error_is(read_catalog(client, seller_id, "operator_a"), 403, "ACCESS_DENIED")


def test_rename_seller_is_scoped_and_preserves_registration_and_access(client, pilot, committing_session):
    markets, sellers, _, gm, admin_a, admin_b, _ = pilot
    path = f"{ADMIN}/prilavok/sellers"
    payload = {"market_id": markets[10], "name": "Лавка", "request_id": "f1b46c62-2ee6-45fa-80ba-4a56e6bf1c26"}
    seller = client.post(path, headers=admin_a, json=payload).json()
    seller_id = seller["seller_id"]
    url = f"{path}/{seller_id}"
    name = {"name": "  Овощная лавка  "}

    error_is(client.patch(url, json=name), 401, "UNAUTHENTICATED")
    error_is(client.patch(url, headers=admin_b, json=name), 403, "ACCESS_DENIED")
    error_is(client.patch(f"{path}/{2**53 - 1}", headers=gm, json=name), 404, "NOT_FOUND")
    for invalid in ({}, {"name": "  "}, {"name": None}, {"name": "я" * 201}, {**name, "market_id": markets[10]}):
        error_is(client.patch(url, headers=admin_a, json=invalid), 422, "VALIDATION_ERROR")

    for headers in (admin_a, gm):
        response = client.patch(url, headers=headers, json=name)
        assert response.status_code == 200, response.text
        assert response.json() == {"seller_id": seller_id, "name": "Овощная лавка"}
    assert client.post(path, headers=admin_a, json=payload).json() == seller
    visible = client.get(SELLERS, headers=bot("operator_a")).json()["items"]
    assert [row["name"] for row in visible if row["seller_id"] == seller_id] == ["Овощная лавка"]
    assert read_catalog(client, seller_id, "operator_a").status_code == 200

    platform_id = sellers[101]
    account = text("SELECT u.name FROM users u JOIN Seller s ON s.user_id = u.id_user WHERE s.id = :id")
    original = committing_session.scalar(account, {"id": platform_id})
    assert client.patch(f"{path}/{platform_id}", headers=admin_a, json=name).status_code == 200
    assert committing_session.scalar(account, {"id": platform_id}) == original
    visible = client.get(SELLERS, headers=bot("seller_a1")).json()["items"]
    assert [row["name"] for row in visible if row["seller_id"] == platform_id] == ["Овощная лавка"]
    committing_session.execute(text("UPDATE Market SET is_active = FALSE WHERE id = :id"), {"id": markets[10]})
    error_is(client.patch(url, headers=admin_a, json=name), 403, "ACCESS_DENIED")


def test_market_list_includes_only_active_market_grants_even_without_sellers(client, pilot, committing_session):
    market_ids, _, _, gm, _, _, _ = pilot
    empty = insert(committing_session, "INSERT INTO Market (name, address) VALUES ('Empty', 'Agadir')")
    inactive = insert(committing_session, "INSERT INTO Market (name, address) VALUES ('Closed', 'Agadir')")
    empty_grant = grant(client, gm, "operator_a", market_id=empty).json()["grant_id"]
    assert grant(client, gm, "operator_a", market_id=inactive).status_code == 201
    committing_session.execute(text("UPDATE Market SET is_active = FALSE WHERE id = :id"), {"id": inactive})

    error_is(client.get(MARKETS), 401, "UNAUTHENTICATED")
    first = client.get(MARKETS, params={"limit": 1}, headers=bot("operator_a"))
    assert first.status_code == 200
    assert [market["market_id"] for market in first.json()["items"]] == [market_ids[10]]
    second = client.get(MARKETS, params={"after_id": first.json()["next_after"]}, headers=bot("operator_a"))
    assert second.json() == {
        "items": [{"market_id": empty, "market_name": "Empty", "market_address": "Agadir"}],
        "next_after": None,
    }
    assert client.get(MARKETS, headers=bot("seller_a1")).json() == {"items": [], "next_after": None}
    assert revoke(client, gm, empty_grant).status_code == 204
    current = client.get(MARKETS, headers=bot("operator_a")).json()
    assert [market["market_id"] for market in current["items"]] == [market_ids[10]]
    assert len(client.get(SELLERS, headers=bot("operator_a")).json()["items"]) > 0


def catalog_offer_ids(client, seller_id, actor):
    response = read_catalog(client, seller_id, actor)
    assert response.status_code == 200, response.text
    return [offer["offer_id"] for offer in response.json()["items"]]


def test_price_patch_uses_seller_and_market_grants_and_hides_other_offers(client, pilot, committing_session):
    _, sellers, _, gm, _, _, grants_by_actor = pilot
    ours, theirs = sellers[101], sellers[103]
    success = CASES["gm_success"]
    repo = PrilavokCatalogRepository(committing_session)
    offer_ids = []
    for seller in (ours, theirs):
        submission = repo.reserve_submission(
            seller_id=seller, submission_id=success["manifest"]["submission_id"],
            telegram_user_id=ACTORS["operator_ab"]["telegram_user_id"], fingerprint=success["expected_fingerprint"],
        )
        offer_ids.append(repo.save_offers(submission, [PrilavokOfferInput("price-scope", "Berries")])[0].offer_id)
    own_id, foreign_id = offer_ids
    path = f"{SELLERS}/{ours}/offers/{own_id}/price"
    body = {"price": "7", "currency": "MAD"}
    error_is(client.patch(path, json=body), 401, "UNAUTHENTICATED")
    error_is(client.patch(path, json=body, headers=bot("operator_b")), 403, "ACCESS_DENIED")
    error_is(client.patch(
        f"{SELLERS}/{ours}/offers/{foreign_id}/price", json=body, headers=bot("operator_ab"),
    ), 404, "NOT_FOUND")
    error_is(client.patch(
        f"{SELLERS}/{theirs}/offers/{foreign_id}/price", json=body, headers=bot("seller_a1"),
    ), 403, "ACCESS_DENIED")
    assert client.patch(path, json=body, headers=bot("seller_a1")).json()["price"] == "7.00"
    assert client.patch(path, json={"price": "8"}, headers=bot("operator_a")).json()["price"] == "8.00"

    assert revoke(client, gm, grants_by_actor["operator_a", 10]).status_code == 204
    error_is(client.patch(path, json={"price": "9"}, headers=bot("operator_a")), 403, "ACCESS_DENIED")
    assert revoke(client, gm, grants_by_actor["seller_a1"]).status_code == 204
    error_is(client.patch(path, json={"price": "9"}, headers=bot("seller_a1")), 403, "ACCESS_DENIED")
    assert read_catalog(client, ours, "operator_ab").json()["items"][0]["price"] == "8.00"
    assert read_catalog(client, theirs, "operator_ab").json()["items"][0]["price"] is None


def test_manage_write_checks_market_operator_scope_and_offer_owner(client, pilot, committing_session):
    _, sellers, _, gm, _, _, grants_by_actor = pilot
    own_seller, foreign_seller = sellers[101], sellers[103]
    repo = PrilavokCatalogRepository(committing_session)
    sample = CASES["gm_success"]
    ids = []
    for seller_id in (own_seller, foreign_seller):
        submission = repo.reserve_submission(
            seller_id=seller_id, submission_id=sample["manifest"]["submission_id"],
            telegram_user_id=ACTORS["operator_ab"]["telegram_user_id"], fingerprint=sample["expected_fingerprint"],
        )
        offer, = repo.save_offers(submission, [PrilavokOfferInput("scope", "Berries")])
        ids.append(offer.offer_id)
    committing_session.commit()
    own_offer, foreign_offer = ids
    scoped = f"{SELLERS}/{own_seller}/manage"
    body = {"name": "Blueberries", "expected_version": 1, "idempotency_key": "scope_op"}
    error_is(client.patch(f"{scoped}/offers/{own_offer}", json=body, headers=bot("operator_b")), 403, "ACCESS_DENIED")
    error_is(client.patch(f"{scoped}/offers/{foreign_offer}", json=body, headers=bot("operator_ab")), 404, "NOT_FOUND")

    changed = client.patch(f"{scoped}/offers/{own_offer}", json=body, headers=bot("operator_a"))
    assert changed.status_code == 200, changed.text
    assert revoke(client, gm, grants_by_actor["operator_a", 10]).status_code == 204
    error_is(client.patch(f"{scoped}/offers/{own_offer}", json=body, headers=bot("operator_a")), 403, "ACCESS_DENIED")
    assert client.get(scoped, headers=bot("seller_a1")).json()["items"][0]["name"] == "Blueberries"
    assert client.get(f"{SELLERS}/{foreign_seller}/manage", headers=bot("operator_ab")).json()["items"][0]["name"] == "Berries"


def test_fixture_areas_union_deduplication_and_cursor(client, pilot, committing_session):
    markets, sellers, _, gm, *_ = pilot
    address = "Москва, Мытная улица, 74"
    committing_session.execute(text("UPDATE Market SET address=:address WHERE id=:market_id"),
                               {"address": address, "market_id": markets[10]})
    assert grant(client, gm, "operator_ab", seller_id=sellers[101]).status_code == 201
    for actor, expected in ACCESS_CASES["initial_visible_sellers"].items():
        response = client.get(SELLERS, headers=bot(actor))
        assert response.status_code == 200
        assert [item["seller_id"] for item in response.json()["items"]] == [sellers[i] for i in expected]
    page = client.get(SELLERS, params={"limit": 1}, headers=bot("operator_ab")).json()
    assert page == {
        "items": [{
            "seller_id": sellers[101], "name": CASES["sellers"][0]["name"],
            "market_id": markets[10], "market_name": CASES["markets"][0]["name"], "currency": "MAD",
        }],
        "next_after": sellers[101],
    }
    rest = client.get(SELLERS, params={"after_id": page["next_after"]}, headers=bot("operator_ab")).json()
    assert [item["seller_id"] for item in rest["items"]] == [sellers[102], sellers[103]]
    assert rest["next_after"] is None
    located = client.get(SELLERS, params={"include_market_address": True}, headers=bot("operator_a")).json()
    assert {row["seller_id"] for row in located["items"]} == {sellers[101], sellers[102]}
    assert {row["market_address"] for row in located["items"]} == {address}


def test_profile_edit_move_and_reset_preserve_seller_catalog(client, pilot, committing_session):
    markets, sellers, _, gm, admin_a, admin_b, ids = pilot
    seller = sellers[ACCESS_CASES["confirmed_move"]["seller_id"]]
    success = CASES["gm_success"]
    repo = PrilavokCatalogRepository(committing_session)
    submission = repo.reserve_submission(
        seller_id=seller, submission_id=success["manifest"]["submission_id"],
        telegram_user_id=ACTORS["seller_a1"]["telegram_user_id"], fingerprint=success["expected_fingerprint"],
    )
    saved = repo.save_offers(submission, [
        PrilavokOfferInput(item["draft_item_id"], item["name"]) for item in success["manifest"]["items"]
    ])
    offer_ids = [offer.offer_id for offer in saved]

    assert catalog_offer_ids(client, seller, "seller_a1") == offer_ids
    assert catalog_offer_ids(client, seller, "operator_a") == offer_ids
    assert client.put("/api/v1/seller/profile", json={
        "access_token": "prl03a-seller-101", "market_id": str(markets[20]),
    }).status_code == 200
    assert catalog_offer_ids(client, seller, "operator_a") == offer_ids
    error_is(read_catalog(client, seller, "operator_b"), 403, "ACCESS_DENIED")

    assert set_market(client, gm, seller, markets[20]).json() == {"seller_id": seller, "market_id": markets[20]}
    assert catalog_offer_ids(client, seller, "seller_a1") == offer_ids
    assert catalog_offer_ids(client, seller, "operator_b") == offer_ids
    error_is(read_catalog(client, seller, "operator_a"), 403, "ACCESS_DENIED")
    error_is(revoke(client, admin_a, ids["seller_a1_second"]), 403, "ACCESS_DENIED")
    assert revoke(client, admin_b, ids["seller_a1_second"]).status_code == 204

    assert set_market(client, gm, seller, None).json() == {"seller_id": seller, "market_id": None}
    assert catalog_offer_ids(client, seller, "seller_a1") == offer_ids
    error_is(read_catalog(client, seller, "operator_b"), 403, "ACCESS_DENIED")
    assert client.get(SELLERS, headers=bot("seller_a1")).json()["items"][0] == {
        "seller_id": seller, "name": CASES["sellers"][0]["name"],
        "market_id": None, "market_name": None, "currency": None,
    }


def test_revoking_independent_grants_and_deactivating_market_and_seller(client, pilot):
    markets, sellers, _, gm, admin_a, _, ids = pilot
    seller = sellers[101]
    assert read_catalog(client, seller, "seller_a1_second").status_code == 200
    assert revoke(client, admin_a, ids["seller_a1_second"]).status_code == 204
    error_is(read_catalog(client, seller, "seller_a1_second"), 403, "ACCESS_DENIED")
    assert read_catalog(client, seller, "seller_a1").status_code == 200
    assert revoke(client, gm, ids["operator_ab", 10]).status_code == 204
    error_is(read_catalog(client, seller, "operator_ab"), 403, "ACCESS_DENIED")
    assert read_catalog(client, sellers[103], "operator_ab").status_code == 200

    assert client.put(f"{ADMIN}/markets/{markets[10]}", json={"is_active": False}, headers=gm).status_code == 200
    error_is(read_catalog(client, seller, "operator_a"), 403, "ACCESS_DENIED")
    error_is(grant(client, admin_a, "unlinked", seller_id=seller), 403, "ACCESS_DENIED")
    assert grants(client, admin_a).json() == {"items": [], "next_after": None}
    assert read_catalog(client, seller, "seller_a1").status_code == 200
    assert client.put(f"{ADMIN}/markets/{markets[10]}", json={"is_active": True}, headers=gm).status_code == 200

    assert client.put(f"{ADMIN}/sellers/{seller}/deactivate", headers=gm).status_code == 200
    for actor in ("seller_a1", "operator_a"):
        error_is(read_catalog(client, seller, actor), 403, "ACCESS_DENIED")
        assert seller not in {i["seller_id"] for i in client.get(SELLERS, headers=bot(actor)).json()["items"]}
    error_is(grant(client, admin_a, "unlinked", seller_id=seller), 403, "ACCESS_DENIED")


def test_delegated_grants_follow_fixture_matrix_scope_and_audit(client, pilot, committing_session):
    markets, sellers, admins, gm, admin_a, admin_b, ids = pilot
    headers = {"admin_a": admin_a, "admin_gm": gm, "operator_a": bot("operator_a")}
    before = grants(client, gm).json()
    for case in ACCESS_CASES["admin_cases"]:
        action = case["action"]
        target = case["target_id"]
        caller = headers[case["actor"]]
        actor = case.get("target_telegram_actor")
        if action == "change_seller_market":
            response = set_market(client, caller, sellers[target], markets[20])
        elif action == "grant_seller":
            response = grant(client, caller, actor, seller_id=sellers[target])
        else:
            assert action == "grant_operator"
            response = grant(client, caller, actor, market_id=markets[target])
        assert response.status_code == case["http"], response.text
        if response.status_code == 403:
            assert response.json()["error"]["code"] == "ACCESS_DENIED"
    assert len(grants(client, gm).json()["items"]) == len(before["items"]) + 2
    assert grants(client, admin_b, seller_id=sellers[101]).json() == {"items": [], "next_after": None}
    assert grants(client, admin_a, market_id=markets[10]).json() == {"items": [], "next_after": None}
    page = grants(client, admin_a, limit=1).json()
    assert page["items"][0]["seller_id"] == sellers[101]
    assert page["next_after"] == page["items"][0]["grant_id"]
    tail = grants(client, admin_a, after_id=page["next_after"]).json()
    assert len(tail["items"]) == 2
    assert tail["next_after"] is None
    assert all(item["seller_id"] == sellers[101] and item["market_id"] is None for item in tail["items"])

    grant_id = ids["seller_a1"]
    repeat = grant(client, admin_a, "seller_a1", seller_id=sellers[101], username="updated_name")
    assert repeat.status_code == 200
    assert repeat.json() == {
        "grant_id": grant_id, "telegram_user_id": ACTORS["seller_a1"]["telegram_user_id"],
        "username": "updated_name", "seller_id": sellers[101], "market_id": None, "active": True,
    }
    error_is(revoke(client, admin_b, grant_id), 403, "ACCESS_DENIED")
    error_is(revoke(client, admin_a, ids["operator_a", 10]), 403, "ACCESS_DENIED")
    assert revoke(client, admin_a, grant_id).status_code == 204
    assert revoke(client, admin_a, grant_id).status_code == 204
    [inactive] = grants(client, admin_a, active="false").json()["items"]
    assert inactive["grant_id"] == grant_id
    assert inactive["active"] is False
    reactivation = grant(client, admin_a, "seller_a1", seller_id=sellers[101])
    assert reactivation.status_code == 200
    assert reactivation.json() == {**repeat.json(), "active": True}
    audit = committing_session.execute(text("""
        SELECT operation, admin_id, created_at
        FROM PrilavokGrantAudit WHERE grant_id = :id ORDER BY id
    """), {"id": grant_id}).all()
    assert [(operation, admin) for operation, admin, _ in audit] == [
        ("grant", admins["admin_gm"]), ("rename", admins["admin_a"]),
        ("revoke", admins["admin_a"]), ("reactivate", admins["admin_a"]),
    ]
    assert all(timestamp is not None for _, _, timestamp in audit)


def test_pilot_authentication_flags_validation_and_no_denied_writes(
    client, pilot, committing_session, monkeypatch,
):
    markets, sellers, _, gm, *_ = pilot

    def pilot_state():
        return tuple(
            committing_session.execute(text(f"SELECT * FROM {table} ORDER BY 1, 2")).all()
            for table in (
                "PrilavokGrant", "PrilavokGrantAudit", "PrilavokSellerMarket",
                "PrilavokMarketAdminMarket", "PrilavokSubmission", "PrilavokOffer",
            )
        )

    before = pilot_state()
    seller = sellers[103]
    for method, suffix in (("GET", "offers"), ("GET", "product-suggestions"), ("POST", "submissions")):
        path = f"{SELLERS}/{seller}/{suffix}"
        options = {"files": {"manifest": ("manifest.json", "{}", "application/json")}} if method == "POST" else {}
        if suffix == "product-suggestions":
            options = {"params": {"q": "pilot"}}
        with patch("starlette.requests.Request.stream", side_effect=AssertionError("read before access check")):
            error_is(client.request(method, path, headers=bot("operator_a"), **options), 403, "ACCESS_DENIED")
            error_is(client.request(method, path, headers=bot("unlinked"), **options), 403, "ACCESS_DENIED")
            error_is(client.request(method, path, **options), 401, "UNAUTHENTICATED")
            error_is(client.request(method, path, headers=bot("operator_b", "wrong"), **options), 401, "UNAUTHENTICATED")
            monkeypatch.setattr(settings, "prilavok_enabled", False)
            error_is(client.request(method, path, headers=bot("operator_b"), **options), 404, "PRILAVOK_DISABLED")
            monkeypatch.setattr(settings, "prilavok_enabled", True)
        authorized = client.request(method, path, headers=bot("operator_b"), **options)
        if method == "POST":
            error_is(authorized, 422, "VALIDATION_ERROR")
        else:
            assert authorized.status_code == 200

    error_is(client.get(SELLERS), 401, "UNAUTHENTICATED")
    for value in (b"0", b"900001.0", b"\xb2", b"4503599627370496", b"1" * 250):
        headers = {**bot("seller_a1"), "X-Prilavok-Telegram-User-Id": value}
        error_is(client.get(SELLERS, headers=headers), 401, "UNAUTHENTICATED")
    error_is(client.get(SELLERS, headers={"Authorization": f"Bearer {SERVICE_TOKEN}"}), 401, "UNAUTHENTICATED")

    requests = (
        ("GET", ACCESS, {}),
        ("POST", ACCESS, {"json": {"telegram_user_id": 900004, "seller_id": seller}}),
        ("DELETE", f"{ACCESS}/{pilot[-1]['seller_a1']}", {}),
        ("PUT", f"{ADMIN}/prilavok/sellers/{seller}/market", {"json": {"market_id": markets[10]}}),
    )
    for method, path, options in requests:
        for headers in ({}, bot("seller_a1"), {"Authorization": "Bearer prl03a-seller-101"}):
            error_is(client.request(method, path, headers=headers, **options), 401, "UNAUTHENTICATED")
        monkeypatch.setattr(settings, "prilavok_enabled", False)
        error_is(client.request(method, path, headers=gm, **options), 404, "PRILAVOK_DISABLED")
        monkeypatch.setattr(settings, "prilavok_enabled", True)
    for payload in (
        {"seller_id": seller, "market_id": markets[20]},
        {},
        {"seller_id": seller, "username": "@invalid"},
        {"seller_id": seller, "telegram_user_id": "900004"},
        {"seller_id": 9007199254740992},
    ):
        error_is(client.post(ACCESS, headers=gm, json={
            "telegram_user_id": 900004, **payload,
        }), 422, "VALIDATION_ERROR")
    error_is(grants(client, gm, seller_id=seller, market_id=markets[20]), 422, "VALIDATION_ERROR")
    error_is(grant(client, gm, "unlinked", seller_id=2**53 - 1), 404, "NOT_FOUND")
    error_is(revoke(client, gm, 2**53 - 1), 404, "NOT_FOUND")
    assert pilot_state() == before

    monkeypatch.setattr(settings, "prilavok_enabled", False)
    error_is(client.get(SELLERS, headers=bot("seller_a1")), 404, "PRILAVOK_DISABLED")
    monkeypatch.setattr(settings, "prilavok_enabled", True)
    monkeypatch.setattr(settings, "prilavok_service_token", SecretStr(""))
    error_is(client.get(SELLERS, headers=bot("seller_a1")), 401, "UNAUTHENTICATED")


def test_legacy_admin_route_inventory_and_unchanged_data_after_denials(client, pilot, committing_session, monkeypatch):
    from app.application.prilavok_access import replace_market_admin_markets

    markets, sellers, admins, gm, admin_a, _, _ = pilot
    session = committing_session
    seller = sellers[101]
    onboard_user = user(session, "PRL-03A onboarding")
    group = insert(session, "INSERT INTO ProductGroup (name) VALUES ('PRL-03A legacy group')")
    product = insert(session, "INSERT INTO Product (product_group_id, name) VALUES (:id, 'PRL-03A legacy product')", id=group)
    offer = insert(session, "INSERT INTO SellerProduct (seller_id, seller_name, unit) VALUES (:id, 'PRL-03A legacy offer', 'kg')", id=seller)
    # Template and real URL are kept together so the list can be checked against FastAPI.
    routes = [
        ("GET", "/me", 200, None),
        ("GET", "/sellers", 200, None),
        ("POST", "/sellers", 201, {"user_id": onboard_user}),
        ("PUT", "/sellers/{seller_id}/deactivate", 200, None),
        ("PUT", "/sellers/{seller_id}/activate", 200, None),
        ("POST", "/sellers/{seller_id}/activation-code", 200, None),
        ("DELETE", "/sellers/{seller_id}/activation-code", 204, None),
        ("GET", "/product-groups", 200, None),
        ("POST", "/product-groups", 201, {"name": "PRL-03A new group"}),
        ("PUT", "/product-groups/{group_id}", 200, {"sort_order": 17}),
        ("GET", "/products", 200, None),
        ("POST", "/products", 201, {"name": "PRL-03A new product", "product_group_id": group}),
        ("PUT", "/products/{product_id}", 200, {"description": "Updated by global admin"}),
        ("GET", "/markets", 200, None),
        ("POST", "/markets", 201, {"name": "PRL-03A legacy market", "address": "Local"}),
        ("PUT", "/markets/{market_id}", 200, {"address": "Updated address"}),
        ("GET", "/moderation", 200, None),
        ("PUT", "/moderation/{seller_product_id}", 200, {"product_id": product}),
        ("GET", "/sellers/{seller_id}/profile", 200, None),
        ("PUT", "/sellers/{seller_id}/profile", 200, {"row": "R7"}),
        ("GET", "/profile-changes", 200, None),
    ]
    inventory = {
        (method.upper(), path.removeprefix(ADMIN))
        for path, operations in app.openapi()["paths"].items()
        if path.startswith(f"{ADMIN}/") and not path.startswith(f"{ADMIN}/prilavok/")
        for method in operations
    }
    assert inventory == {(method, path) for method, path, *_ in routes} | {("POST", "/activate")}
    url_params = {
        "seller_id": seller, "group_id": group, "product_id": product,
        "market_id": markets[10], "seller_product_id": offer,
    }

    def legacy_state():
        return tuple(
            session.execute(text(f"SELECT * FROM {table} ORDER BY 1, 2")).all()
            for table in (
                "Administrator", "Market", "Seller", "ProductGroup", "Product", "SellerProduct",
                "SellerProfileChange", "users_prop_items_varchar", "users_prop_items_text",
            )
        )

    for assignments in ([markets[10]], []):
        # The second pass uses the same valid token after the last market is revoked.
        replace_market_admin_markets(session, admins["admin_a"], assignments)
        monkeypatch.setattr(settings, "prilavok_enabled", True)
        if assignments:
            assert grants(client, admin_a).json()["items"]
        else:
            assert grants(client, admin_a).json() == {"items": [], "next_after": None}
            error_is(grant(client, admin_a, "unlinked", seller_id=seller), 403, "ACCESS_DENIED")
        before = legacy_state()
        for enabled in (True, False):
            monkeypatch.setattr(settings, "prilavok_enabled", enabled)
            for method, path, _, payload in routes:
                options = {"json": payload} if payload else {}
                error_is(client.request(method, ADMIN + path.format(**url_params), headers=admin_a, **options),
                         403, "ADMIN_ACCESS_DENIED")
            assert legacy_state() == before

    for method, path, expected, payload in routes:
        options = {"json": payload} if payload else {}
        response = client.request(method, ADMIN + path.format(**url_params), headers=gm, **options)
        assert response.status_code == expected, (method, path, response.text)
    assert legacy_state() != before
    assert session.execute(text("SELECT moderator_id FROM SellerProduct WHERE id = :id"), {
        "id": offer,
    }).scalar_one() == client.get(f"{ADMIN}/me", headers=gm).json()["user_id"]

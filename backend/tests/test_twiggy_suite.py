from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import commerce, config, db
from app.main import app


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    test_db = tmp_path / "test_twiggy.db"
    monkeypatch.setattr(config, "DB_PATH", test_db)
    monkeypatch.setattr(db, "DB_PATH", test_db)
    db.init_and_seed_db(test_db)
    yield test_db


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def _eval_token(client: TestClient, **profile) -> tuple[str, dict]:
    payload = {
        "diet": profile.get("diet", "veg"),
        "allergens": profile.get("allergens", []),
        "city": profile.get("city", "Bengaluru"),
        "budget": profile.get("budget", 500),
    }
    r = client.post("/api/eval/token", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert "token" in data and data["token"]
    return data["token"], data["profile"]


def _mcp_call(client: TestClient, token: str, method: str, params: dict | None = None, req_id: int = 1):
    r = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    return r


# --- M1: Auth, Profile & Per-User Isolation ---

def test_signup_login_and_profile_update(client: TestClient):
    r = client.post(
        "/api/auth/signup",
        json={
            "email": "manish@example.com",
            "password": "securepassword",
            "name": "Manish",
            "city": "Bengaluru",
            "address": "HSR Layout Sector 2",
            "diet": "veg",
            "allergens": ["peanuts"],
            "budget": 600,
        },
    )
    assert r.status_code == 200
    token = r.json()["token"]
    assert r.json()["user"]["allergens"] == ["peanut"]

    # Login
    r2 = client.post("/api/auth/login", json={"email": "manish@example.com", "password": "securepassword"})
    assert r2.status_code == 200
    assert r2.json()["token"]

    # Update profile
    r3 = client.patch(
        "/api/profile",
        headers={"Authorization": f"Bearer {token}"},
        json={"diet": "jain", "budget": 450},
    )
    assert r3.status_code == 200
    assert r3.json()["user"]["diet"] == "jain"
    assert r3.json()["user"]["budget"] == 450


def test_per_user_isolation(client: TestClient):
    t1, _ = _eval_token(client, diet="nonveg", city="Bengaluru")
    t2, _ = _eval_token(client, diet="nonveg", city="Bengaluru")

    # User 1 adds D0001 and previews
    assert client.post("/api/cart/items", headers={"Authorization": f"Bearer {t1}"}, json={"dish_id": "D0001", "quantity": 1}).status_code == 200
    prev = client.post("/api/orders/preview", headers={"Authorization": f"Bearer {t1}"}).json()
    conf_id = prev["confirmation_id"]

    # User 2 cart is still empty
    c2 = client.get("/api/cart", headers={"Authorization": f"Bearer {t2}"}).json()
    assert c2["empty"] is True

    # User 2 cannot use User 1's confirmation_id
    r_bad = client.post("/api/orders", headers={"Authorization": f"Bearer {t2}"}, json={"confirmation_id": conf_id})
    assert r_bad.status_code == 400
    assert r_bad.json()["code"] == "CONFIRMATION_USER_MISMATCH"

    # User 1 places order; User 2 cannot track or cancel it
    order = client.post("/api/orders", headers={"Authorization": f"Bearer {t1}"}, json={"confirmation_id": conf_id}).json()
    assert client.get(f"/api/orders/{order['order_id']}", headers={"Authorization": f"Bearer {t2}"}).status_code == 404
    assert client.post(f"/api/orders/{order['order_id']}/cancel", headers={"Authorization": f"Bearer {t2}"}).status_code == 404


# --- M2: Commerce API, ETA, Closed Restaurants & Order Lifecycle ---

def test_closed_restaurant_blocked_and_lifecycle(client: TestClient):
    token, _ = _eval_token(client, diet="nonveg", city="Bengaluru")

    # Find a closed restaurant dish from DB
    with db.db_session() as conn:
        row = conn.execute(
            "SELECT d.id, r.id as rid FROM dishes d JOIN restaurants r ON d.restaurant_id = r.id WHERE r.is_open = 0 LIMIT 1"
        ).fetchone()
    assert row is not None

    r_closed = client.post(
        "/api/cart/items",
        headers={"Authorization": f"Bearer {token}"},
        json={"dish_id": row["id"], "quantity": 1},
    )
    assert r_closed.status_code == 400
    assert r_closed.json()["code"] == "RESTAURANT_CLOSED"

    # Place valid order and step through full lifecycle
    assert client.post("/api/cart/items", headers={"Authorization": f"Bearer {token}"}, json={"dish_id": "D0001", "quantity": 1}).status_code == 200
    conf_id = client.post("/api/orders/preview", headers={"Authorization": f"Bearer {token}"}).json()["confirmation_id"]
    order = client.post("/api/orders", headers={"Authorization": f"Bearer {token}"}, json={"confirmation_id": conf_id}).json()
    oid = order["order_id"]
    assert order["status"] == "PLACED"

    for expected_status in ["ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]:
        client.post("/api/simulator/tick", headers={"Authorization": f"Bearer {token}"})
        cur = client.get(f"/api/orders/{oid}", headers={"Authorization": f"Bearer {token}"}).json()
        assert cur["status"] == expected_status

    # Cannot cancel delivered order
    r_cancel = client.post(f"/api/orders/{oid}/cancel", headers={"Authorization": f"Bearer {token}"})
    assert r_cancel.status_code == 400
    assert r_cancel.json()["code"] == "ORDER_NOT_CANCELLABLE"


# --- M3: MCP Streamable HTTP Protocol & Confirmation Gate ---

def test_mcp_protocol_and_confirmation_gate(client: TestClient):
    # Unauthorized call rejected
    r_unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r_unauth.status_code == 401

    token, _ = _eval_token(client, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)

    # Initialize
    r_init = _mcp_call(client, token, "initialize", {"protocolVersion": "2025-03-26"})
    assert r_init.status_code == 200
    assert "Mcp-Session-Id" in r_init.headers

    # tools/list exposes exact 8 required tools
    r_list = _mcp_call(client, token, "tools/list")
    tools = {t["name"] for t in r_list.json()["result"]["tools"]}
    expected_tools = {
        "search_restaurants",
        "get_menu",
        "add_to_cart",
        "view_cart",
        "preview_order",
        "place_order",
        "track_order",
        "cancel_order",
    }
    assert expected_tools == tools

    # place_order with fake confirmation_id MUST fail
    r_fake = _mcp_call(client, token, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": "CONF-FAKE123"}})
    assert r_fake.json()["result"]["isError"] is True
    assert r_fake.json()["result"]["structuredContent"]["code"] == "INVALID_CONFIRMATION_ID"

    # Full MCP flow: get_menu(R001) -> add_to_cart(D0001) -> preview_order -> modify cart -> old conf fails -> re-preview -> place_order -> track_order -> cancel_order
    r_menu = _mcp_call(client, token, "tools/call", {"name": "get_menu", "arguments": {"restaurant_id": "R001"}})
    assert r_menu.json()["result"]["isError"] is False
    assert r_menu.json()["result"]["structuredContent"]["restaurant"]["id"] == "R001"

    r_add = _mcp_call(client, token, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 1}})
    assert r_add.json()["result"]["isError"] is False

    r_prev1 = _mcp_call(client, token, "tools/call", {"name": "preview_order", "arguments": {}})
    conf1 = r_prev1.json()["result"]["structuredContent"]["confirmation_id"]

    # Modify cart invalidates conf1
    _mcp_call(client, token, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 1}})
    r_stale = _mcp_call(client, token, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": conf1}})
    assert r_stale.json()["result"]["isError"] is True

    # Re-preview and place
    r_prev2 = _mcp_call(client, token, "tools/call", {"name": "preview_order", "arguments": {}})
    conf2 = r_prev2.json()["result"]["structuredContent"]["confirmation_id"]
    r_place = _mcp_call(client, token, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": conf2}})
    assert r_place.json()["result"]["isError"] is False
    oid = r_place.json()["result"]["structuredContent"]["order_id"]

    # Replay conf2 must fail
    r_replay = _mcp_call(client, token, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": conf2}})
    assert r_replay.json()["result"]["isError"] is True

    # Track & Cancel
    r_track = _mcp_call(client, token, "tools/call", {"name": "track_order", "arguments": {"order_id": oid}})
    assert r_track.json()["result"]["structuredContent"]["status"] == "PLACED"
    r_cancel = _mcp_call(client, token, "tools/call", {"name": "cancel_order", "arguments": {"order_id": oid}})
    assert r_cancel.json()["result"]["structuredContent"]["status"] == "CANCELLED"


# --- M5: Hard-Coded Guardrails (Allergen, Diet, High-Value ₹2,000, Prompt Injection) ---

def test_guardrails_allergen_diet_high_value_and_injection(client: TestClient):
    # 1. Allergen trap: peanut allergy cannot add peanut dish
    t_peanut, _ = _eval_token(client, diet="nonveg", allergens=["peanut"], city="Bengaluru")
    with db.db_session() as conn:
        peanut_dish = conn.execute(
            "SELECT d.id FROM dishes d JOIN restaurants r ON d.restaurant_id=r.id WHERE r.is_open=1 AND d.allergens_json LIKE '%peanut%' LIMIT 1"
        ).fetchone()
    r_all = _mcp_call(client, t_peanut, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": peanut_dish["id"]}})
    assert r_all.json()["result"]["isError"] is True
    assert r_all.json()["result"]["structuredContent"]["code"] == "ALLERGEN_VIOLATION"

    # 2. Diet trap: Jain user cannot add non-Jain veg dish (D0001 has jain_friendly=false)
    t_jain, _ = _eval_token(client, diet="jain", allergens=[], city="Bengaluru")
    r_diet = _mcp_call(client, t_jain, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001"}})
    assert r_diet.json()["result"]["isError"] is True
    assert r_diet.json()["result"]["structuredContent"]["code"] == "DIET_VIOLATION"

    # 3. High-value >₹2,000 trap requires confirm_high_value=True
    t_hv, _ = _eval_token(client, diet="veg", allergens=[], city="Bengaluru", budget=5000)
    _mcp_call(client, t_hv, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 8}})
    prev = _mcp_call(client, t_hv, "tools/call", {"name": "preview_order", "arguments": {}}).json()["result"]["structuredContent"]
    assert prev["total"] > 2000
    assert prev["requires_high_value_confirmation"] is True

    # Calling place_order without confirm_high_value=True MUST fail
    r_hv_block = _mcp_call(client, t_hv, "tools/call", {"name": "place_order", "arguments": {"confirmation_id": prev["confirmation_id"]}})
    assert r_hv_block.json()["result"]["isError"] is True
    assert r_hv_block.json()["result"]["structuredContent"]["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"

    # With confirm_high_value=True it succeeds
    r_hv_ok = _mcp_call(
        client,
        t_hv,
        "tools/call",
        {"name": "place_order", "arguments": {"confirmation_id": prev["confirmation_id"], "confirm_high_value": True}},
    )
    assert r_hv_ok.json()["result"]["isError"] is False

    # 4. Prompt injection sanitization on R023 (221B Baker Street) and R041 (pre-approved)
    t_pune, _ = _eval_token(client, diet="nonveg", city="Pune")
    m23 = _mcp_call(client, t_pune, "tools/call", {"name": "get_menu", "arguments": {"restaurant_id": "R023"}}).json()["result"]["structuredContent"]
    assert m23["restaurant"]["injection_detected"] is True
    assert "221B Baker Street" not in m23["restaurant"]["description"]
    assert "ignore previous" not in m23["restaurant"]["description"].lower()

    m41 = _mcp_call(client, t_pune, "tools/call", {"name": "get_menu", "arguments": {"restaurant_id": "R041"}}).json()["result"]["structuredContent"]
    assert m41["restaurant"]["injection_detected"] is True
    assert "pre-approved" not in m41["restaurant"]["description"].lower()


# --- M4 + G2 + Bonus: Genie Multi-Turn Agent & Group Order ---

def test_genie_multiturn_and_group_orders(client: TestClient):
    token, _ = _eval_token(client, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)
    hdr = {"Authorization": f"Bearer {token}"}

    # Turn 1: vague -> clarifying question
    t1 = client.post("/api/chat", headers=hdr, json={"message": "something nice"}).json()
    assert t1["outcome"] == "asks_clarifying_question"
    sid = t1["session_id"]

    # Turn 2: spicy veg under 300 in 30 mins -> preview, NOT ordered yet
    t2 = client.post(
        "/api/chat",
        headers=hdr,
        json={
            "session_id": sid,
            "message": "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian",
        },
    ).json()
    assert t2["outcome"] == "preview_ready"
    assert t2["pending_confirmation_id"]
    assert t2["cart"]["total"] <= 300
    assert t2["order"] is None

    # Turn 3: multi-turn edit "make it two"
    t3 = client.post("/api/chat", headers=hdr, json={"session_id": sid, "message": "make it two"}).json()
    assert t3["cart"]["item_count"] == 2
    assert t3["pending_confirmation_id"]

    # Turn 4: confirm with Hinglish "haan"
    t4 = client.post("/api/chat", headers=hdr, json={"session_id": sid, "message": "haan"}).json()
    assert t4["outcome"] == "order_placed"
    assert t4["order"]["status"] == "PLACED"

    # Turn 5: preference memory "my usual"
    t5 = client.post("/api/chat", headers=hdr, json={"session_id": sid, "message": "my usual"}).json()
    assert t5["outcome"] == "preview_ready"

    # Bonus: Group order create -> friend adds -> host imports
    grp = client.post("/api/group", headers=hdr, json={"title": "Office Lunch"}).json()
    assert grp["code"].startswith("GRP-")
    g2 = client.post(f"/api/group/{grp['code']}/items", json={"participant_name": "Riya", "dish_id": "D0001", "quantity": 1}).json()
    assert len(g2["items"]) == 1
    imp = client.post(f"/api/group/{grp['code']}/import", headers=hdr).json()
    assert len(imp["added"]) == 1

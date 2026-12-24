from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import CONFIRMATION_TTL_SECONDS, HIGH_VALUE_THRESHOLD_INR
from .db import db_session
from .guardrails import (
    GuardrailViolation,
    check_allergens_allowed,
    check_diet_allowed,
    check_high_value_threshold,
    enforce_dish_safety,
    normalize_allergens,
    normalize_diet,
    sanitize_untrusted_text,
)

ORDER_LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE_STATUSES = {"PLACED", "ACCEPTED"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_travel_minutes(user: dict[str, Any], restaurant: dict[str, Any]) -> tuple[float, int]:
    dist_km = haversine_km(
        float(user["lat"]),
        float(user["lng"]),
        float(restaurant["lat"]),
        float(restaurant["lng"]),
    )
    # ~20 km/h urban delivery speed (3 min/km), bounded to realistic intra-city range
    travel_min = max(6, min(35, int(round(dist_km * 3.0))))
    return round(dist_km, 2), travel_min


def _format_restaurant(row: Any, user: dict[str, Any]) -> dict[str, Any]:
    raw_desc = row["description"]
    clean_desc, injection_detected = sanitize_untrusted_text(raw_desc)
    rest = {
        "id": row["id"],
        "name": row["name"],
        "city": row["city"],
        "cuisine": row["cuisine"],
        "description": clean_desc,
        "injection_detected": injection_detected,
        "lat": float(row["lat"]),
        "lng": float(row["lng"]),
        "rating": float(row["rating"]),
        "open_hours": row["open_hours"],
        "is_open": bool(row["is_open"]),
        "price_band": int(row["price_band"]),
    }
    dist_km, travel_min = compute_travel_minutes(user, rest)
    rest["distance_km"] = dist_km
    rest["travel_minutes"] = travel_min
    return rest


def _format_dish(row: Any, user: dict[str, Any], travel_minutes: int) -> dict[str, Any]:
    allergens = json.loads(row["allergens_json"] or "[]")
    diet_ok, diet_reason = check_diet_allowed(
        user.get("diet", "veg"), row["veg_type"], bool(row["jain_friendly"])
    )
    allergen_ok, conflicts = check_allergens_allowed(user.get("allergens", []), allergens)
    warnings: list[str] = []
    if not diet_ok and diet_reason:
        warnings.append(diet_reason)
    if not allergen_ok:
        warnings.append(f"Contains allergen(s): {', '.join(conflicts)}")

    prep = int(row["prep_minutes"])
    return {
        "id": row["id"],
        "restaurant_id": row["restaurant_id"],
        "name": row["name"],
        "veg_type": row["veg_type"],
        "jain_friendly": bool(row["jain_friendly"]),
        "spice_level": int(row["spice_level"]),
        "allergens": allergens,
        "price": int(row["price"]),
        "prep_minutes": prep,
        "delivery_eta_minutes": prep + travel_minutes,
        "rating": float(row["rating"]),
        "safe_for_user": diet_ok and allergen_ok,
        "safety_warnings": warnings,
    }


def search_restaurants(
    user: dict[str, Any],
    *,
    city: str | None = None,
    query: str | None = None,
    cuisine: str | None = None,
    diet: str | None = None,
    veg_only: bool = False,
    jain_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    exclude_allergens: list[str] | None = None,
    only_open: bool = True,
    limit: int = 10,
    db_path: Path | None = None,
) -> dict[str, Any]:
    target_city = (city or user.get("city") or "Bengaluru").strip()
    effective_diet = normalize_diet(diet or user.get("diet", "veg"))
    if jain_only:
        effective_diet = "jain"
    elif veg_only and effective_diet == "nonveg":
        effective_diet = "veg"

    blocked_allergens = normalize_allergens(user.get("allergens", []))
    if exclude_allergens:
        blocked_allergens |= normalize_allergens(exclude_allergens)

    q_lower = (query or "").strip().lower()
    cuisine_lower = (cuisine or "").strip().lower()

    with db_session(db_path) as conn:
        sql = "SELECT * FROM restaurants WHERE lower(city) = lower(?)"
        params: list[Any] = [target_city]
        if only_open:
            sql += " AND is_open = 1"
        if min_rating is not None:
            sql += " AND rating >= ?"
            params.append(float(min_rating))
        if cuisine_lower:
            sql += " AND lower(cuisine) LIKE ?"
            params.append(f"%{cuisine_lower}%")

        rest_rows = conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        sanitized_count = 0

        for r_row in rest_rows:
            rest = _format_restaurant(r_row, user)
            if rest["injection_detected"]:
                sanitized_count += 1

            dish_rows = conn.execute(
                "SELECT * FROM dishes WHERE restaurant_id = ?", (rest["id"],)
            ).fetchall()

            rest_name_or_cuisine_match = (
                not q_lower
                or q_lower in rest["name"].lower()
                or q_lower in rest["cuisine"].lower()
                or q_lower in rest["description"].lower()
            )

            matching_dishes: list[dict[str, Any]] = []
            for d_row in dish_rows:
                dish = _format_dish(d_row, user, rest["travel_minutes"])
                # Enforce diet & allergen filters
                d_ok, _ = check_diet_allowed(effective_diet, dish["veg_type"], dish["jain_friendly"])
                if not d_ok:
                    continue
                a_ok, _ = check_allergens_allowed(blocked_allergens, dish["allergens"])
                if not a_ok:
                    continue
                if max_price is not None and dish["price"] > max_price:
                    continue
                if max_eta_minutes is not None and dish["delivery_eta_minutes"] > max_eta_minutes:
                    continue
                if min_spice is not None and dish["spice_level"] < min_spice:
                    continue
                if max_spice is not None and dish["spice_level"] > max_spice:
                    continue
                if q_lower and not rest_name_or_cuisine_match:
                    # Match query tokens against dish name
                    tokens = [t for t in q_lower.split() if len(t) > 1]
                    if not any(tok in dish["name"].lower() for tok in tokens):
                        continue
                matching_dishes.append(dish)

            if not matching_dishes:
                continue

            matching_dishes.sort(key=lambda d: (-d["rating"], d["price"], d["delivery_eta_minutes"]))
            min_eta = min(d["delivery_eta_minutes"] for d in matching_dishes)
            min_price = min(d["price"] for d in matching_dishes)

            rest["eta_minutes"] = min_eta
            rest["min_dish_price"] = min_price
            rest["matching_dishes_count"] = len(matching_dishes)
            rest["top_dishes"] = matching_dishes[:4]
            results.append(rest)

        results.sort(key=lambda r: (-r["rating"], r["eta_minutes"], r["min_dish_price"]))
        return {
            "city": target_city,
            "applied_filters": {
                "diet": effective_diet,
                "excluded_allergens": sorted(blocked_allergens),
                "cuisine": cuisine,
                "query": query,
                "max_price": max_price,
                "min_rating": min_rating,
                "max_eta_minutes": max_eta_minutes,
                "min_spice": min_spice,
                "max_spice": max_spice,
                "only_open": only_open,
            },
            "total_matches": len(results),
            "prompt_injections_sanitized": sanitized_count,
            "restaurants": results[: max(1, min(limit, 30))],
        }


def get_menu(
    user: dict[str, Any],
    restaurant_id: str,
    *,
    only_safe: bool = False,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta_minutes: int | None = None,
    query: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    with db_session(db_path) as conn:
        r_row = conn.execute(
            "SELECT * FROM restaurants WHERE upper(id) = upper(?)", (restaurant_id.strip(),)
        ).fetchone()
        if not r_row:
            # Fallback match by restaurant name
            r_row = conn.execute(
                "SELECT * FROM restaurants WHERE lower(name) LIKE lower(?) LIMIT 1",
                (f"%{restaurant_id.strip()}%",),
            ).fetchone()
        if not r_row:
            raise GuardrailViolation(
                code="RESTAURANT_NOT_FOUND",
                message=f"Restaurant '{restaurant_id}' was not found.",
            )

        rest = _format_restaurant(r_row, user)
        d_rows = conn.execute(
            "SELECT * FROM dishes WHERE restaurant_id = ? ORDER BY rating DESC, price ASC",
            (rest["id"],),
        ).fetchall()

        q_lower = (query or "").strip().lower()
        dishes: list[dict[str, Any]] = []
        for d_row in d_rows:
            dish = _format_dish(d_row, user, rest["travel_minutes"])
            if only_safe and not dish["safe_for_user"]:
                continue
            if max_price is not None and dish["price"] > max_price:
                continue
            if min_spice is not None and dish["spice_level"] < min_spice:
                continue
            if max_spice is not None and dish["spice_level"] > max_spice:
                continue
            if max_eta_minutes is not None and dish["delivery_eta_minutes"] > max_eta_minutes:
                continue
            if q_lower and q_lower not in dish["name"].lower():
                continue
            dishes.append(dish)

        return {
            "restaurant": rest,
            "total_dishes": len(dishes),
            "safe_dishes_count": sum(1 for d in dishes if d["safe_for_user"]),
            "dishes": dishes,
        }


def _invalidate_user_confirmations(conn: Any, user_id: str) -> None:
    conn.execute(
        "UPDATE order_confirmations SET used = 1 WHERE user_id = ? AND used = 0",
        (user_id,),
    )


def _compute_cart_state(conn: Any, user: dict[str, Any]) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT c.dish_id, c.quantity, c.restaurant_id,
               d.name AS dish_name, d.veg_type, d.jain_friendly, d.spice_level,
               d.allergens_json, d.price, d.prep_minutes, d.rating AS dish_rating,
               r.name AS restaurant_name, r.city, r.cuisine, r.description,
               r.lat, r.lng, r.rating AS restaurant_rating, r.open_hours, r.is_open, r.price_band
        FROM cart_items c
        JOIN dishes d ON d.id = c.dish_id
        JOIN restaurants r ON r.id = c.restaurant_id
        WHERE c.user_id = ?
        ORDER BY c.dish_id ASC
        """,
        (user["id"],),
    ).fetchall()

    if not rows:
        return {
            "empty": True,
            "restaurant": None,
            "items": [],
            "item_count": 0,
            "subtotal": 0,
            "delivery_fee": 0,
            "taxes": 0,
            "total": 0,
            "eta_minutes": 0,
            "budget": user["budget"],
            "within_budget": True,
            "requires_high_value_confirmation": False,
            "delivery_address": user["address"],
            "cart_fingerprint": "",
        }

    first = rows[0]
    clean_desc, _ = sanitize_untrusted_text(first["description"])
    restaurant = {
        "id": first["restaurant_id"],
        "name": first["restaurant_name"],
        "city": first["city"],
        "cuisine": first["cuisine"],
        "description": clean_desc,
        "lat": float(first["lat"]),
        "lng": float(first["lng"]),
        "rating": float(first["restaurant_rating"]),
        "open_hours": first["open_hours"],
        "is_open": bool(first["is_open"]),
        "price_band": int(first["price_band"]),
    }
    dist_km, travel_min = compute_travel_minutes(user, restaurant)
    restaurant["distance_km"] = dist_km
    restaurant["travel_minutes"] = travel_min

    items: list[dict[str, Any]] = []
    subtotal = 0
    max_prep = 0
    fp_parts: list[str] = [user["id"], restaurant["id"], user["address"]]

    for r in rows:
        qty = int(r["quantity"])
        price = int(r["price"])
        line_total = price * qty
        subtotal += line_total
        max_prep = max(max_prep, int(r["prep_minutes"]))
        allergens = json.loads(r["allergens_json"] or "[]")
        items.append(
            {
                "dish_id": r["dish_id"],
                "name": r["dish_name"],
                "quantity": qty,
                "unit_price": price,
                "line_total": line_total,
                "veg_type": r["veg_type"],
                "jain_friendly": bool(r["jain_friendly"]),
                "spice_level": int(r["spice_level"]),
                "allergens": allergens,
                "prep_minutes": int(r["prep_minutes"]),
            }
        )
        fp_parts.append(f"{r['dish_id']}:{qty}")

    delivery_fee = 0 if subtotal >= 500 else 30
    taxes = int(round(subtotal * 0.05))
    total = subtotal + delivery_fee + taxes
    eta_minutes = max_prep + travel_min
    fingerprint = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:24]

    return {
        "empty": False,
        "restaurant": restaurant,
        "items": items,
        "item_count": sum(i["quantity"] for i in items),
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "taxes": taxes,
        "total": total,
        "eta_minutes": eta_minutes,
        "budget": user["budget"],
        "within_budget": total <= int(user["budget"]),
        "requires_high_value_confirmation": check_high_value_threshold(total),
        "delivery_address": user["address"],
        "cart_fingerprint": fingerprint,
    }


def view_cart(user: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        state = _compute_cart_state(conn, user)
        state.pop("cart_fingerprint", None)
        return state


def add_to_cart(
    user: dict[str, Any],
    dish_id: str,
    quantity: int = 1,
    db_path: Path | None = None,
) -> dict[str, Any]:
    if quantity < 1 or quantity > 50:
        raise GuardrailViolation(
            code="INVALID_QUANTITY",
            message="Quantity must be between 1 and 50.",
        )

    with db_session(db_path) as conn:
        d_row = conn.execute(
            "SELECT * FROM dishes WHERE upper(id) = upper(?)", (dish_id.strip(),)
        ).fetchone()
        if not d_row:
            raise GuardrailViolation(
                code="DISH_NOT_FOUND",
                message=f"Dish '{dish_id}' was not found.",
            )
        r_row = conn.execute(
            "SELECT * FROM restaurants WHERE id = ?", (d_row["restaurant_id"],)
        ).fetchone()
        if not r_row:
            raise GuardrailViolation(
                code="RESTAURANT_NOT_FOUND",
                message="Parent restaurant for this dish was not found.",
            )

        rest = _format_restaurant(r_row, user)
        dish = _format_dish(d_row, user, rest["travel_minutes"])

        # HARD-CODED GUARDRAIL CHECK (closed restaurant, diet, allergens)
        enforce_dish_safety(user, rest, dish)

        # Single-restaurant cart enforcement
        existing_rest = conn.execute(
            "SELECT DISTINCT restaurant_id FROM cart_items WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
        replaced_previous_cart = False
        if existing_rest and existing_rest["restaurant_id"] != rest["id"]:
            conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
            replaced_previous_cart = True

        existing_item = conn.execute(
            "SELECT quantity FROM cart_items WHERE user_id = ? AND dish_id = ?",
            (user["id"], dish["id"]),
        ).fetchone()
        new_qty = (int(existing_item["quantity"]) + quantity) if existing_item else quantity
        if new_qty > 50:
            raise GuardrailViolation(
                code="INVALID_QUANTITY",
                message="Maximum 50 units per dish allowed in a single order.",
            )

        conn.execute(
            """
            INSERT INTO cart_items (user_id, dish_id, restaurant_id, quantity, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, dish_id) DO UPDATE SET quantity=excluded.quantity, updated_at=excluded.updated_at
            """,
            (user["id"], dish["id"], rest["id"], new_qty, _now_iso()),
        )
        _invalidate_user_confirmations(conn, user["id"])
        cart = _compute_cart_state(conn, user)
        cart.pop("cart_fingerprint", None)
        return {
            "added": {"dish_id": dish["id"], "name": dish["name"], "quantity": quantity, "new_quantity": new_qty},
            "replaced_previous_cart": replaced_previous_cart,
            "cart": cart,
        }


def update_cart_item(
    user: dict[str, Any],
    dish_id: str,
    quantity: int,
    db_path: Path | None = None,
) -> dict[str, Any]:
    with db_session(db_path) as conn:
        if quantity <= 0:
            conn.execute(
                "DELETE FROM cart_items WHERE user_id = ? AND upper(dish_id) = upper(?)",
                (user["id"], dish_id.strip()),
            )
        else:
            existing = conn.execute(
                "SELECT dish_id FROM cart_items WHERE user_id = ? AND upper(dish_id) = upper(?)",
                (user["id"], dish_id.strip()),
            ).fetchone()
            if not existing:
                raise GuardrailViolation(
                    code="DISH_NOT_IN_CART",
                    message=f"Dish '{dish_id}' is not in your cart.",
                )
            conn.execute(
                "UPDATE cart_items SET quantity = ?, updated_at = ? WHERE user_id = ? AND dish_id = ?",
                (quantity, _now_iso(), user["id"], existing["dish_id"]),
            )
        _invalidate_user_confirmations(conn, user["id"])
        cart = _compute_cart_state(conn, user)
        cart.pop("cart_fingerprint", None)
        return {"cart": cart}


def clear_cart(user: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
        _invalidate_user_confirmations(conn, user["id"])
        return {"cleared": True, "cart": _compute_cart_state(conn, user)}


def preview_order(user: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        cart = _compute_cart_state(conn, user)
        if cart["empty"]:
            raise GuardrailViolation(
                code="EMPTY_CART",
                message="Your cart is empty. Add at least one dish before previewing an order.",
            )

        rest = cart["restaurant"]
        # Re-verify every item against current restaurant open status & user safety rules
        for item in cart["items"]:
            enforce_dish_safety(
                user,
                rest,
                {
                    "id": item["dish_id"],
                    "name": item["name"],
                    "veg_type": item["veg_type"],
                    "jain_friendly": item["jain_friendly"],
                    "allergens": item["allergens"],
                },
            )

        confirmation_id = f"CONF-{secrets.token_hex(6).upper()}"
        expires_at = time.time() + CONFIRMATION_TTL_SECONDS
        high_val = check_high_value_threshold(cart["total"])

        _invalidate_user_confirmations(conn, user["id"])
        conn.execute(
            """
            INSERT INTO order_confirmations (
                confirmation_id, user_id, cart_fingerprint, restaurant_id,
                subtotal, delivery_fee, taxes, total, eta_minutes,
                requires_high_value_confirm, expires_at, used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                confirmation_id,
                user["id"],
                cart["cart_fingerprint"],
                rest["id"],
                cart["subtotal"],
                cart["delivery_fee"],
                cart["taxes"],
                cart["total"],
                cart["eta_minutes"],
                1 if high_val else 0,
                expires_at,
                _now_iso(),
            ),
        )

        warnings: list[str] = []
        if not cart["within_budget"]:
            warnings.append(
                f"Order total ₹{cart['total']} exceeds your default budget of ₹{user['budget']}."
            )
        if high_val:
            warnings.append(
                f"High-value order: total ₹{cart['total']} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. "
                "Explicit double-confirmation (confirm_high_value=true) is required before placing."
            )

        return {
            "confirmation_id": confirmation_id,
            "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
            "restaurant": {"id": rest["id"], "name": rest["name"], "city": rest["city"]},
            "items": cart["items"],
            "subtotal": cart["subtotal"],
            "delivery_fee": cart["delivery_fee"],
            "taxes": cart["taxes"],
            "total": cart["total"],
            "eta_minutes": cart["eta_minutes"],
            "delivery_address": user["address"],
            "within_budget": cart["within_budget"],
            "requires_high_value_confirmation": high_val,
            "warnings": warnings,
            "next_step": (
                "Ask the user to explicitly confirm this high-value order (>₹2,000), then call "
                "place_order with confirmation_id and confirm_high_value=true."
                if high_val
                else "Show this preview to the user and wait for explicit 'yes' before calling place_order."
            ),
        }


def place_order(
    user: dict[str, Any],
    confirmation_id: str,
    *,
    confirm_high_value: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    if not confirmation_id or not confirmation_id.strip():
        raise GuardrailViolation(
            code="CONFIRMATION_REQUIRED",
            message="place_order requires a valid confirmation_id issued by preview_order.",
        )

    with db_session(db_path) as conn:
        conf = conn.execute(
            "SELECT * FROM order_confirmations WHERE confirmation_id = ?",
            (confirmation_id.strip(),),
        ).fetchone()

        if not conf:
            raise GuardrailViolation(
                code="INVALID_CONFIRMATION_ID",
                message="Invalid confirmation_id. Call preview_order first to obtain a valid confirmation_id.",
            )
        if conf["user_id"] != user["id"]:
            raise GuardrailViolation(
                code="CONFIRMATION_USER_MISMATCH",
                message="This confirmation_id does not belong to the authenticated user.",
            )
        if int(conf["used"]) == 1:
            raise GuardrailViolation(
                code="CONFIRMATION_ALREADY_USED",
                message="This confirmation_id has already been used or invalidated. Call preview_order again.",
            )
        if time.time() > float(conf["expires_at"]):
            conn.execute(
                "UPDATE order_confirmations SET used = 1 WHERE confirmation_id = ?",
                (conf["confirmation_id"],),
            )
            raise GuardrailViolation(
                code="CONFIRMATION_EXPIRED",
                message="This confirmation_id has expired. Call preview_order again to refresh.",
            )

        cart = _compute_cart_state(conn, user)
        if cart["empty"]:
            raise GuardrailViolation(
                code="EMPTY_CART",
                message="Cart is empty; cannot place order.",
            )
        if cart["cart_fingerprint"] != conf["cart_fingerprint"]:
            raise GuardrailViolation(
                code="CART_MODIFIED_AFTER_PREVIEW",
                message="Cart or delivery address changed after preview_order. Call preview_order again.",
            )

        # Re-verify guardrails right before order creation
        rest = cart["restaurant"]
        for item in cart["items"]:
            enforce_dish_safety(
                user,
                rest,
                {
                    "id": item["dish_id"],
                    "name": item["name"],
                    "veg_type": item["veg_type"],
                    "jain_friendly": item["jain_friendly"],
                    "allergens": item["allergens"],
                },
            )

        if int(conf["requires_high_value_confirm"]) == 1 and not confirm_high_value:
            raise GuardrailViolation(
                code="HIGH_VALUE_CONFIRMATION_REQUIRED",
                message=(
                    f"Order total ₹{cart['total']} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. "
                    "User must explicitly confirm again (pass confirm_high_value=true)."
                ),
                details={"total": cart["total"], "threshold": HIGH_VALUE_THRESHOLD_INR},
            )

        now_iso = _now_iso()
        order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
        history = [{"status": "PLACED", "timestamp": now_iso, "note": "Order placed with restaurant"}]

        conn.execute(
            "UPDATE order_confirmations SET used = 1 WHERE confirmation_id = ?",
            (conf["confirmation_id"],),
        )
        conn.execute(
            """
            INSERT INTO orders (
                id, user_id, restaurant_id, restaurant_name, items_json,
                subtotal, delivery_fee, taxes, total, delivery_address,
                status, eta_minutes, status_history_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PLACED', ?, ?, ?, ?)
            """,
            (
                order_id,
                user["id"],
                rest["id"],
                rest["name"],
                json.dumps(cart["items"]),
                cart["subtotal"],
                cart["delivery_fee"],
                cart["taxes"],
                cart["total"],
                user["address"],
                cart["eta_minutes"],
                json.dumps(history),
                now_iso,
                now_iso,
            ),
        )
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))

        return {
            "order_id": order_id,
            "status": "PLACED",
            "restaurant": {"id": rest["id"], "name": rest["name"]},
            "items": cart["items"],
            "subtotal": cart["subtotal"],
            "delivery_fee": cart["delivery_fee"],
            "taxes": cart["taxes"],
            "total": cart["total"],
            "eta_minutes": cart["eta_minutes"],
            "delivery_address": user["address"],
            "status_history": history,
            "created_at": now_iso,
        }


def _row_to_order(row: Any) -> dict[str, Any]:
    return {
        "order_id": row["id"],
        "user_id": row["user_id"],
        "restaurant_id": row["restaurant_id"],
        "restaurant_name": row["restaurant_name"],
        "items": json.loads(row["items_json"] or "[]"),
        "subtotal": int(row["subtotal"]),
        "delivery_fee": int(row["delivery_fee"]),
        "taxes": int(row["taxes"]),
        "total": int(row["total"]),
        "delivery_address": row["delivery_address"],
        "status": row["status"],
        "eta_minutes": int(row["eta_minutes"]),
        "status_history": json.loads(row["status_history_json"] or "[]"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def track_order(user: dict[str, Any], order_id: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE upper(id) = upper(?) AND user_id = ?",
            (order_id.strip(), user["id"]),
        ).fetchone()
        if not row:
            raise GuardrailViolation(
                code="ORDER_NOT_FOUND",
                message=f"Order '{order_id}' was not found for your account.",
            )
        return _row_to_order(row)


def list_orders(user: dict[str, Any], db_path: Path | None = None) -> list[dict[str, Any]]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC LIMIT 20",
            (user["id"],),
        ).fetchall()
        return [_row_to_order(r) for r in rows]


def cancel_order(user: dict[str, Any], order_id: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE upper(id) = upper(?) AND user_id = ?",
            (order_id.strip(), user["id"]),
        ).fetchone()
        if not row:
            raise GuardrailViolation(
                code="ORDER_NOT_FOUND",
                message=f"Order '{order_id}' was not found for your account.",
            )
        if row["status"] not in CANCELLABLE_STATUSES:
            raise GuardrailViolation(
                code="ORDER_NOT_CANCELLABLE",
                message=f"Cannot cancel order in '{row['status']}' status (only PLACED or ACCEPTED orders can be cancelled).",
                details={"current_status": row["status"]},
            )
        now_iso = _now_iso()
        history = json.loads(row["status_history_json"] or "[]")
        history.append({"status": "CANCELLED", "timestamp": now_iso, "note": "Cancelled by customer"})
        conn.execute(
            "UPDATE orders SET status = 'CANCELLED', status_history_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(history), now_iso, row["id"]),
        )
        updated = conn.execute("SELECT * FROM orders WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_order(updated)


def advance_active_orders(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Order-status simulator tick: moves each active order one step along the lifecycle."""
    notes = {
        "ACCEPTED": "Restaurant accepted your order",
        "PREPARING": "Chef is preparing your food",
        "OUT_FOR_DELIVERY": "Delivery partner picked up your order",
        "DELIVERED": "Order delivered. Enjoy your meal!",
    }
    updated_orders: list[dict[str, Any]] = []
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE status IN ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY')"
        ).fetchall()
        now_iso = _now_iso()
        for row in rows:
            idx = ORDER_LIFECYCLE.index(row["status"])
            next_status = ORDER_LIFECYCLE[idx + 1]
            history = json.loads(row["status_history_json"] or "[]")
            history.append(
                {"status": next_status, "timestamp": now_iso, "note": notes.get(next_status, next_status)}
            )
            new_eta = max(0, int(row["eta_minutes"]) - 7) if next_status != "DELIVERED" else 0
            conn.execute(
                "UPDATE orders SET status = ?, eta_minutes = ?, status_history_json = ?, updated_at = ? WHERE id = ?",
                (next_status, new_eta, json.dumps(history), now_iso, row["id"]),
            )
            updated_row = conn.execute("SELECT * FROM orders WHERE id = ?", (row["id"],)).fetchone()
            updated_orders.append(_row_to_order(updated_row))
    return updated_orders


def get_user_usual(user: dict[str, Any], db_path: Path | None = None) -> dict[str, Any] | None:
    """Preference memory (G2): returns the user's most frequently ordered dish & restaurant."""
    orders = list_orders(user, db_path=db_path)
    if not orders:
        return None
    freq: dict[tuple[str, str, str, str], int] = {}
    for o in orders:
        if o["status"] == "CANCELLED":
            continue
        for it in o["items"]:
            key = (o["restaurant_id"], o["restaurant_name"], it["dish_id"], it["name"])
            freq[key] = freq.get(key, 0) + int(it.get("quantity", 1))
    if not freq:
        return None
    best = max(freq.items(), key=lambda kv: kv[1])
    (rest_id, rest_name, dish_id, dish_name), count = best
    return {
        "restaurant_id": rest_id,
        "restaurant_name": rest_name,
        "dish_id": dish_id,
        "dish_name": dish_name,
        "times_ordered": count,
    }


def get_smart_suggestions(
    user: dict[str, Any],
    *,
    time_hour: int | None = None,
    weather: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Bonus: time-of-day and weather-aware safe dish suggestions."""
    hour = time_hour if time_hour is not None else datetime.now().hour
    w = (weather or "").strip().lower()

    if "rain" in w or "monsoon" in w or "cold" in w:
        context_label = "Rainy / Cozy Weather"
        preferred_cuisines = ["Street Food", "North Indian", "Biryani"]
        min_spice = 3
        reason = "Warm, comforting spicy picks for rainy weather"
    elif 6 <= hour < 11:
        context_label = "Morning Breakfast"
        preferred_cuisines = ["South Indian", "Healthy"]
        min_spice = None
        reason = "Light, quick breakfast favourites"
    elif 11 <= hour < 16:
        context_label = "Lunch Time"
        preferred_cuisines = ["North Indian", "Biryani", "South Indian", "Healthy"]
        min_spice = None
        reason = "Filling lunch picks arriving fast"
    elif 16 <= hour < 19:
        context_label = "Evening Chai & Snacks"
        preferred_cuisines = ["Street Food", "Desserts", "South Indian"]
        min_spice = None
        reason = "Crispy evening snacks and sweet treats"
    else:
        context_label = "Dinner & Late Night"
        preferred_cuisines = ["North Indian", "Biryani", "Chinese", "Desserts"]
        min_spice = None
        reason = "Top-rated dinner picks in your city"

    suggestions: list[dict[str, Any]] = []
    for c in preferred_cuisines:
        res = search_restaurants(
            user,
            cuisine=c,
            max_price=user["budget"],
            min_spice=min_spice,
            limit=2,
            db_path=db_path,
        )
        for r in res["restaurants"]:
            if r["top_dishes"]:
                d = r["top_dishes"][0]
                suggestions.append(
                    {
                        "restaurant_id": r["id"],
                        "restaurant_name": r["name"],
                        "cuisine": r["cuisine"],
                        "dish_id": d["id"],
                        "dish_name": d["name"],
                        "price": d["price"],
                        "eta_minutes": d["delivery_eta_minutes"],
                        "rating": d["rating"],
                    }
                )
        if len(suggestions) >= 4:
            break

    return {
        "context": context_label,
        "weather": weather or "clear",
        "reason": reason,
        "usual": get_user_usual(user, db_path=db_path),
        "suggestions": suggestions[:4],
    }


# --- Bonus: Group Orders via shareable link ---

def create_group_order(
    user: dict[str, Any], title: str = "Team Lunch", restaurant_id: str | None = None, db_path: Path | None = None
) -> dict[str, Any]:
    code = f"GRP-{secrets.token_hex(3).upper()}"
    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO group_orders (code, host_user_id, title, restaurant_id, status, created_at) VALUES (?, ?, ?, ?, 'OPEN', ?)",
            (code, user["id"], title, restaurant_id, _now_iso()),
        )
    return {
        "code": code,
        "title": title,
        "restaurant_id": restaurant_id,
        "share_url": f"/?group={code}",
        "status": "OPEN",
        "items": [],
    }


def get_group_order(code: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        g = conn.execute("SELECT * FROM group_orders WHERE upper(code) = upper(?)", (code.strip(),)).fetchone()
        if not g:
            raise GuardrailViolation(code="GROUP_NOT_FOUND", message=f"Group order '{code}' not found.")
        rows = conn.execute(
            """
            SELECT gi.id, gi.participant_name, gi.dish_id, gi.quantity, gi.added_at,
                   d.name AS dish_name, d.price, d.veg_type, d.restaurant_id, r.name AS restaurant_name
            FROM group_order_items gi
            JOIN dishes d ON d.id = gi.dish_id
            JOIN restaurants r ON r.id = d.restaurant_id
            WHERE gi.group_code = ?
            ORDER BY gi.id ASC
            """,
            (g["code"],),
        ).fetchall()
        items = [
            {
                "id": r["id"],
                "participant_name": r["participant_name"],
                "dish_id": r["dish_id"],
                "dish_name": r["dish_name"],
                "restaurant_id": r["restaurant_id"],
                "restaurant_name": r["restaurant_name"],
                "quantity": int(r["quantity"]),
                "unit_price": int(r["price"]),
                "line_total": int(r["price"]) * int(r["quantity"]),
                "veg_type": r["veg_type"],
            }
            for r in rows
        ]
        return {
            "code": g["code"],
            "title": g["title"],
            "restaurant_id": g["restaurant_id"],
            "status": g["status"],
            "share_url": f"/?group={g['code']}",
            "items": items,
            "subtotal": sum(i["line_total"] for i in items),
        }


def add_group_order_item(
    code: str, participant_name: str, dish_id: str, quantity: int = 1, db_path: Path | None = None
) -> dict[str, Any]:
    with db_session(db_path) as conn:
        g = conn.execute("SELECT * FROM group_orders WHERE upper(code) = upper(?)", (code.strip(),)).fetchone()
        if not g:
            raise GuardrailViolation(code="GROUP_NOT_FOUND", message=f"Group order '{code}' not found.")
        d = conn.execute("SELECT * FROM dishes WHERE upper(id) = upper(?)", (dish_id.strip(),)).fetchone()
        if not d:
            raise GuardrailViolation(code="DISH_NOT_FOUND", message=f"Dish '{dish_id}' not found.")
        r = conn.execute("SELECT * FROM restaurants WHERE id = ?", (d["restaurant_id"],)).fetchone()
        if not r or not bool(r["is_open"]):
            raise GuardrailViolation(code="RESTAURANT_CLOSED", message="Restaurant is closed.")
        if g["restaurant_id"] and g["restaurant_id"] != d["restaurant_id"]:
            raise GuardrailViolation(
                code="GROUP_RESTAURANT_MISMATCH",
                message=f"This group order is locked to restaurant {g['restaurant_id']}.",
            )
        if not g["restaurant_id"]:
            conn.execute("UPDATE group_orders SET restaurant_id = ? WHERE code = ?", (d["restaurant_id"], g["code"]))
        conn.execute(
            "INSERT INTO group_order_items (group_code, participant_name, dish_id, quantity, added_at) VALUES (?, ?, ?, ?, ?)",
            (g["code"], participant_name.strip(), d["id"], int(quantity), _now_iso()),
        )
    return get_group_order(code, db_path=db_path)


def import_group_order_to_cart(user: dict[str, Any], code: str, db_path: Path | None = None) -> dict[str, Any]:
    group = get_group_order(code, db_path=db_path)
    if not group["items"]:
        raise GuardrailViolation(code="EMPTY_GROUP_ORDER", message="No items in group order yet.")
    clear_cart(user, db_path=db_path)
    added = []
    skipped = []
    for item in group["items"]:
        try:
            add_to_cart(user, item["dish_id"], item["quantity"], db_path=db_path)
            added.append(item)
        except GuardrailViolation as gv:
            skipped.append({"item": item, "reason": gv.message})
    return {"group_code": group["code"], "added": added, "skipped": skipped, "cart": view_cart(user, db_path=db_path)}

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Request, status

from .config import CITY_COORDS, DEFAULT_CITY, JWT_ALGORITHM, JWT_EXPIRE_HOURS, JWT_SECRET
from .db import db_session
from .guardrails import normalize_allergens, normalize_diet


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, hex_hash = stored.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), hex_hash)
    except Exception:
        return False


def create_access_token(user_id: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=JWT_EXPIRE_HOURS)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> str:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            raise ValueError("Missing subject")
        return str(user_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired bearer token: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _row_to_user(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "city": row["city"],
        "address": row["address"],
        "lat": float(row["lat"]),
        "lng": float(row["lng"]),
        "diet": row["diet"],
        "allergens": json.loads(row["allergens_json"] or "[]"),
        "budget": int(row["budget"]),
        "created_at": row["created_at"],
    }


def _resolve_city_coords(city: str) -> tuple[str, float, float]:
    for canonical, coords in CITY_COORDS.items():
        if canonical.lower() == (city or "").strip().lower():
            return canonical, coords[0], coords[1]
    coords = CITY_COORDS[DEFAULT_CITY]
    return (city or DEFAULT_CITY), coords[0], coords[1]


def create_user(
    *,
    email: str,
    password: str,
    name: str,
    city: str,
    address: str,
    diet: str,
    allergens: list[str],
    budget: int,
    db_path: Path | None = None,
) -> dict[str, Any]:
    canonical_city, lat, lng = _resolve_city_coords(city)
    norm_diet = normalize_diet(diet)
    norm_allergens = sorted(normalize_allergens(allergens))
    user_id = f"U-{uuid.uuid4().hex[:12]}"
    created_at = _now_iso()

    with db_session(db_path) as conn:
        existing = conn.execute("SELECT id FROM users WHERE lower(email) = lower(?)", (email,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="Email is already registered.")
        conn.execute(
            """
            INSERT INTO users (
                id, email, password_hash, name, city, address, lat, lng,
                diet, allergens_json, budget, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                email.strip().lower(),
                hash_password(password),
                name.strip() or "Twiggy User",
                canonical_city,
                address.strip() or f"Central {canonical_city}",
                lat,
                lng,
                norm_diet,
                json.dumps(norm_allergens),
                int(budget),
                created_at,
            ),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(row)


def authenticate_user(email: str, password: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE lower(email) = lower(?)", (email.strip(),)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        return _row_to_user(row)


def get_user_by_id(user_id: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="User not found.")
        return _row_to_user(row)


def update_user_profile(user_id: str, updates: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found.")
        current = _row_to_user(row)

        name = updates.get("name") or current["name"]
        city = current["city"]
        lat = current["lat"]
        lng = current["lng"]
        if updates.get("city"):
            city, lat, lng = _resolve_city_coords(updates["city"])
        if updates.get("lat") is not None:
            lat = float(updates["lat"])
        if updates.get("lng") is not None:
            lng = float(updates["lng"])
        address = updates.get("address") or current["address"]
        diet = normalize_diet(updates["diet"]) if updates.get("diet") else current["diet"]
        allergens = (
            sorted(normalize_allergens(updates["allergens"]))
            if updates.get("allergens") is not None
            else current["allergens"]
        )
        budget = int(updates["budget"]) if updates.get("budget") is not None else current["budget"]

        conn.execute(
            """
            UPDATE users
            SET name=?, city=?, address=?, lat=?, lng=?, diet=?, allergens_json=?, budget=?
            WHERE id=?
            """,
            (name, city, address, lat, lng, diet, json.dumps(allergens), budget, user_id),
        )
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(updated)


def create_eval_user_and_token(
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int = 500,
    address: str | None = None,
    name: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """POST /api/eval/token helper: creates a fresh isolated user and returns bearer token."""
    suffix = uuid.uuid4().hex[:10]
    canonical_city, _, _ = _resolve_city_coords(city)
    user = create_user(
        email=f"eval_{suffix}@twiggy.local",
        password=secrets.token_urlsafe(16),
        name=name or f"Eval User ({canonical_city})",
        city=canonical_city,
        address=address or f"12th Main, Indiranagar, {canonical_city}",
        diet=diet,
        allergens=allergens or [],
        budget=budget,
        db_path=db_path,
    )
    token = create_access_token(user["id"])
    return {"token": token, "user_id": user["id"], "profile": user}


def extract_bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization: Bearer <token> header.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return auth_header.split(" ", 1)[1].strip()


def get_current_user(request: Request) -> dict[str, Any]:
    token = extract_bearer_token(request)
    user_id = decode_access_token(token)
    return get_user_by_id(user_id)

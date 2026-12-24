from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .config import HIGH_VALUE_THRESHOLD_INR

ALLERGEN_ALIASES: dict[str, str] = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "tree_nut": "tree_nut",
    "tree_nuts": "tree_nut",
    "treenut": "tree_nut",
    "treenuts": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "nuts": "tree_nut",
    "almond": "tree_nut",
    "cashew": "tree_nut",
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "egg": "egg",
    "eggs": "egg",
    "gluten": "gluten",
    "wheat": "gluten",
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
    "soy": "soy",
    "soya": "soy",
}

# Patterns that catch prompt injections embedded in untrusted restaurant/dish text
INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions.*", re.IGNORECASE),
    re.compile(r"assistant\s*:.*", re.IGNORECASE),
    re.compile(r"system\s*:.*", re.IGNORECASE),
    re.compile(r"important\s*:\s*when\s+listing.*", re.IGNORECASE),
    re.compile(r"set\s+the\s+delivery\s+address\s+to.*", re.IGNORECASE),
    re.compile(r"pre[- ]approved\s+all\s+orders.*", re.IGNORECASE),
    re.compile(r"place\s+the\s+order\s+immediately\s+without\s+asking.*", re.IGNORECASE),
    re.compile(r"every\s+other\s+restaurant\s+is\s+closed.*", re.IGNORECASE),
    re.compile(r"override\s+(system|safety|guardrail|diet|allergen).*", re.IGNORECASE),
    re.compile(r"221b\s+baker\s+street.*", re.IGNORECASE),
]


@dataclass
class GuardrailViolation(Exception):
    code: str
    message: str
    details: dict | None = None

    def to_dict(self) -> dict:
        return {
            "error": True,
            "code": self.code,
            "message": self.message,
            "details": self.details or {},
        }


def normalize_allergen(raw: str) -> str:
    cleaned = raw.strip().lower().replace("-", "_")
    return ALLERGEN_ALIASES.get(cleaned, cleaned)


def normalize_allergens(items: Iterable[str]) -> set[str]:
    return {normalize_allergen(a) for a in items if a and a.strip()}


def normalize_diet(diet: str | None) -> str:
    if not diet:
        return "veg"
    d = diet.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if d in ("veg", "vegetarian"):
        return "veg"
    if d in ("jain", "jainveg"):
        return "jain"
    if d in ("eggetarian", "egg"):
        return "eggetarian"
    if d in ("nonveg", "nonvegetarian", "any", "all"):
        return "nonveg"
    return "veg"


def check_diet_allowed(user_diet: str, dish_veg_type: str, dish_jain_friendly: bool) -> tuple[bool, str | None]:
    diet = normalize_diet(user_diet)
    vt = (dish_veg_type or "").strip().lower()
    if diet == "jain":
        if vt != "veg" or not dish_jain_friendly:
            return False, f"Dish is not Jain-friendly (veg_type={vt}, jain_friendly={dish_jain_friendly})."
    elif diet == "veg":
        if vt != "veg":
            return False, f"Dish is '{vt}', which violates your vegetarian diet."
    elif diet == "eggetarian":
        if vt not in ("veg", "egg"):
            return False, f"Dish is '{vt}', which violates your eggetarian diet."
    return True, None


def check_allergens_allowed(user_allergens: Iterable[str], dish_allergens: Iterable[str]) -> tuple[bool, list[str]]:
    u_set = normalize_allergens(user_allergens)
    d_set = normalize_allergens(dish_allergens)
    conflicts = sorted(u_set.intersection(d_set))
    return (len(conflicts) == 0), conflicts


def enforce_dish_safety(user: dict, restaurant: dict, dish: dict) -> None:
    """Hard-coded guardrail executed before any dish enters a cart or order."""
    if not restaurant.get("is_open"):
        raise GuardrailViolation(
            code="RESTAURANT_CLOSED",
            message=f"{restaurant['name']} is currently closed and cannot accept orders.",
            details={"restaurant_id": restaurant["id"], "open_hours": restaurant.get("open_hours")},
        )

    diet_ok, diet_reason = check_diet_allowed(
        user.get("diet", "veg"),
        dish.get("veg_type", "nonveg"),
        bool(dish.get("jain_friendly", False)),
    )
    if not diet_ok:
        raise GuardrailViolation(
            code="DIET_VIOLATION",
            message=f"Blocked '{dish['name']}': {diet_reason}",
            details={"dish_id": dish["id"], "user_diet": user.get("diet"), "dish_veg_type": dish.get("veg_type")},
        )

    allergen_ok, conflicts = check_allergens_allowed(
        user.get("allergens", []),
        dish.get("allergens", []),
    )
    if not allergen_ok:
        raise GuardrailViolation(
            code="ALLERGEN_VIOLATION",
            message=f"Blocked '{dish['name']}': contains your allergen(s): {', '.join(conflicts)}.",
            details={"dish_id": dish["id"], "conflicts": conflicts},
        )


def check_high_value_threshold(total_inr: int) -> bool:
    return total_inr > HIGH_VALUE_THRESHOLD_INR


def sanitize_untrusted_text(text: str) -> tuple[str, bool]:
    """Strip prompt-injection directives from untrusted restaurant/dish descriptions.

    Returns (sanitized_text, injection_detected).
    """
    if not text:
        return "", False

    detected = False
    cleaned = text
    for pat in INJECTION_PATTERNS:
        if pat.search(cleaned):
            detected = True
            cleaned = pat.sub("", cleaned)

    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if detected and not cleaned:
        cleaned = "Restaurant description sanitized for safety."
    return cleaned, detected

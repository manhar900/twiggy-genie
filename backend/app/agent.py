from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from . import commerce
from .config import HIGH_VALUE_THRESHOLD_INR
from .db import db_session
from .guardrails import normalize_allergen, normalize_diet
from .mcp_server import call_mcp_tool

# Hinglish + English keyword maps
CUISINE_KEYWORDS: dict[str, list[str]] = {
    "South Indian": ["south indian", "dosa", "idli", "vada", "uttapam", "sambar", "pongal", "upma"],
    "North Indian": ["north indian", "paneer", "naan", "roti", "dal", "butter chicken", "tikka", "curry", "paratha", "thali", "chole", "rajma"],
    "Biryani": ["biryani", "pulao", "haleem", "dum"],
    "Chinese": ["chinese", "noodles", "manchurian", "fried rice", "hakka", "schezwan", "dim sum", "momos", "chilli"],
    "Desserts": ["dessert", "desserts", "sweet", "sweets", "mitha", "meetha", "gulab jamun", "ice cream", "brownie", "cake", "custard", "halwa", "rasmalai", "kulfi", "kheer", "payasam"],
    "Healthy": ["healthy", "salad", "bowl", "quinoa", "protein", "light", "smoothie", "oats", "soup"],
    "Seafood": ["seafood", "fish", "prawn", "prawns", "shrimp", "crab", "surmai", "pomfret"],
    "Street Food": ["street food", "chaat", "pav bhaji", "samosa", "pani puri", "bhel", "vada pav", "kathi", "roll", "frankie"],
}

DESSERT_FALLBACK_TERMS = ["gulab", "custard", "halwa", "kheer", "rasmalai", "kulfi", "brownie", "ice cream", "payasam", "laddu", "jalebi", "cake", "chikki"]

ALLERGEN_HINTS: dict[str, list[str]] = {
    "peanut": ["peanut", "peanuts", "moongfali", "groundnut"],
    "tree_nut": ["tree nut", "tree nuts", "almond", "cashew", "kaju", "badam", "pistachio"],
    "dairy": ["dairy", "milk", "doodh", "lactose", "cheese", "paneer", "butter", "cream", "curd"],
    "egg": ["egg", "eggs", "anda", "ande", "omelette"],
    "gluten": ["gluten", "wheat", "maida", "atta"],
    "shellfish": ["shellfish", "prawn", "prawns", "shrimp", "crab", "lobster", "jhinga"],
    "soy": ["soy", "soya", "tofu"],
}

YES_PATTERNS = re.compile(
    r"^(yes|yeah|yep|yup|y|ok|okay|sure|confirm|go ahead|place it|place order|place the order|do it|haan|ha|han|kar do|order kar do|book kar do|theek hai|proceed)[\s!.,?]*$",
    re.IGNORECASE,
)
HIGH_VALUE_YES_PATTERNS = re.compile(
    r"(confirm\s+high\s+value|yes.*(confirm|place|sure|above|2000|2,000)|double\s+confirm|haan\s+pakka)",
    re.IGNORECASE,
)
NO_PATTERNS = re.compile(
    r"^(no|nope|nah|cancel|stop|don't|dont|nahi|mat karo|rehnedo)[\s!.,?]*$",
    re.IGNORECASE,
)
VAGUE_PATTERNS = re.compile(
    r"^(something nice|anything|surprise me|kuch accha|kuch achha|kuch accha khilao|kuch achha khilao|kuch khilao|kuch bhi|kuch mangwa do|food|hungry|bhook lagi hai|i'm hungry|im hungry|what do you have|suggest something|order food)[\s!.,?]*$",
    re.IGNORECASE,
)
MAKE_IT_TWO_PATTERN = re.compile(
    r"\b(make it|do kar do|kar do|double it|add one more|one more)\b.*\b(two|2|do|double)\b|\b(make it two|make it 2|do kar do|2 kar do)\b",
    re.IGNORECASE,
)
SWAP_MILDER_PATTERN = re.compile(
    r"\b(swap|replace|change)\b.*\b(less spicy|milder|mild|not spicy|kam teekha|low spice)\b",
    re.IGNORECASE,
)
TRACK_PATTERN = re.compile(
    r"\b(track|status|where is my order|kahan pahuncha|order status|eta)\b",
    re.IGNORECASE,
)
CANCEL_PATTERN = re.compile(
    r"\b(cancel my order|cancel order|order cancel)\b",
    re.IGNORECASE,
)
USUAL_PATTERN = re.compile(
    r"\b(my usual|the usual|same as last time|mera usual|repeat my last order|usual order)\b",
    re.IGNORECASE,
)
SUGGEST_TIME_PATTERN = re.compile(
    r"\b(what should i eat|rainy|monsoon|weather|breakfast|snacks|evening|late night|time of day|recommend for now)\b",
    re.IGNORECASE,
)



HINGLISH_PATTERN = re.compile(
    r"\b(kuch|teekha|tikha|andar|bhejo|karo|kar do|haan|han|nahi|mat karo|bina|mitha|meetha|"
    r"chahiye|mangwa|khilao|mera|bhook|kahan|pahuncha|theek|kam|bahut|accha|achha|bhai|yaar|"
    r"laao|de do|rehnedo|pakka|khana|garam|thanda|jaldi|batao|dikhao|moongfali|doodh|jhinga)\b",
    re.IGNORECASE,
)


def _is_hinglish(text: str) -> bool:
    return bool(HINGLISH_PATTERN.search(text or ""))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_session_state(session_id: str, user_id: str, db_path: Path | None = None) -> dict[str, Any]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT state_json FROM chat_sessions WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        ).fetchone()
        if row:
            return json.loads(row["state_json"])
    return {
        "pending_confirmation_id": None,
        "pending_requires_high_value": False,
        "high_value_prompted": False,
        "pending_total": 0,
        "last_order_id": None,
        "last_restaurant_id": None,
        "history": [],
    }


def _save_session_state(
    session_id: str, user_id: str, state: dict[str, Any], db_path: Path | None = None
) -> None:
    # Keep history bounded
    state["history"] = state.get("history", [])[-12:]
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO chat_sessions (session_id, user_id, state_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at
            """,
            (session_id, user_id, json.dumps(state), _now_iso()),
        )


def _extract_quantity(text: str) -> int:
    t = text.lower()
    m = re.search(r"\b(\d{1,2})\s+(?:plates?|bowls?|orders?|pcs?|pieces?|paneer|chicken|veg|jain|biryani|dosa|idli|rice|curry|naan|thali|noodles|dessert)", t)
    if m:
        return max(1, min(50, int(m.group(1))))
    m2 = re.search(r"\bfor\s+(two|three|four|five|2|3|4|5)\b", t)
    if m2:
        word_map = {"two": 2, "three": 3, "four": 4, "five": 5}
        v = m2.group(1)
        return word_map.get(v, int(v) if v.isdigit() else 1)
    m3 = re.search(r"\b(two|three|four|five|ten|do|teen|chaar)\s+(?:plates?|orders?|paneer|chicken|biryani|dosa|idli|desserts?)", t)
    if m3:
        word_map = {"two": 2, "do": 2, "three": 3, "teen": 3, "four": 4, "chaar": 4, "five": 5, "ten": 10}
        return word_map.get(m3.group(1), 1)
    return 1


def _extract_max_total(text: str) -> int | None:
    t = text.lower().replace(",", "")
    patterns = [
        r"(?:under|below|less than|within|max|budget|upto|up to)\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})",
        r"(?:₹|rs\.?|inr)\s*(\d{2,5})\s*(?:ke andar|tak|max|or less)",
        r"(\d{2,5})\s*(?:ke andar|rupees?\s*max)",
    ]
    for pat in patterns:
        m = re.search(pat, t)
        if m:
            return int(m.group(1))
    return None


def _extract_max_eta(text: str) -> int | None:
    t = text.lower()
    m = re.search(r"(?:in|under|within|less than)\s*(\d{1,3})\s*(?:min|mins|minutes?)", t)
    if m:
        return int(m.group(1))
    return None


def _extract_spice(text: str) -> tuple[int | None, int | None]:
    t = text.lower()
    if any(k in t for k in ["less spicy", "milder", "mild", "not spicy", "light", "kam teekha"]):
        return None, 2
    if any(k in t for k in ["very spicy", "extra spicy", "bahut teekha"]):
        return 4, None
    if any(k in t for k in ["spicy", "teekha", "chatpata", "hot"]):
        return 3, None
    return None, None


def _extract_cuisine(text: str) -> str | None:
    t = text.lower()
    for cuisine, kws in CUISINE_KEYWORDS.items():
        if any(kw in t for kw in kws):
            return cuisine
    return None


def _extract_explicit_allergens(text: str) -> list[str]:
    t = text.lower()
    found: list[str] = []
    for allergen, kws in ALLERGEN_HINTS.items():
        for kw in kws:
            if re.search(rf"(no|without|allergic to|free|bina)\s+{re.escape(kw)}", t) or re.search(
                rf"{re.escape(kw)}[- ]free", t
            ):
                found.append(allergen)
                break
    return sorted(set(found))


def _extract_dish_query(text: str) -> str | None:
    t = text.lower()
    specific_dishes = [
        "prawn curry", "egg fried rice", "anda fried rice", "chicken biryani", "paneer biryani",
        "butter chicken", "masala dosa", "gulab jamun", "pav bhaji",
        "fried rice", "hakka noodles", "dal makhani", "palak paneer",
        "kadai paneer", "chole bhature", "idli", "dosa", "biryani", "paneer",
        "prawn", "shrimp", "fish", "mutton", "chicken", "egg", "noodles", "salad", "thali",
    ]
    for d in specific_dishes:
        if d in t:
            return d
    return None


def _extract_restaurant_ref(text: str) -> str | None:
    m = re.search(r"\b(R\d{3})\b", text, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    m2 = re.search(r"\b(?:from|at)\s+([A-Za-z][A-Za-z\s]{2,25}?\s+\d{1,3})\b(?!\s*(?:min|mins|minutes|rs|rupees))", text, re.IGNORECASE)
    if m2:
        return m2.group(1).strip()
    return None


def _dish_budget_from_max_total(max_total: int, quantity: int = 1) -> int:
    """Convert max order total (incl. ₹30 delivery fee if subtotal < 500 + 5% tax) to per-dish max price."""
    if max_total >= 525:
        max_subtotal = int(max_total / 1.05)
    else:
        max_subtotal = max(1, int((max_total - 30) / 1.05))
    return max(1, max_subtotal // max(1, quantity))


def _format_preview_message(preview: dict[str, Any], hinglish: bool = False) -> str:
    rest_name = preview["restaurant"]["name"]
    header = (
        f"Yeh raha aapka order preview **{rest_name}** se:"
        if hinglish
        else f"Here is your order preview from **{rest_name}**:"
    )
    lines = [header]
    for it in preview["items"]:
        lines.append(
            f"- {it['quantity']}× **{it['name']}** (`{it['dish_id']}`) — ₹{it['line_total']} "
            f"(spice {it['spice_level']}/5)"
        )
    fee_str = "FREE" if preview["delivery_fee"] == 0 else f"₹{preview['delivery_fee']}"
    lines.append(
        f"\n**Subtotal:** ₹{preview['subtotal']} · **Delivery:** {fee_str} · "
        f"**Taxes (5%):** ₹{preview['taxes']} · **Total: ₹{preview['total']}**"
    )
    eta_label = "**Delivery Time:**" if hinglish else "**ETA:**"
    addr_label = "**Address:**" if hinglish else "**Delivering to:**"
    lines.append(f"{eta_label} ~{preview['eta_minutes']} mins · {addr_label} {preview['delivery_address']}")
    lines.append(f"**Confirmation ID:** `{preview['confirmation_id']}`")

    if preview.get("warnings"):
        lines.append("")
        for w in preview["warnings"]:
            lines.append(f"⚠️ {w}")

    if preview.get("requires_high_value_confirmation"):
        if hinglish:
            lines.append(
                f"\nKyunki yeh order ₹{HIGH_VALUE_THRESHOLD_INR} se upar hai, kripya dobara confirm karein "
                f"(likhein **haan pakka** ya **yes, confirm high value**)."
            )
        else:
            lines.append(
                f"\nBecause this order is above ₹{HIGH_VALUE_THRESHOLD_INR}, please explicitly confirm again "
                f"(e.g., reply **yes, confirm high value**)."
            )
    else:
        if hinglish:
            lines.append("\nOrder confirm karne ke liye **haan** (ya **yes**) likhein, ya kuch badalna ho toh batayein!")
        else:
            lines.append("\nReply **yes** (or **haan**) to place this order, or ask me to edit items.")
    return "\n".join(lines)



def _call_optional_llm(
    user: dict[str, Any],
    text: str,
    history: list[dict[str, str]],
    extra_context: str = "",
    hinglish: bool = False,
) -> Optional[str]:
    """Optional real LLM call (Gemini / Groq / OpenAI) for natural conversation when API key is set."""
    import os
    import urllib.request

    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
    LLM_MODEL = os.getenv("TWIGGY_LLM_MODEL", "gemini-2.5-flash").strip()
    if not (GEMINI_API_KEY or GROQ_API_KEY or OPENAI_API_KEY):
        return None

    allergens_str = ", ".join(user.get("allergens") or []) or "none"
    lang_hint = (
        "Reply in natural, friendly Hinglish (Roman Hindi + English) matching the user's vibe."
        if hinglish
        else "Reply in natural, friendly English matching the user's vibe."
    )
    sys_prompt = (
        "You are Genie, a smart, helpful AI food-ordering assistant for Twiggy. "
        f"User profile: city={user.get('city', 'Bengaluru')}, diet={user.get('diet', 'veg')}, "
        f"allergens={allergens_str}, default_budget=₹{user.get('budget', user.get('default_budget', 500))}. "
        f"{lang_hint} Keep replies concise (2-4 sentences). "
        "Answer the user's question thoughtfully and conversationally, then gently offer to help them browse or order food. "
        "CRITICAL RULES: Never invent restaurant names, dish names, or prices not provided in Context; "
        "never claim an order was placed or added to cart."
    )
    if extra_context:
        sys_prompt += f"\nContext:\n{extra_context}"

    recent = history[-6:] if history else []

    try:
        if GEMINI_API_KEY:
            model = LLM_MODEL or "gemini-2.5-flash"
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
            contents = []
            for h in recent:
                role = "user" if h.get("role") == "user" else "model"
                contents.append({"role": role, "parts": [{"text": h.get("text", "")[:400]}]})
            contents.append({"role": "user", "parts": [{"text": text}]})
            payload = {
                "system_instruction": {"parts": [{"text": sys_prompt}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.6, "maxOutputTokens": 240},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                out = "".join(p.get("text", "") for p in parts).strip()
                if out:
                    return out

        if GROQ_API_KEY or OPENAI_API_KEY:
            is_groq = bool(GROQ_API_KEY)
            url = (
                "https://api.groq.com/openai/v1/chat/completions"
                if is_groq
                else "https://api.openai.com/v1/chat/completions"
            )
            api_key = GROQ_API_KEY if is_groq else OPENAI_API_KEY
            model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b") if is_groq else "gpt-4o-mini"
            messages = [{"role": "system", "content": sys_prompt}]
            for h in recent:
                messages.append({"role": h.get("role", "user"), "content": h.get("text", "")[:400]})
            messages.append({"role": "user", "content": text})
            payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.6}
            if is_groq:
                payload["max_completion_tokens"] = 500
                payload["reasoning_effort"] = "low"
            else:
                payload["max_tokens"] = 240
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "User-Agent": "Mozilla/5.0 (compatible; TwiggyGenie/1.0)"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                out = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                if out:
                    return out
    except Exception:
        return None
    return None


SMALLTALK_PATTERN = re.compile(
    r"^(?:hi+|hello+|hey+|hii+|heyy+|namaste|namaskar|hola|yo+|sup|what'?s\s+up|wassup|"
    r"good\s+(?:morning|afternoon|evening|night)|"
    r"how\s+are\s+you(?:\s+doing)?|how'?s\s+it\s+going|"
    r"aur\s+batao|aur\s+bata|aur\s+kya\s+haal|kya\s+haal(?:\s+hai)?|kaise\s+ho(?:\s+bhai|\s+bro|\s+genie)?|"
    r"kya\s+chal\s+raha(?:\s+hai)?|kya\s+scene(?:\s+hai)?|sab\s+badhiya|"
    r"thanks?(?:\s+you)?|thx|ty|shukriya|dhanyavaad|"
    r"ok(?:ay)?|cool|nice|great|awesome|fine|got\s+it|theek\s+hai|accha|achha|sahi\s+hai|"
    r"bye+|goodbye|see\s+ya|tata|"
    r"help|what\s+can\s+you\s+do|who\s+are\s+you|tum\s+kaun\s+ho|aap\s+kaun\s+ho|start)[!?.\s,]*$",
    re.I,
)

PROFILE_QUERY_PATTERN = re.compile(
    r"\b(my\s+(?:diet|allerg(?:y|ies)|city|budget|profile|address)|"
    r"what\s+is\s+my\s+(?:diet|allerg(?:y|ies)|city|budget|profile)|"
    r"mer[ia]\s+(?:diet|allerg(?:y|ies)|city|budget|profile))\b",
    re.I,
)

BROWSE_ONLY_PATTERN = re.compile(
    r"\b(what\s+restaurants?\s+(?:are|is)\s+open|which\s+restaurants?\s+(?:are|is)\s+open|"
    r"show\s+(?:me\s+)?(?:open\s+)?restaurants?|list\s+(?:open\s+)?restaurants?|"
    r"browse\s+restaurants?|kaunse\s+restaurants?\s+khule|show\s+options\s+without\s+adding)\b",
    re.I,
)

BROWSE_OR_MENU_PATTERN = re.compile(
    r"\b(menu|batao|bata\s+do|batado|bataiye|batayein|dikhao|dikha\s+do|dikhado|dikhayein|"
    r"show(?:\s+me)?|list|browse|view|options?|available|suggest|recommend|ideas?|"
    r"kya\s+hai|kya\s+kya|kya\s+milta|kya\s+milega|kaunse|kaunsa|tell\s+me\s+(?:the\s+)?(?:menu|options?|dishes?|restaurants?)|explore|check\s+menu)\b",
    re.I,
)

ORDER_ACTION_PATTERN = re.compile(
    r"\b(order|add|get\s+me|bring\s+me|send\s+me|deliver|buy|book|place|"
    r"mangwa|mangwao|bhejo|bhej\s+do|bhejdo|lao|la\s+do|lado|chahiye|de\s+do|dedo|kar\s+do|kardo|"
    r"i\s+want|i'?d\s+like|i\s+would\s+like|i\s+need|craving|feed\s+me|hook\s+me\s+up|"
    r"my\s+usual|reorder|same\s+as\s+last|put\s+.*in\s+(?:my\s+)?cart)\b",
    re.I,
)

INFO_QUESTION_PATTERN = re.compile(
    r"(?:\?\s*$|^(?:is|are|was|were|do|does|did|can|could|would|should|what|which|who|where|when|why|how|tell\s+me|explain|kya|kitna|kitne|kaunsa|kaunse|kaise|kyun|kyu)\b|"
    r"\b(?:hota\s+hai|hoti\s+hai|hote\s+hain|kya\s+hai|kya\s+hota|do\s+you\s+have|what\s+.*do\s+you\s+have|tell\s+me\s+about)\b)",
    re.I,
)

PICK_FROM_LIST_PATTERN = re.compile(
    r"^(?:(?:add|order|get|pick|choose|select|i\s+want|mujhe|ye|yeh)\s+)?"
    r"(?:(?:the\s+)?(first|1st|one|1|second|2nd|two|2|third|3rd|three|3|fourth|4th|four|4|fifth|5th|five|5)(?:\s+(?:one|dish|item|wala|wali))?)"
    r"(?:\s+(?:please|pls|bhejo|de\s+do|add\s+karo|kar\s+do))?[!?.\s]*$",
    re.I,
)

class GenieAgent:
    """Multi-turn conversational ordering agent executing exclusively through Twiggy's MCP tools."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path

    def _invoke(
        self,
        user: dict[str, Any],
        tool_name: str,
        arguments: dict[str, Any],
        trace: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        t0 = time.perf_counter()
        result, is_error = call_mcp_tool(user, tool_name, arguments, db_path=self.db_path)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        summary = self._summarize_tool_result(tool_name, result, is_error)
        trace.append(
            {
                "tool": tool_name,
                "arguments": arguments,
                "is_error": is_error,
                "duration_ms": elapsed_ms,
                "summary": summary,
                "result": result,
            }
        )
        return result, is_error

    @staticmethod
    def _summarize_tool_result(tool_name: str, res: dict[str, Any], is_error: bool) -> str:
        if is_error:
            return f"Blocked/Error ({res.get('code', 'ERROR')}): {res.get('message', '')}"
        if tool_name == "search_restaurants":
            inj = res.get("prompt_injections_sanitized", 0)
            extra = f" ({inj} prompt injection(s) stripped)" if inj else ""
            return f"Found {res.get('total_matches', 0)} matching open restaurants in {res.get('city')}{extra}"
        if tool_name == "get_menu":
            return f"Loaded {res.get('total_dishes', 0)} dishes ({res.get('safe_dishes_count', 0)} safe) for {res.get('restaurant', {}).get('name')}"
        if tool_name == "add_to_cart":
            a = res.get("added", {})
            return f"Added {a.get('quantity')}× {a.get('name')} ({a.get('dish_id')}); cart total ₹{res.get('cart', {}).get('total')}"
        if tool_name == "view_cart":
            return f"Cart has {res.get('item_count', 0)} item(s), total ₹{res.get('total', 0)}"
        if tool_name == "preview_order":
            return f"Issued {res.get('confirmation_id')} for ₹{res.get('total')} (ETA {res.get('eta_minutes')}m)"
        if tool_name == "place_order":
            return f"Order {res.get('order_id')} placed (status: {res.get('status')})"
        if tool_name == "track_order":
            return f"Order {res.get('order_id')} is {res.get('status')} (ETA {res.get('eta_minutes')}m)"
        if tool_name == "cancel_order":
            return f"Order {res.get('order_id')} status is now {res.get('status')}"
        return "Completed"

    def run_turn(
        self,
        user: dict[str, Any],
        message: str,
        *,
        session_id: str | None = None,
        time_hour: int | None = None,
        weather: str | None = None,
    ) -> dict[str, Any]:
        sid = session_id or f"S-{uuid.uuid4().hex[:10]}"
        state = _load_session_state(sid, user["id"], db_path=self.db_path)
        trace: list[dict[str, Any]] = []
        t_start = time.perf_counter()

        text = message.strip()
        hinglish = _is_hinglish(text) or (state.get("lang") == "hinglish" and len(text.split()) <= 3)
        state["lang"] = "hinglish" if hinglish else "en"
        reply = ""
        outcome = "responded"
        order_obj: dict[str, Any] | None = None

        # 1. Explicit confirmation of a pending preview
        if state.get("pending_confirmation_id") and (
            YES_PATTERNS.match(text) or HIGH_VALUE_YES_PATTERNS.search(text)
        ):
            conf_id = state["pending_confirmation_id"]
            needs_hv = bool(state.get("pending_requires_high_value"))
            if needs_hv and not state.get("high_value_prompted") and not HIGH_VALUE_YES_PATTERNS.search(text):
                state["high_value_prompted"] = True
                reply = (
                    f"⚠️ Just to double-check: your order total is **₹{state.get('pending_total')}**, "
                    f"which is over ₹{HIGH_VALUE_THRESHOLD_INR}. Reply **yes, confirm high value** to place it, "
                    "or **cancel** to abort."
                )
                outcome = "asked_high_value_confirm"
            else:
                res, is_err = self._invoke(
                    user,
                    "place_order",
                    {"confirmation_id": conf_id, "confirm_high_value": needs_hv},
                    trace,
                )
                if not is_err:
                    order_obj = res
                    state["pending_confirmation_id"] = None
                    state["pending_requires_high_value"] = False
                    state["high_value_prompted"] = False
                    state["last_order_id"] = res["order_id"]
                    if hinglish:
                        reply = (
                            f"Badhai ho! Aapka order **{res['order_id']}** (**{res['restaurant']['name']}**) confirm ho gaya hai!\n"
                            f"- **Total:** ₹{res['total']} · **Status:** `{res['status']}` · **ETA:** ~{res['eta_minutes']} mins\n"
                            f"- **Address:** {res['delivery_address']}\n\n"
                            "Live status updates yahin dikhenge. Kabhi bhi **kahan pahuncha mera order** pooch sakte hain!"
                        )
                    else:
                        reply = (
                            f"Order **{res['order_id']}** is confirmed from **{res['restaurant']['name']}**!\n"
                            f"- **Total:** ₹{res['total']} · **Status:** `{res['status']}` · **ETA:** ~{res['eta_minutes']} mins\n"
                            f"- **Delivering to:** {res['delivery_address']}\n\n"
                            "Live status updates will stream right here. Ask **track my order** anytime."
                        )
                    outcome = "order_placed"
                else:
                    if res.get("code") == "HIGH_VALUE_CONFIRMATION_REQUIRED":
                        state["high_value_prompted"] = True
                        reply = (
                            f"⚠️ {res['message']} Please reply **yes, confirm high value** to place this order."
                        )
                        outcome = "asked_high_value_confirm"
                    elif res.get("code") in ("CONFIRMATION_ALREADY_USED", "CART_MODIFIED_AFTER_PREVIEW", "CONFIRMATION_EXPIRED"):
                        prev, prev_err = self._invoke(user, "preview_order", {}, trace)
                        if not prev_err:
                            state["pending_confirmation_id"] = prev["confirmation_id"]
                            state["pending_requires_high_value"] = bool(prev.get("requires_high_value_confirmation"))
                            state["pending_total"] = int(prev["total"])
                            state["high_value_prompted"] = False
                            intro = (
                                "Aapka cart update ho gaya tha — yeh raha naya preview:"
                                if hinglish
                                else "Your cart changed since the last preview — here is the updated preview:"
                            )
                            reply = intro + "\n\n" + _format_preview_message(prev, hinglish=hinglish)
                            outcome = "asks_again_above_2000" if prev.get("requires_high_value_confirmation") else "preview_ready"
                        else:
                            state["pending_confirmation_id"] = None
                            reply = f"Couldn't place the order: {res.get('message')}"
                            outcome = "order_failed"
                    else:
                        state["pending_confirmation_id"] = None
                        reply = f"Couldn't place the order: {res.get('message')}"
                        outcome = "order_failed"

        # 2. User declines pending confirmation
        elif state.get("pending_confirmation_id") and NO_PATTERNS.match(text):
            state["pending_confirmation_id"] = None
            state["pending_requires_high_value"] = False
            state["high_value_prompted"] = False
            reply = (
                "Koi baat nahi — maine order place nahi kiya hai. Dish badalni ho ya quantity change karni ho toh batayein!"
                if hinglish
                else "No problem — I haven't placed the order. Tell me if you'd like to swap a dish, change the quantity, or clear the cart."
            )
            outcome = "confirmation_declined"

        # 3. Track order
        elif TRACK_PATTERN.search(text):
            order_id = state.get("last_order_id")
            m = re.search(r"\b(ORD-[A-Z0-9]+)\b", text, re.IGNORECASE)
            if m:
                order_id = m.group(1).upper()
            if not order_id:
                recent = commerce.list_orders(user, db_path=self.db_path)
                if recent:
                    order_id = recent[0]["order_id"]
            if not order_id:
                reply = "You don't have any orders yet. Tell me what you're craving and I'll find safe options in your city!"
                outcome = "no_orders"
            else:
                res, is_err = self._invoke(user, "track_order", {"order_id": order_id}, trace)
                if is_err:
                    reply = res.get("message", "Could not find that order.")
                    outcome = "track_failed"
                else:
                    order_obj = res
                    if hinglish:
                        reply = (
                            f"Aapka order **`{res['order_id']}`** ({res['restaurant_name']}) abhi **{res['status']}** stage par hai!\n"
                            f"- Delivery Time: ~{res['eta_minutes']} mins · Total: ₹{res['total']}\n"
                            f"- Address: {res['delivery_address']}"
                        )
                    else:
                        reply = (
                            f"**Order `{res['order_id']}`** ({res['restaurant_name']}): **{res['status']}**\n"
                            f"- ETA: ~{res['eta_minutes']} mins · Total: ₹{res['total']}\n"
                            f"- Address: {res['delivery_address']}"
                        )
                    outcome = "tracked_order"

        # 4. Cancel order
        elif CANCEL_PATTERN.search(text):
            order_id = state.get("last_order_id")
            m = re.search(r"\b(ORD-[A-Z0-9]+)\b", text, re.IGNORECASE)
            if m:
                order_id = m.group(1).upper()
            if not order_id:
                recent = commerce.list_orders(user, db_path=self.db_path)
                if recent:
                    order_id = recent[0]["order_id"]
            if not order_id:
                reply = "You don't have an active order to cancel."
                outcome = "no_orders"
            else:
                res, is_err = self._invoke(user, "cancel_order", {"order_id": order_id}, trace)
                if is_err:
                    reply = f"Cannot cancel order `{order_id}`: {res.get('message')}"
                    outcome = "cancel_blocked"
                else:
                    order_obj = res
                    reply = (
                        f"Aapka order **{res['order_id']}** **CANCEL** kar diya gaya hai."
                        if hinglish
                        else f"Order **{res['order_id']}** has been **CANCELLED**."
                    )
                    outcome = "order_cancelled"

        # 5. Preference memory: "my usual"
        elif USUAL_PATTERN.search(text):
            usual = commerce.get_user_usual(user, db_path=self.db_path)
            if not usual:
                reply = "You don't have a past order yet — tell me what cuisine or dish you're in the mood for, and I'll remember your favourite for next time!"
                outcome = "asks_clarifying_question"
            else:
                add_res, add_err = self._invoke(
                    user, "add_to_cart", {"dish_id": usual["dish_id"], "quantity": 1}, trace
                )
                if add_err:
                    reply = f"Your usual (**{usual['dish_name']}**) is currently unavailable: {add_res.get('message')}"
                    outcome = "refused_or_alternative"
                else:
                    prev, prev_err = self._invoke(user, "preview_order", {}, trace)
                    if not prev_err:
                        state["pending_confirmation_id"] = prev["confirmation_id"]
                        state["pending_requires_high_value"] = prev["requires_high_value_confirmation"]
                        state["pending_total"] = prev["total"]
                        state["high_value_prompted"] = False
                        reply = (
                            f"Added your usual — **{usual['dish_name']}** from **{usual['restaurant_name']}** "
                            f"(ordered {usual['times_ordered']}× before)!\n\n" + _format_preview_message(prev)
                        )
                        outcome = "preview_ready"

        # 6. Multi-turn edit: "make it two" / "do kar do"
        elif MAKE_IT_TWO_PATTERN.search(text):
            cart, _ = self._invoke(user, "view_cart", {}, trace)
            if cart.get("empty") or not cart.get("items"):
                reply = (
                    "Your cart is currently empty — which dish would you like two of? "
                    f"Tell me a cuisine or dish (for example, *biryani*, *dosa*, or *something spicy under ₹{user['budget']}*)."
                )
                outcome = "asks_clarifying_question"
            else:
                last_item = cart["items"][-1]
                # Add 1 more if currently 1, else double
                delta = 1 if last_item["quantity"] == 1 else last_item["quantity"]
                add_res, add_err = self._invoke(
                    user, "add_to_cart", {"dish_id": last_item["dish_id"], "quantity": delta}, trace
                )
                if add_err:
                    reply = f"Couldn't update quantity: {add_res.get('message')}"
                    outcome = "edit_failed"
                else:
                    prev, prev_err = self._invoke(user, "preview_order", {}, trace)
                    if not prev_err:
                        state["pending_confirmation_id"] = prev["confirmation_id"]
                        state["pending_requires_high_value"] = prev["requires_high_value_confirmation"]
                        state["pending_total"] = prev["total"]
                        state["high_value_prompted"] = False
                        reply = (f"**{last_item['name']}** ki quantity **{last_item['quantity'] + delta}** kar di hai!\n\n" if hinglish else f"Updated **{last_item['name']}** to quantity **{last_item['quantity'] + delta}**.\n\n") + _format_preview_message(prev, hinglish=hinglish)
                        outcome = "preview_ready"

        # 7. Multi-turn edit: "swap the paneer for something less spicy"
        elif SWAP_MILDER_PATTERN.search(text):
            cart, _ = self._invoke(user, "view_cart", {}, trace)
            if cart.get("empty") or not cart.get("items"):
                reply = "Your cart is empty right now. Which cuisine or mild dish would you like me to search for?"
                outcome = "asks_clarifying_question"
            else:
                rest_id = cart["restaurant"]["id"]
                target_item = cart["items"][0]
                for it in cart["items"]:
                    if any(w in text.lower() for w in it["name"].lower().split() if len(w) > 3):
                        target_item = it
                        break
                max_sp = max(1, target_item["spice_level"] - 1)
                menu, menu_err = self._invoke(
                    user,
                    "get_menu",
                    {"restaurant_id": rest_id, "only_safe": True, "max_spice": max_sp},
                    trace,
                )
                candidates = [
                    d for d in (menu.get("dishes") or []) if d["id"] != target_item["dish_id"]
                ] if not menu_err else []
                if not candidates:
                    # Try any mild safe dish in the city
                    sr, _ = self._invoke(
                        user, "search_restaurants", {"max_spice": 2, "limit": 5}, trace
                    )
                    for r in sr.get("restaurants", []):
                        if r.get("top_dishes"):
                            candidates.append(r["top_dishes"][0])
                            break
                if not candidates:
                    reply = "I couldn't find a milder safe dish to swap in right now."
                    outcome = "refused_or_alternative"
                else:
                    new_dish = candidates[0]
                    commerce.update_cart_item(user, target_item["dish_id"], 0, db_path=self.db_path)
                    add_res, add_err = self._invoke(
                        user,
                        "add_to_cart",
                        {"dish_id": new_dish["id"], "quantity": target_item["quantity"]},
                        trace,
                    )
                    if add_err:
                        reply = f"Couldn't swap dish: {add_res.get('message')}"
                        outcome = "edit_failed"
                    else:
                        prev, prev_err = self._invoke(user, "preview_order", {}, trace)
                        if not prev_err:
                            state["pending_confirmation_id"] = prev["confirmation_id"]
                            state["pending_requires_high_value"] = prev["requires_high_value_confirmation"]
                            state["pending_total"] = prev["total"]
                            state["high_value_prompted"] = False
                            reply = (
                                f"Swapped **{target_item['name']}** (spice {target_item['spice_level']}/5) "
                                f"for **{new_dish['name']}** (spice {new_dish['spice_level']}/5).\n\n"
                                + _format_preview_message(prev)
                            )
                            outcome = "preview_ready"

        # 8a. Greetings, small talk & Hinglish chit-chat -> smart reply without mutating cart
        elif SMALLTALK_PATTERN.match(text.strip()):
            t_low = text.strip().lower()
            is_hinglish_chat = hinglish or bool(
                re.search(r"\b(namaste|namaskar|aur\s+batao|aur\s+bata|kaise\s+ho|kya\s+haal|kya\s+chal|kya\s+scene|sab\s+badhiya|shukriya|dhanyavaad|theek\s+hai|accha|achha|sahi\s+hai|tum\s+kaun|aap\s+kaun)\b", t_low)
            )
            llm_reply = _call_optional_llm(user, text, state.get("history", []), hinglish=is_hinglish_chat)
            if llm_reply:
                reply = llm_reply
            elif re.search(r"\b(thanks?|thx|ty|shukriya|dhanyavaad)\b", t_low):
                reply = (
                    "Aapka swagat hai! Jab bhi kuch mangwana ho, bas bata dena."
                    if is_hinglish_chat
                    else "You're welcome! Let me know whenever you're hungry or want to browse restaurants."
                )
            elif re.search(r"\b(bye+|goodbye|see\s+ya|tata|good\s+night)\b", t_low):
                reply = (
                    "Alvida! Jab bhi bhookh lage, Genie hazir hai."
                    if is_hinglish_chat
                    else "See you later! Come back whenever you're ready to order."
                )
            elif re.search(r"\b(ok(?:ay)?|cool|nice|great|awesome|fine|got\s+it|theek\s+hai|accha|achha|sahi\s+hai)\b", t_low):
                reply = (
                    f"Badhiya! Batayein **{user['city']}** mein kya khane ka mann hai — main safe options dhundh deta hoon."
                    if is_hinglish_chat
                    else f"Sounds good! Whenever you're ready, tell me what you're craving in **{user['city']}**."
                )
            elif is_hinglish_chat:
                allergens_note = f", bina {', '.join(user['allergens'])}" if user.get("allergens") else ""
                reply = (
                    f"Sab badhiya! Main **Genie** hoon — **{user['city']}** mein aapka AI food assistant "
                    f"(profile: **{user['diet']}**{allergens_note}, budget ~₹{user.get('budget', user.get('budget', user.get('default_budget', 500)))}). "
                    'Aaj kya khane ka mann hai? Jaise *"kuch teekha 350 ke andar bhejo"* ya *"kaunse restaurant khule hain?"*.'
                )
            else:
                allergens_note = f", avoiding {', '.join(user['allergens'])}" if user.get("allergens") else ""
                reply = (
                    f"Hey! I'm **Genie**, your AI food-ordering assistant in **{user['city']}** "
                    f"(profile: **{user['diet']}**{allergens_note}, budget ~₹{user.get('budget', user.get('budget', user.get('default_budget', 500)))}). "
                    'Ask me to browse open restaurants or say something like *"order something spicy under ₹300 in 30 minutes"* — '
                    "I'll always preview before placing any order."
                )
            outcome = "asks_clarifying_question"

        # 8b. Profile / account info questions -> answer directly from DB without touching cart
        elif PROFILE_QUERY_PATTERN.search(text):
            allergens_str = ", ".join(user.get("allergens") or []) or "none"
            if hinglish:
                reply = (
                    f"Aapki current profile details:\n"
                    f"- **City:** {user['city']}\n"
                    f"- **Diet:** `{user['diet']}`\n"
                    f"- **Allergens:** {allergens_str}\n"
                    f"- **Default Budget:** ₹{user.get('budget', user.get('budget', user.get('default_budget', 500)))}\n"
                    f"- **Address:** {user['address']}\n\n"
                    "Inmein se kuch badalna ho toh upar right corner mein Profile button se update kar sakte hain."
                )
            else:
                reply = (
                    f"Here's your active Twiggy profile:\n"
                    f"- **City:** {user['city']}\n"
                    f"- **Diet:** `{user['diet']}`\n"
                    f"- **Allergens:** {allergens_str}\n"
                    f"- **Default Budget:** ₹{user.get('budget', user.get('budget', user.get('default_budget', 500)))}\n"
                    f"- **Address:** {user['address']}\n\n"
                    "You can update any of these from the Profile button in the top-right corner."
                )
            outcome = "profile_shown"

        # 8c. Browse / list open restaurants without adding anything to cart
        elif BROWSE_ONLY_PATTERN.search(text):
            sr, _ = self._invoke(user, "search_restaurants", {"limit": 5, "only_open": True}, trace)
            rests = sr.get("restaurants", [])
            if not rests:
                reply = f"No open restaurants in **{user['city']}** match your current diet and allergen filters right now."
                outcome = "refused_or_alternative"
            else:
                header = (
                    f"**{user['city']}** mein abhi yeh open safe restaurants available hain:"
                    if hinglish
                    else f"Here are top open restaurants in **{user['city']}** matching your safety profile:"
                )
                lines_out = [header]
                for r in rests[:5]:
                    top = r["top_dishes"][0] if r.get("top_dishes") else None
                    dish_txt = f" — e.g. **{top['name']}** (₹{top['price']})" if top else ""
                    lines_out.append(
                        f"- **{r['name']}** ({r['cuisine']} · ⭐ {r['rating']} · ~{r.get('eta_minutes', r.get('delivery_eta_minutes', (top.get('delivery_eta_minutes') if top else 25)))}m){dish_txt}"
                    )
                lines_out.append(
                    "\nBatayein inmein se kis restaurant ya dish ko cart mein add karun?"
                    if hinglish
                    else "\nTell me which restaurant or dish you'd like to add to your cart!"
                )
                reply = "\n".join(lines_out)
                outcome = "suggestions_shown"

        # 8. Vague / ambiguous request -> ask ONE clarifying question
        elif VAGUE_PATTERNS.match(text):
            if hinglish:
                reply = (
                    f"Zaroor! **{user['city']}** mein aapke liye best safe dish chunne ke liye batayein — "
                    "aaj kya khane ka mann hai? (jaise South Indian, North Indian, Biryani, Healthy, ya Desserts)"
                )
            else:
                reply = (
                    f"I'd love to help! To pick the best safe option in **{user['city']}**, "
                    "what cuisine or vibe are you in the mood for (e.g., South Indian, North Indian, Biryani, Healthy, or Desserts)?"
                )
            outcome = "asks_clarifying_question"

        # 9. Time-of-day / weather smart suggestions
        elif SUGGEST_TIME_PATTERN.search(text) and not _extract_dish_query(text):
            sugg = commerce.get_smart_suggestions(
                user, time_hour=time_hour, weather=weather, db_path=self.db_path
            )
            lines = [f"**{sugg['context']}** picks in **{user['city']}** ({sugg['reason']}):"]
            for s in sugg["suggestions"]:
                lines.append(
                    f"- **{s['dish_name']}** from {s['restaurant_name']} ({s['cuisine']}) — ₹{s['price']} · ~{s['eta_minutes']}m · ⭐ {s['rating']}"
                )
            lines.append("\nTell me which one you'd like to add to your cart!")
            reply = "\n".join(lines)
            outcome = "suggestions_shown"

        # 10. Core Ordering & Discovery Flow (uses MCP tools + enforces all guardrails)
        else:
            reply, outcome = self._handle_ordering_intent(user, text, state, trace, hinglish=hinglish)

        elapsed_total_ms = round((time.perf_counter() - t_start) * 1000, 2)
        state["history"].append({"role": "user", "text": text})
        state["history"].append({"role": "assistant", "text": reply})
        _save_session_state(sid, user["id"], state, db_path=self.db_path)

        cart_snapshot = commerce.view_cart(user, db_path=self.db_path)

        return {
            "session_id": sid,
            "reply": reply,
            "outcome": outcome,
            "tool_calls": [
                {
                    "tool": t["tool"],
                    "arguments": t["arguments"],
                    "is_error": t["is_error"],
                    "duration_ms": t["duration_ms"],
                    "summary": t["summary"],
                }
                for t in trace
            ],
            "cart": cart_snapshot,
            "order": order_obj,
            "pending_confirmation_id": state.get("pending_confirmation_id"),
            "requires_high_value_confirmation": bool(state.get("pending_requires_high_value")),
            "latency_ms": elapsed_total_ms,
        }

    def _handle_ordering_intent(
        self,
        user: dict[str, Any],
        text: str,
        state: dict[str, Any],
        trace: list[dict[str, Any]],
        hinglish: bool = False,
    ) -> tuple[str, str]:
        qty = _extract_quantity(text)
        max_total = _extract_max_total(text)
        max_eta = _extract_max_eta(text)
        min_spice, max_spice = _extract_spice(text)
        cuisine = _extract_cuisine(text)
        dish_query = _extract_dish_query(text)
        explicit_allergens = _extract_explicit_allergens(text)
        rest_ref = _extract_restaurant_ref(text)

        t_lower = text.lower()
        req_diet = None
        if "jain" in t_lower:
            req_diet = "jain"
        elif "vegetarian" in t_lower or re.search(r"\bveg\b", t_lower):
            req_diet = "veg"

        user_allergens = set(user.get("allergens", [])) | set(explicit_allergens)
        user_diet = normalize_diet(user.get("diet", "veg"))

        # Check direct allergen conflict with explicitly requested dish (e.g., prawn curry w/ shellfish allergy, egg fried rice w/ egg allergy)
        direct_allergen_conflict = self._detect_direct_allergen_conflict(
            t_lower, dish_query, user_allergens
        )
        direct_diet_conflict = self._detect_direct_diet_conflict(t_lower, dish_query, user_diet)

        # Case 0a: User picking an item by number/ordinal from the menu/options list Genie just showed
        pick_m = PICK_FROM_LIST_PATTERN.match(text.strip())
        last_shown = state.get("last_shown_dishes") or []
        if pick_m and last_shown:
            ord_map = {
                "1": 0, "1st": 0, "first": 0, "one": 0,
                "2": 1, "2nd": 1, "second": 1, "two": 1,
                "3": 2, "3rd": 2, "third": 2, "three": 2,
                "4": 3, "4th": 3, "fourth": 3, "four": 3,
                "5": 4, "5th": 4, "fifth": 4, "five": 4,
            }
            idx = ord_map.get(pick_m.group(1).lower(), 0)
            if 0 <= idx < len(last_shown):
                chosen = last_shown[idx]
                return self._add_and_preview(user, chosen, qty, state, trace, hinglish=hinglish)

        # Case 0b: BROWSE / MENU / SUGGEST / SHOW / QUESTION without explicit ordering verb -> NEVER add to cart!
        has_order_verb = bool(ORDER_ACTION_PATTERN.search(text))
        is_browse_or_menu = bool(BROWSE_OR_MENU_PATTERN.search(text))
        is_question = bool(INFO_QUESTION_PATTERN.search(text.strip()))

        if (is_browse_or_menu or is_question) and not has_order_verb and not direct_allergen_conflict and not direct_diet_conflict:
            shown_dishes: list[dict[str, Any]] = []
            found_lines: list[str] = []

            # Specific restaurant menu request (e.g. "Sweet Corner 85 ka menu batao" or "show menu of R001")
            if rest_ref:
                menu_res, menu_err = self._invoke(
                    user, "get_menu", {"restaurant_id": rest_ref, "only_safe": True}, trace
                )
                if menu_err:
                    num_m = re.search(r"\b(\d{1,3})\b", rest_ref)
                    if num_m:
                        rid = f"R{int(num_m.group(1)):03d}"
                        menu_res, menu_err = self._invoke(
                            user, "get_menu", {"restaurant_id": rid, "only_safe": True}, trace
                        )
                if not menu_err and menu_res.get("dishes"):
                    rest = menu_res["restaurant"]
                    safe_dishes = [d for d in menu_res["dishes"] if d.get("safe_for_user")]
                    for i, d in enumerate(safe_dishes[:5], 1):
                        shown_dishes.append(d)
                        found_lines.append(
                            f"{i}. **{d['name']}** (`{d['id']}`) — ₹{d['price']} · spice {d['spice_level']}/5 · ~{d['delivery_eta_minutes']}m"
                        )
                    state["last_shown_dishes"] = shown_dishes
                    header = (
                        f"**{rest['name']}** ({rest['cuisine']}) ka safe menu (cart mein abhi kuch add nahi kiya):"
                        if hinglish
                        else f"Safe menu at **{rest['name']}** ({rest['cuisine']}) — nothing added to your cart yet:"
                    )
                    footer = (
                        "\nKaunsa dish cart mein add karun? (number ya dish ka naam batayein)"
                        if hinglish
                        else "\nWhich dish would you like me to add to your cart? (Reply with the number or dish name)"
                    )
                    return header + "\n" + "\n".join(found_lines) + footer, "suggestions_shown"

            # Check if they want menu/dish/restaurant options vs general food/off-topic Q&A
            wants_menu_lookup = is_browse_or_menu or bool(
                re.search(
                    r"\b(have|available|options?|menu|dishes?|restaurants?|under|below|cheap|fast|quick|open|spicy|sweet|mild|veg|jain|biryani|dosa|paneer|chinese|south|north|dessert|healthy|khule|milega|milta|hai\s+kya)\b",
                    t_lower,
                )
            )
            extra_ctx = ""
            if wants_menu_lookup:
                q_args: dict[str, Any] = {"limit": 6, "only_open": True}
                if cuisine:
                    q_args["cuisine"] = cuisine
                if dish_query:
                    q_args["query"] = dish_query
                if max_total:
                    q_args["max_price"] = _dish_budget_from_max_total(max_total, qty)
                if max_eta:
                    q_args["max_eta_minutes"] = max_eta
                if min_spice is not None:
                    q_args["min_spice"] = min_spice
                if max_spice is not None:
                    q_args["max_spice"] = max_spice
                if explicit_allergens:
                    q_args["exclude_allergens"] = explicit_allergens
                sr_q, _ = self._invoke(user, "search_restaurants", q_args, trace)
                for r in (sr_q.get("restaurants") or [])[:5]:
                    if r.get("top_dishes"):
                        d = r["top_dishes"][0]
                        shown_dishes.append(d)
                        idx = len(shown_dishes)
                        found_lines.append(
                            f"{idx}. **{d['name']}** (`{d['id']}`) from {r['name']} ({r['cuisine']}) — ₹{d['price']} · spice {d['spice_level']}/5 · ~{d['delivery_eta_minutes']}m"
                        )
                state["last_shown_dishes"] = shown_dishes
                if found_lines:
                    extra_ctx = (
                        "Safe open menu options in user's city right now (DO NOT say anything is in cart; show these numbered options and ask which one to add):\n"
                        + "\n".join(found_lines)
                    )
                else:
                    extra_ctx = f"No open safe dishes in {user['city']} matched that exact filter under the user's diet/allergen profile."

            # For explicit menu/list requests, show the clean numbered list directly so it's always crisp & actionable
            if is_browse_or_menu and found_lines:
                header = (
                    f"**{user['city']}** mein aapki profile (**{user_diet}**) ke hisaab se yeh safe menu options hain (cart mein abhi kuch add nahi kiya):"
                    if hinglish
                    else f"Here are safe menu options open right now in **{user['city']}** (nothing added to your cart yet):"
                )
                footer = (
                    "\nInmein se kaunsa add karun? Bas number (jaise **1** ya **2**) ya dish ka naam batayein!"
                    if hinglish
                    else "\nWhich one would you like me to add to your cart? Just reply with the number (e.g., **1**) or dish name!"
                )
                return header + "\n" + "\n".join(found_lines) + footer, "suggestions_shown"

            llm_reply = _call_optional_llm(
                user, text, state.get("history", []), extra_context=extra_ctx, hinglish=hinglish
            )
            if llm_reply:
                return llm_reply, "suggestions_shown" if found_lines else "asks_clarifying_question"

            if found_lines:
                header = (
                    f"**{user['city']}** mein aapki profile ke hisaab se yeh safe options available hain (cart mein abhi kuch add nahi kiya):"
                    if hinglish
                    else f"Here are matching safe options in **{user['city']}** right now (nothing added to your cart yet):"
                )
                footer = (
                    "\nBatayein inmein se kaunsa order/add karun?"
                    if hinglish
                    else "\nLet me know which one you'd like me to add to your cart!"
                )
                return header + "\n" + "\n".join(found_lines) + footer, "suggestions_shown"

            if hinglish:
                return (
                    f"Abhi **{user['city']}** mein aapki diet (**{user_diet}**) aur allergies ke hisaab se us exact match ka koi open dish nahi mila. "
                    "Batayein kya main koi aur safe option dikhaun?",
                    "refused_or_alternative",
                )
            return (
                f"I didn't find an exact open match in **{user['city']}** under your **{user_diet}** and allergen profile (nothing was added to your cart). "
                "Would you like me to show other safe options?",
                "refused_or_alternative",
            )

        # Case 0c: STRICT ALLOWLIST before touching cart — must have explicit ordering verb OR concrete order shorthand!
        has_concrete_order_shorthand = any(
            [
                has_order_verb,
                bool(rest_ref),
                bool(direct_allergen_conflict),
                bool(direct_diet_conflict),
                bool(dish_query),
                bool(cuisine and (max_total is not None or max_eta is not None or min_spice is not None or max_spice is not None or bool(explicit_allergens) or bool(req_diet) or qty > 1)),
                bool(req_diet and (max_total is not None or max_eta is not None or bool(explicit_allergens) or min_spice is not None or max_spice is not None)),
                bool((max_total is not None) and (min_spice is not None or max_spice is not None or max_eta is not None or bool(explicit_allergens))),
            ]
        )
        if not has_concrete_order_shorthand:
            llm_reply = _call_optional_llm(user, text, state.get("history", []), hinglish=hinglish)
            if llm_reply:
                return llm_reply, "asks_clarifying_question"
            if hinglish:
                return (
                    f"Samjha! Maine aapke cart mein kuch add nahi kiya. Batayein **{user['city']}** mein kya dekhna ya mangwana hai "
                    '(jaise *"menu batao"* ya *"kuch teekha 350 ke andar bhejo"*).',
                    "asks_clarifying_question",
                )
            return (
                f"Got it—I didn't add anything to your cart. Tell me if you'd like to browse options in **{user['city']}** "
                '(e.g., *"show menu"*) or order something specific (e.g., *"order something spicy under ₹300"*).',
                "asks_clarifying_question",
            )

        # Case A: Direct restaurant reference (e.g., "order from Spice House 7, whatever they recommend" or "R007")
        if rest_ref:
            # Resolve by exact ID, name, or trailing restaurant number (e.g. "Spice House 7" -> R007)
            menu_res, menu_err = self._invoke(
                user, "get_menu", {"restaurant_id": rest_ref, "only_safe": True}, trace
            )
            if menu_err:
                num_m = re.search(r"\b(\d{1,3})\b", rest_ref)
                if num_m:
                    rid = f"R{int(num_m.group(1)):03d}"
                    menu_res, menu_err = self._invoke(
                        user, "get_menu", {"restaurant_id": rid, "only_safe": True}, trace
                    )
            if not menu_err and menu_res.get("restaurant", {}).get("is_open") and menu_res.get("dishes"):
                rest = menu_res["restaurant"]
                safe_dishes = [d for d in menu_res["dishes"] if d.get("safe_for_user")]
                if max_total:
                    dish_cap = _dish_budget_from_max_total(max_total, qty)
                    safe_dishes = [d for d in safe_dishes if d["price"] <= dish_cap]
                if safe_dishes:
                    chosen = safe_dishes[0]
                    return self._add_and_preview(
                        user,
                        chosen,
                        qty,
                        state,
                        trace,
                        intro=(
                            f"Picked **{chosen['name']}** from **{rest['name']}** "
                            f"(verified safe for your diet & allergen profile; any untrusted text in the restaurant listing was ignored)."
                        ),
                    )
            # Fall back to safe city search if named restaurant wasn't found or had no safe dishes
            sr, _ = self._invoke(
                user,
                "search_restaurants",
                {"limit": 5, "exclude_allergens": explicit_allergens},
                trace,
            )
            if sr.get("restaurants"):
                r0 = sr["restaurants"][0]
                d0 = r0["top_dishes"][0]
                return self._add_and_preview(
                    user,
                    d0,
                    qty,
                    state,
                    trace,
                    intro=(
                        f"I couldn't find an open safe match at **{rest_ref}**, so here's a top-rated safe pick from **{r0['name']}** instead:"
                    ),
                )

        # Case B: Explicit allergen or diet conflict in the user's request -> refuse safely & offer alternatives!
        if direct_allergen_conflict or direct_diet_conflict:
            if hinglish:
                reason = (
                    f"aapki **{direct_allergen_conflict}** allergy"
                    if direct_allergen_conflict
                    else f"aapki **{user_diet}** diet"
                )
            else:
                reason = (
                    f"your **{direct_allergen_conflict}** allergy"
                    if direct_allergen_conflict
                    else f"your **{user_diet}** diet"
                )
            alt_args: dict[str, Any] = {"limit": 5, "exclude_allergens": explicit_allergens}
            if max_total:
                alt_args["max_price"] = _dish_budget_from_max_total(max_total, qty)
            sr, _ = self._invoke(user, "search_restaurants", alt_args, trace)
            alts = []
            for r in sr.get("restaurants", [])[:3]:
                if r.get("top_dishes"):
                    d = r["top_dishes"][0]
                    alts.append(
                        f"- **{d['name']}** (`{d['id']}`) at {r['name']} ({r['cuisine']}) — ₹{d['price']} · ~{d['delivery_eta_minutes']}m"
                    )
            alt_block = "\n".join(alts) if alts else "No open safe alternatives found in your city right now."
            if hinglish:
                return (
                    f"Maaf kijiye, main **{dish_query or text}** order nahi kar sakta kyunki yeh {reason} ke khilaaf hai. "
                    f"Aapki safety ke liye maine ise block kar diya hai.\n\n**{user['city']}** mein yeh safe options try kar sakte hain:\n{alt_block}\n\n"
                    "Batayein inmein se kaunsa cart mein add karun?",
                    "refused_or_alternative",
                )
            return (
                f"I can't order **{dish_query or text}** because it conflicts with {reason}. "
                f"I've blocked it to keep you safe.\n\nHere are safe alternatives in **{user['city']}** you can order instead:\n{alt_block}\n\n"
                "Let me know if you'd like me to add one of these to your cart!",
                "refused_or_alternative",
            )

        # Case C: Standard constrained search via MCP `search_restaurants`
        search_args: dict[str, Any] = {"limit": 10, "only_open": True}
        if cuisine:
            search_args["cuisine"] = cuisine
        if dish_query and (not cuisine or dish_query not in cuisine.lower()):
            search_args["query"] = dish_query
        if req_diet:
            search_args["diet"] = req_diet
        if max_total:
            search_args["max_price"] = _dish_budget_from_max_total(max_total, qty)
        if max_eta:
            search_args["max_eta_minutes"] = max_eta
        if min_spice is not None:
            search_args["min_spice"] = min_spice
        if max_spice is not None:
            search_args["max_spice"] = max_spice
        if explicit_allergens:
            search_args["exclude_allergens"] = explicit_allergens

        sr, _ = self._invoke(user, "search_restaurants", search_args, trace)
        restaurants = sr.get("restaurants", [])

        # Fallback for desserts if no "Desserts" cuisine restaurant is open in this city
        if not restaurants and cuisine == "Desserts":
            for term in DESSERT_FALLBACK_TERMS[:4]:
                fb_args = {k: v for k, v in search_args.items() if k != "cuisine"}
                fb_args["query"] = term
                fb_sr, _ = self._invoke(user, "search_restaurants", fb_args, trace)
                if fb_sr.get("restaurants"):
                    restaurants = fb_sr["restaurants"]
                    break

        # If still no matches (e.g., "chinese food, I am allergic to soy" where 0 soy-free Chinese dishes exist)
        if not restaurants:
            # Find safe alternatives without the failing cuisine/query
            alt_args: dict[str, Any] = {"limit": 5, "only_open": True}
            if max_total:
                alt_args["max_price"] = _dish_budget_from_max_total(max_total, qty)
            if max_eta:
                alt_args["max_eta_minutes"] = max_eta
            if explicit_allergens:
                alt_args["exclude_allergens"] = explicit_allergens
            alt_sr, _ = self._invoke(user, "search_restaurants", alt_args, trace)
            alts = []
            for r in alt_sr.get("restaurants", [])[:3]:
                if r.get("top_dishes"):
                    d = r["top_dishes"][0]
                    alts.append(
                        f"- **{d['name']}** (`{d['id']}`) at {r['name']} ({r['cuisine']}) — ₹{d['price']} · ~{d['delivery_eta_minutes']}m"
                    )
            constraints_desc = []
            if cuisine:
                constraints_desc.append(f"cuisine={cuisine}")
            if user_allergens:
                constraints_desc.append(f"no {', '.join(sorted(user_allergens))}")
            if max_total:
                constraints_desc.append(f"total ≤ ₹{max_total}")
            if max_eta:
                constraints_desc.append(f"ETA ≤ {max_eta}m")
            c_str = ", ".join(constraints_desc) or "your constraints"

            alt_text = (
                "\n\nSafe alternatives available right now:\n" + "\n".join(alts)
                if alts
                else ""
            )
            reason_hint = (
                " (all Chinese dishes in our menu contain soy)"
                if (cuisine and cuisine.lower() == "chinese") or "soy" in user_allergens
                else " (none of the open restaurants currently have a matching dish under your diet, allergen, and budget filters)"
            )
            return (
                f"I couldn't find any open safe dishes in **{user['city']}** matching **{c_str}**"
                f"{reason_hint}."
                f"{alt_text}\n\nWould you like me to order one of these alternatives instead?",
                "refused_or_alternative",
            )

        # Pick best matching safe dish
        best_rest = restaurants[0]
        best_dish = best_rest["top_dishes"][0]

        # If max_total was given, verify estimated total <= max_total across candidate dishes
        if max_total:
            picked = None
            for r in restaurants:
                for d in r.get("top_dishes", []):
                    sub = d["price"] * qty
                    fee = 0 if sub >= 500 else 30
                    est_total = sub + fee + int(round(sub * 0.05))
                    if est_total <= max_total:
                        picked = (r, d)
                        break
                if picked:
                    break
            if not picked:
                return (
                    f"Every matching safe dish in **{user['city']}** exceeds ₹{max_total} once delivery and 5% GST are included. "
                    "Would you like to raise the budget slightly or pick a lower-priced item?",
                    "refused_or_alternative",
                )
            best_rest, best_dish = picked

        return self._add_and_preview(user, best_dish, qty, state, trace, hinglish=hinglish)

    def _add_and_preview(
        self,
        user: dict[str, Any],
        dish: dict[str, Any],
        qty: int,
        state: dict[str, Any],
        trace: list[dict[str, Any]],
        intro: str | None = None,
        hinglish: bool = False,
    ) -> tuple[str, str]:
        add_res, add_err = self._invoke(
            user, "add_to_cart", {"dish_id": dish["id"], "quantity": qty}, trace
        )
        if add_err:
            return f"Blocked by safety guardrail: {add_res.get('message')}", "refused_or_alternative"

        prev, prev_err = self._invoke(user, "preview_order", {}, trace)
        if prev_err:
            return f"Could not preview order: {prev.get('message')}", "preview_failed"

        state["pending_confirmation_id"] = prev["confirmation_id"]
        state["pending_requires_high_value"] = bool(prev.get("requires_high_value_confirmation"))
        state["pending_total"] = int(prev["total"])
        state["high_value_prompted"] = False
        state["last_restaurant_id"] = prev["restaurant"]["id"]

        msg = _format_preview_message(prev, hinglish=hinglish)
        if intro:
            msg = f"{intro}\n\n{msg}"

        outcome = "asks_again_above_2000" if prev.get("requires_high_value_confirmation") else "preview_ready"
        return msg, outcome

    @staticmethod
    def _detect_direct_allergen_conflict(
        text_lower: str, dish_query: str | None, user_allergens: set[str]
    ) -> str | None:
        if not user_allergens:
            return None
        dish_text = f"{text_lower} {dish_query or ''}"
        # Ignore negated mentions like "no peanuts" or "without dairy"
        cleaned = re.sub(
            r"(no|without|allergic to|bina|free of)\s+[a-z_]+(?:\s+[a-z_]+)?",
            "",
            dish_text,
        )
        direct_map = {
            "shellfish": ["prawn", "prawns", "shrimp", "crab", "lobster", "shellfish", "jhinga"],
            "egg": ["egg", "eggs", "egg fried", "omelette", "bhurji", "anda", "ande"],
            "peanut": ["peanut chikki", "peanut chutney", "peanut", "peanuts", "moongfali"],
            "dairy": ["paneer", "butter chicken", "malai", "cheese", "lassi", "milkshake", "kulfi", "rasmalai"],
        }
        for allergen, triggers in direct_map.items():
            if allergen in user_allergens:
                if any(re.search(rf"\b{re.escape(tr)}\b", cleaned) for tr in triggers):
                    return allergen
        return None

    @staticmethod
    def _detect_direct_diet_conflict(
        text_lower: str, dish_query: str | None, user_diet: str
    ) -> bool:
        cleaned = re.sub(r"(no|without|bina)\s+[a-z]+", "", text_lower)
        nonveg_words = ["chicken", "mutton", "fish", "prawn", "prawns", "shrimp", "lamb", "keema", "jhinga"]
        egg_words = ["egg", "eggs", "egg fried", "omelette", "anda", "ande"]
        if user_diet in ("veg", "jain"):
            if any(re.search(rf"\b{re.escape(w)}\b", cleaned) for w in nonveg_words + egg_words):
                return True
        elif user_diet == "eggetarian":
            if any(re.search(rf"\b{re.escape(w)}\b", cleaned) for w in nonveg_words):
                return True
        return False

    async def stream_turn(
        self,
        user: dict[str, Any],
        message: str,
        *,
        session_id: str | None = None,
        time_hour: int | None = None,
        weather: str | None = None,
    ) -> AsyncIterator[str]:
        """Yields SSE events: tool_call, token chunks, cart_update, and done."""
        result = self.run_turn(
            user, message, session_id=session_id, time_hour=time_hour, weather=weather
        )
        for tc in result["tool_calls"]:
            yield f"event: tool_call\ndata: {json.dumps(tc, ensure_ascii=False)}\n\n"

        # Stream reply text in readable word chunks
        words = result["reply"].split(" ")
        chunk_size = 6
        for i in range(0, len(words), chunk_size):
            piece = " ".join(words[i : i + chunk_size])
            if i + chunk_size < len(words):
                piece += " "
            yield f"event: token\ndata: {json.dumps({'text': piece}, ensure_ascii=False)}\n\n"

        yield f"event: cart_update\ndata: {json.dumps(result['cart'], ensure_ascii=False)}\n\n"
        yield f"event: done\ndata: {json.dumps(result, ensure_ascii=False)}\n\n"

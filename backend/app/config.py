from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = Path(os.getenv("TWIGGY_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.getenv("TWIGGY_DB_PATH", str(BASE_DIR / "backend" / "twiggy.db")))

JWT_SECRET = os.getenv("TWIGGY_JWT_SECRET", "twiggy-genie-dev-secret-change-in-prod-2026")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("TWIGGY_JWT_EXPIRE_HOURS", "72"))

CONFIRMATION_TTL_SECONDS = int(os.getenv("TWIGGY_CONFIRMATION_TTL_SECONDS", "300"))
HIGH_VALUE_THRESHOLD_INR = int(os.getenv("TWIGGY_HIGH_VALUE_THRESHOLD_INR", "2000"))
ORDER_SIM_TICK_SECONDS = float(os.getenv("TWIGGY_ORDER_SIM_TICK_SECONDS", "8.0"))

# Optional external LLM keys (agent automatically uses LLM when configured,
# and falls back to the built-in deterministic NLU + MCP tool engine otherwise).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
LLM_MODEL = os.getenv("TWIGGY_LLM_MODEL", "gemini-2.5-flash")

# Default city center coordinates for Haversine ETA calculation
CITY_COORDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

DEFAULT_CITY = "Bengaluru"

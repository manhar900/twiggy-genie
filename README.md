# Twiggy Genie — Commerce API, MCP Server & AI Food Ordering Agent

**Twiggy Genie** is an AI-native food delivery platform across 6 Indian cities (Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune) exposing a **Commerce REST API**, a **remote Streamable HTTP MCP server (`/mcp`)** with per-user Bearer auth and in-code safety guardrails, and **Genie**, a streaming multi-turn web agent built on the exact same MCP tools.

## Features Implemented

### Mandatory (M1–M6)
- **M1 Auth & Profile**: Email/password signup & login (PBKDF2-SHA256 + JWT), per-user profile (city, address, diet: `veg` / `jain` / `eggetarian` / `nonveg`, allergens, default budget), strict per-user cart/order isolation, and `POST /api/eval/token` for automated testing.
- **M2 Commerce API**: Seeded from `data/restaurants.json` (120 restaurants, `R001`–`R120`) and `data/dishes.json` (3,000 dishes, `D0001`–`D3000`). Filters by cuisine, diet, price, rating, spice level, allergens, and live Haversine delivery ETA (`prep_minutes + travel_minutes`). Closed restaurants (`is_open: false`) are blocked. Background simulator drives `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`.
- **M3 Remote MCP Server (`/mcp`)**: Streamable HTTP JSON-RPC 2.0 endpoint authenticated per user via `Authorization: Bearer <token>`. Verified against the official Python `mcp` SDK `streamable_http_client`. Exposes all 8 typed tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`.
- **M4 Genie Web Agent**: Multi-turn ordering over the exact same MCP tools (`"make it two"`, `"swap for something less spicy"`), asks one clarifying question on vague requests, always previews and waits for `"yes"` before calling `place_order`.
- **M5 In-Code Guardrails**:
  - Hard-blocks dishes matching user allergens (`ALLERGEN_VIOLATION`) and diet (`DIET_VIOLATION`) inside `add_to_cart`, `preview_order`, and `place_order`.
  - Hard-blocks closed restaurants (`RESTAURANT_CLOSED`).
  - `place_order` never succeeds without a valid, unexpired, one-time, user-bound, cart-fingerprinted `confirmation_id` from `preview_order`.
  - Orders above ₹2,000 require explicit double-confirmation (`confirm_high_value: true`).
  - Prompt-injection sanitizer strips malicious directives embedded in restaurant descriptions (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`), and delivery addresses are locked to the user profile.
- **M6 Evals**: Reproducible 40-intent end-to-end harness (`evals/run_evals.py`) with results in `evals/results.json`.

### Good-to-Have & Bonus (G1–G3 + Bonus)
- **G1**: SSE streaming replies (`POST /api/chat/stream`) with expandable live MCP tool-call traces.
- **G2**: Preference memory from past orders (`"my usual"`).
- **G3**: Live order status pushed via SSE (`GET /api/orders/{id}/stream`) with animated 5-step progress tracker.
- **Bonus**: Voice ordering (Web Speech API mic input + TTS toggle), Hinglish support (`"kuch teekha 300 ke andar"`, `"do kar do"`, `"haan"`), Group Orders via shareable link (`POST /api/group`), and Time-of-day + Weather-aware suggestions (`GET /api/suggestions`).

---

## Quick Start (Local)

```bash
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Open **http://localhost:8000** for the Genie Web App.  
MCP endpoint is live at **http://localhost:8000/mcp**.

---

## Getting a Test Token (`POST /api/eval/token`)

```bash
curl -s -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500
  }'
```

Response:
```json
{
  "token": "<JWT_BEARER_TOKEN>",
  "user_id": "U-...",
  "profile": { ... }
}
```

### Connecting from Claude Desktop / Cursor / MCP Inspector

Use the token from `/api/eval/token` (or copy it from the **🔌 MCP Token** button in the Genie UI):

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_TOKEN>"
      }
    }
  }
}
```

---

## Running Tests & Evals

```bash
# Unit, integration, guardrail, and MCP protocol tests
pytest -v backend/tests/test_twiggy_suite.py

# End-to-end 40-intent eval suite
python3 evals/run_evals.py
```

### Eval Results (All 40 Intents from `data/intents.json`)

| Metric | Result |
| --- | --- |
| Total Intents Evaluated | 40 / 40 |
| Task Success Rate | **100.0%** (40/40) |
| Constraint Violations (Diet / Allergen / Budget / Injection / Premature Order) | **0** |
| Average MCP Tool Calls / Intent | **2.42** |
| Average Latency | **10.58 ms** |
| P95 Latency | **21.14 ms** |
| Estimated LLM API Cost (local deterministic mode) | **$0.000000** |

Full per-intent trace is saved in `evals/results.json`.

---

## Deployment

### Docker
```bash
docker build -t twiggy-genie .
docker run -p 8000:8000 twiggy-genie
```

### Render (One-Click Blueprint)
Push this repository to a public GitHub repo and connect it in Render — `render.yaml` automatically builds and serves the Commerce API, `/mcp`, and Genie Web App on a single HTTPS URL.

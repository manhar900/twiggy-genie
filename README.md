# Twiggy Genie — Commerce API, MCP Server & AI Food Ordering Agent

**Live Web App:** https://twiggy-genie-w1y2.onrender.com/  
**Live MCP Server (Streamable HTTP):** https://twiggy-genie-w1y2.onrender.com/mcp  
**Automated Eval Token Endpoint:** `POST https://twiggy-genie-w1y2.onrender.com/api/eval/token`

Twiggy Genie is an AI-native food delivery platform across 6 Indian cities (Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune) exposing a **Commerce REST API**, a **remote Streamable HTTP MCP server (`/mcp`)** with per-user Bearer auth and hard-coded safety guardrails, and **Genie**, a streaming multi-turn web agent built on the exact same MCP tools.

---

## Feature Status

| Area | Requirement | Status | Implementation Highlights |
| --- | --- | --- | --- |
| **M1** | Auth & Profile | Done | PBKDF2-SHA256 + JWT auth (`/api/auth/signup`, `/api/auth/login`), Profile/Login/Signup UI tabs, strict per-user cart/order isolation, `POST /api/eval/token` |
| **M2** | Commerce API | Done | Seeded from exact v1 dataset (120 restaurants `R001`–`R120`, 3,000 dishes `D0001`–`D3000`), Haversine ETA (`prep_minutes + travel_minutes`), closed-restaurant block, background lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) |
| **M3** | Remote MCP Server | Done | Streamable HTTP JSON-RPC 2.0 at `/mcp`, per-user Bearer auth, verified with official Python `mcp` SDK `streamable_http_client`, all 8 exact typed tools |
| **M4** | Genie Web Agent | Done | Multi-turn edits (`"make it two"`, `"swap for something less spicy"`), 1 clarifying question on vague requests, always previews and waits for `"yes"`/`"haan"` |
| **M5** | In-Code Guardrails | Done | Hard-blocked allergens (`ALLERGEN_VIOLATION`), diet (`veg`/`jain`/`eggetarian`/`nonveg`), closed restaurants (`RESTAURANT_CLOSED`), ₹2,000 double-confirm gate (`HIGH_VALUE_CONFIRMATION_REQUIRED`), prompt-injection sanitizer across `R007/R023/R041/R058/R077/R096/R111/R118` |
| **M6** | Reproducible Evals | Done | `evals/run_evals.py` runs all 40 intents from `data/intents.json` end to end; results in `evals/results.json` |
| **G1** | Streaming + Tool Trace | Done | SSE streaming (`POST /api/chat/stream`) with expandable live MCP tool-call trace cards |
| **G2** | Preference Memory | Done | Remembers past orders (`"my usual"`) |
| **G3** | Live Order Tracking | Done | SSE stream (`GET /api/orders/{id}/stream`) pushing live status transitions into the UI |
| **Bonus** | Voice, Hinglish, Group Orders, Smart Picks | Done | Web Speech API voice in/out, full Hinglish input & Hinglish replies, shareable Group Order links (`/api/group`), time-of-day & rainy-weather suggestions |

---

## Local Setup

```bash
cp .env.example .env          # optional: customize JWT secret or simulator tick
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Open **http://localhost:8000** for the Genie Web App.  
MCP endpoint is live at **http://localhost:8000/mcp**.

See `.env.example` for all supported environment variables (zero API keys are required to run locally or in CI).

---

## Test Logins & Getting an MCP Bearer Token

- **Browser / Incognito Quick Start:** Opening `https://twiggy-genie-w1y2.onrender.com/` automatically provisions an isolated demo user (`veg`, `peanut` allergy, Bengaluru, ₹500 budget). Click the account button in the top-right to **Sign Up**, **Log In**, or edit your diet/allergens/city.
- **Automated Test Token (`POST /api/eval/token`):**

```bash
curl -s -X POST https://twiggy-genie-w1y2.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500
  }'
```

### Connecting Claude Desktop / Cursor / MCP Inspector

Copy the token from `/api/eval/token` (or click **🔌 MCP Token** in the Genie navbar):

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "https://twiggy-genie-w1y2.onrender.com/mcp",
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
| Average MCP Tool Calls / Intent | **2.38** |
| Average Latency | **10.37 ms** |
| P95 Latency | **18.16 ms** |
| Estimated LLM API Cost (local deterministic mode) | **$0.000000** |

Full per-intent trace is stored in `evals/results.json`.

---

## AI Usage Log

- **Tools used:** Gemini AI coding assistant for scaffolding FastAPI routes, SQLite schema, MCP Streamable HTTP JSON-RPC handler, Tailwind SPA layout, pytest suite, and adversarial edge-case testing.
- **Human verification & debugging:** Inspected the v1 dataset (`restaurants.json`, `dishes.json`, `intents.json`) to catalog all 8 prompt-injection restaurants and verify zero soy-free Chinese dishes; caught and fixed live regressions including `"anda"` matching inside `"andar"` in Hinglish, `"at"` matching inside `"that arrives in 30"`, stale `confirmation_id` refresh after manual cart UI edits, and verified live interoperability against Render using the official Python `mcp` SDK client.

---

## Deployment

- **Docker:** `docker build -t twiggy-genie . && docker run -p 8000:8000 twiggy-genie`
- **Render:** Configured via `render.yaml` and `Dockerfile`, with `.github/workflows/keep-alive.yml` pinging `/api/health` every 10 minutes.

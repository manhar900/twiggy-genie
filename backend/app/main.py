from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import auth, commerce
from .agent import GenieAgent
from .config import BASE_DIR, ORDER_SIM_TICK_SECONDS
from .db import init_and_seed_db
from .guardrails import GuardrailViolation
from .mcp_server import router as mcp_router
from .models import (
    AddToCartRequest,
    ChatRequest,
    EvalTokenRequest,
    GroupOrderAddItemRequest,
    GroupOrderCreateRequest,
    LoginRequest,
    PlaceOrderRequest,
    ProfileUpdateRequest,
    SignupRequest,
    UpdateCartItemRequest,
)

_sim_task: asyncio.Task[None] | None = None
agent = GenieAgent()


async def _order_simulator_loop() -> None:
    while True:
        try:
            await asyncio.sleep(ORDER_SIM_TICK_SECONDS)
            commerce.advance_active_orders()
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(2.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _sim_task
    init_and_seed_db()
    _sim_task = asyncio.create_task(_order_simulator_loop())
    try:
        yield
    finally:
        if _sim_task:
            _sim_task.cancel()
            try:
                await _sim_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Twiggy Genie — Commerce API, MCP Server & AI Web Agent",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


@app.exception_handler(GuardrailViolation)
async def guardrail_exception_handler(_request: Request, exc: GuardrailViolation):
    status_code = 404 if exc.code.endswith("NOT_FOUND") else 400
    return JSONResponse(status_code=status_code, content=exc.to_dict())


# Mount Streamable HTTP MCP Server at /mcp
app.include_router(mcp_router)


# --- Health ---

@app.get("/api/health")
def health():
    return {"status": "ok", "service": "twiggy-genie", "mcp_endpoint": "/mcp"}


# --- Required Automated Eval Token Contract ---

@app.post("/api/eval/token")
def issue_eval_token(body: EvalTokenRequest):
    return auth.create_eval_user_and_token(
        diet=body.diet,
        allergens=body.allergens,
        city=body.city,
        budget=body.budget,
        address=body.address,
        name=body.name,
    )


# --- M1: Auth & Profile ---

@app.post("/api/auth/signup")
def signup(body: SignupRequest):
    user = auth.create_user(
        email=body.email,
        password=body.password,
        name=body.name,
        city=body.city,
        address=body.address,
        diet=body.diet,
        allergens=body.allergens,
        budget=body.budget,
    )
    token = auth.create_access_token(user["id"])
    return {"token": token, "user": user}


@app.post("/api/auth/login")
def login(body: LoginRequest):
    user = auth.authenticate_user(body.email, body.password)
    token = auth.create_access_token(user["id"])
    return {"token": token, "user": user}


@app.get("/api/profile")
def get_profile(user: dict[str, Any] = Depends(auth.get_current_user)):
    return {"user": user, "usual": commerce.get_user_usual(user)}


@app.patch("/api/profile")
def patch_profile(
    body: ProfileUpdateRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    updated = auth.update_user_profile(user["id"], body.model_dump(exclude_none=True))
    return {"user": updated}


# --- M2: Commerce API ---

@app.get("/api/restaurants")
def api_search_restaurants(
    city: Optional[str] = None,
    query: Optional[str] = None,
    cuisine: Optional[str] = None,
    diet: Optional[str] = None,
    veg_only: bool = False,
    jain_only: bool = False,
    max_price: Optional[int] = None,
    min_rating: Optional[float] = None,
    max_eta_minutes: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    only_open: bool = True,
    limit: int = Query(default=15, ge=1, le=30),
    user: dict[str, Any] = Depends(auth.get_current_user),
):
    return commerce.search_restaurants(
        user,
        city=city,
        query=query,
        cuisine=cuisine,
        diet=diet,
        veg_only=veg_only,
        jain_only=jain_only,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice=min_spice,
        max_spice=max_spice,
        only_open=only_open,
        limit=limit,
    )


@app.get("/api/restaurants/{restaurant_id}/menu")
def api_get_menu(
    restaurant_id: str,
    only_safe: bool = False,
    max_price: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    max_eta_minutes: Optional[int] = None,
    query: Optional[str] = None,
    user: dict[str, Any] = Depends(auth.get_current_user),
):
    return commerce.get_menu(
        user,
        restaurant_id,
        only_safe=only_safe,
        max_price=max_price,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta_minutes=max_eta_minutes,
        query=query,
    )


@app.get("/api/cart")
def api_view_cart(user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.view_cart(user)


@app.post("/api/cart/items")
def api_add_to_cart(
    body: AddToCartRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    return commerce.add_to_cart(user, body.dish_id, body.quantity)


@app.patch("/api/cart/items")
def api_update_cart_item(
    body: UpdateCartItemRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    return commerce.update_cart_item(user, body.dish_id, body.quantity)


@app.delete("/api/cart")
def api_clear_cart(user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.clear_cart(user)


@app.post("/api/orders/preview")
def api_preview_order(user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.preview_order(user)


@app.post("/api/orders")
def api_place_order(
    body: PlaceOrderRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    return commerce.place_order(
        user, body.confirmation_id, confirm_high_value=body.confirm_high_value
    )


@app.get("/api/orders")
def api_list_orders(user: dict[str, Any] = Depends(auth.get_current_user)):
    return {"orders": commerce.list_orders(user)}


@app.get("/api/orders/{order_id}")
def api_track_order(order_id: str, user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.track_order(user, order_id)


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(order_id: str, user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.cancel_order(user, order_id)


@app.get("/api/orders/{order_id}/stream")
async def api_stream_order_status(
    order_id: str,
    token: Optional[str] = None,
    request: Request = None,  # type: ignore[assignment]
):
    """G3: Live order tracking pushed via SSE into the Genie chat."""
    bearer = token
    if not bearer and request is not None:
        bearer = auth.extract_bearer_token(request)
    if not bearer:
        raise HTTPException(status_code=401, detail="Missing token")
    user_id = auth.decode_access_token(bearer)
    user = auth.get_user_by_id(user_id)
    # Verify ownership immediately
    initial = commerce.track_order(user, order_id)

    async def _event_stream():
        last_status = None
        current = initial
        for _ in range(60):
            if current["status"] != last_status:
                last_status = current["status"]
                yield f"event: order_status\ndata: {json.dumps(current, ensure_ascii=False)}\n\n"
            if current["status"] in ("DELIVERED", "CANCELLED"):
                break
            await asyncio.sleep(2.0)
            current = commerce.track_order(user, order_id)

    return StreamingResponse(_event_stream(), media_type="text/event-stream")


@app.post("/api/simulator/tick")
def api_simulator_tick(user: dict[str, Any] = Depends(auth.get_current_user)):
    updated = commerce.advance_active_orders()
    mine = [o for o in updated if o["user_id"] == user["id"]]
    return {"advanced_count": len(mine), "orders": mine}


# --- M4 + G1 + G2 + Bonus: Genie Agent & Suggestions ---

@app.post("/api/chat")
def api_chat(body: ChatRequest, user: dict[str, Any] = Depends(auth.get_current_user)):
    return agent.run_turn(
        user,
        body.message,
        session_id=body.session_id,
        time_hour=body.time_hour,
        weather=body.weather,
    )


@app.post("/api/chat/stream")
async def api_chat_stream(
    body: ChatRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    return StreamingResponse(
        agent.stream_turn(
            user,
            body.message,
            session_id=body.session_id,
            time_hour=body.time_hour,
            weather=body.weather,
        ),
        media_type="text/event-stream",
    )


@app.get("/api/suggestions")
def api_suggestions(
    time_hour: Optional[int] = Query(default=None, ge=0, le=23),
    weather: Optional[str] = None,
    user: dict[str, Any] = Depends(auth.get_current_user),
):
    return commerce.get_smart_suggestions(user, time_hour=time_hour, weather=weather)


# --- Bonus: Group Orders ---

@app.post("/api/group")
def api_create_group(
    body: GroupOrderCreateRequest, user: dict[str, Any] = Depends(auth.get_current_user)
):
    return commerce.create_group_order(user, title=body.title, restaurant_id=body.restaurant_id)


@app.get("/api/group/{code}")
def api_get_group(code: str):
    return commerce.get_group_order(code)


@app.post("/api/group/{code}/items")
def api_add_group_item(code: str, body: GroupOrderAddItemRequest):
    return commerce.add_group_order_item(
        code, body.participant_name, body.dish_id, body.quantity
    )


@app.post("/api/group/{code}/import")
def api_import_group(code: str, user: dict[str, Any] = Depends(auth.get_current_user)):
    return commerce.import_group_order_to_cart(user, code)


# --- Frontend SPA ---

FRONTEND_INDEX = BASE_DIR / "frontend" / "public" / "index.html"


@app.get("/")
def serve_frontend():
    if FRONTEND_INDEX.exists():
        return FileResponse(str(FRONTEND_INDEX))
    return JSONResponse({"message": "Twiggy Genie API is running. MCP endpoint at /mcp."})

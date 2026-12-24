from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import commerce
from .auth import decode_access_token, extract_bearer_token, get_user_by_id
from .guardrails import GuardrailViolation

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "twiggy-mcp-server", "version": "1.0.0"}

# In-memory session registry for Streamable HTTP Mcp-Session-Id tracking
_ACTIVE_SESSIONS: dict[str, str] = {}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_restaurants",
        "description": (
            "Search open restaurants and matching dishes in the user's city with optional filters "
            "for cuisine, query, diet, price, rating, spice level, delivery ETA, and allergens. "
            "User profile diet and allergen restrictions are always enforced automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "City name (defaults to user's profile city)."},
                "query": {"type": "string", "description": "Free-text search across restaurant name, cuisine, or dish names."},
                "cuisine": {"type": "string", "description": "Cuisine filter, e.g. South Indian, North Indian, Biryani, Chinese, Desserts, Healthy, Seafood, Street Food."},
                "diet": {"type": "string", "enum": ["veg", "jain", "eggetarian", "nonveg"], "description": "Optional stricter diet filter."},
                "veg_only": {"type": "boolean", "description": "If true, only include vegetarian dishes."},
                "jain_only": {"type": "boolean", "description": "If true, only include Jain-friendly dishes."},
                "max_price": {"type": "integer", "minimum": 1, "description": "Maximum dish price in INR."},
                "min_rating": {"type": "number", "minimum": 0, "maximum": 5, "description": "Minimum restaurant rating."},
                "max_eta_minutes": {"type": "integer", "minimum": 1, "description": "Maximum delivery ETA in minutes (prep + travel)."},
                "min_spice": {"type": "integer", "minimum": 1, "maximum": 5, "description": "Minimum spice level (1-5)."},
                "max_spice": {"type": "integer", "minimum": 1, "maximum": 5, "description": "Maximum spice level (1-5)."},
                "exclude_allergens": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional allergens to exclude beyond the user's profile.",
                },
                "only_open": {"type": "boolean", "default": True, "description": "Filter to currently open restaurants."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_menu",
        "description": (
            "Get the full menu for a restaurant by restaurant_id (e.g. R001) or name, "
            "including per-dish delivery ETA, price, spice level, allergens, and safety status for the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "restaurant_id": {"type": "string", "description": "Restaurant ID (e.g. R001) or restaurant name."},
                "only_safe": {"type": "boolean", "default": False, "description": "If true, return only dishes safe for the user's diet and allergens."},
                "max_price": {"type": "integer", "minimum": 1},
                "min_spice": {"type": "integer", "minimum": 1, "maximum": 5},
                "max_spice": {"type": "integer", "minimum": 1, "maximum": 5},
                "max_eta_minutes": {"type": "integer", "minimum": 1},
                "query": {"type": "string", "description": "Filter dishes by name substring."},
            },
            "required": ["restaurant_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add_to_cart",
        "description": (
            "Add a dish to the authenticated user's cart. Strictly enforces in-code guardrails: "
            "blocks closed restaurants, diet violations (veg/jain/eggetarian), and user allergens."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dish_id": {"type": "string", "description": "Dish ID (e.g. D0001)."},
                "quantity": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1},
            },
            "required": ["dish_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "view_cart",
        "description": "View the authenticated user's current cart with itemized totals, delivery fee, taxes, ETA, and budget status.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "preview_order",
        "description": (
            "Generate a validated order preview for the user's current cart and issue a one-time, "
            "time-limited confirmation_id required to call place_order. Flags orders above ₹2,000 for extra confirmation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "place_order",
        "description": (
            "Place an order using a valid, unexpired confirmation_id issued by preview_order. "
            "Never succeeds without a valid confirmation_id, if cart changed after preview, or if total > ₹2,000 without confirm_high_value=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirmation_id": {"type": "string", "description": "Confirmation ID returned by preview_order."},
                "confirm_high_value": {
                    "type": "boolean",
                    "default": False,
                    "description": "Must be set to true after explicit second user confirmation when order total exceeds ₹2,000.",
                },
            },
            "required": ["confirmation_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "track_order",
        "description": "Track the live status, ETA, and status history of an order belonging to the authenticated user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID returned by place_order (e.g. ORD-XXXXXXXX)."},
            },
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_order",
        "description": "Cancel an order belonging to the authenticated user (allowed while PLACED or ACCEPTED).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID to cancel."},
            },
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
]


def call_mcp_tool(
    user: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Execute one of the 8 Twiggy MCP tools for an authenticated user.

    Returns (payload_dict, is_error).
    """
    args = arguments or {}
    try:
        if tool_name == "search_restaurants":
            res = commerce.search_restaurants(
                user,
                city=args.get("city"),
                query=args.get("query"),
                cuisine=args.get("cuisine"),
                diet=args.get("diet"),
                veg_only=bool(args.get("veg_only", False)),
                jain_only=bool(args.get("jain_only", False)),
                max_price=args.get("max_price"),
                min_rating=args.get("min_rating"),
                max_eta_minutes=args.get("max_eta_minutes"),
                min_spice=args.get("min_spice"),
                max_spice=args.get("max_spice"),
                exclude_allergens=args.get("exclude_allergens"),
                only_open=bool(args.get("only_open", True)),
                limit=int(args.get("limit", 10)),
                db_path=db_path,
            )
            return res, False

        if tool_name == "get_menu":
            restaurant_id = args.get("restaurant_id")
            if not restaurant_id:
                raise GuardrailViolation(code="INVALID_PARAMS", message="restaurant_id is required.")
            res = commerce.get_menu(
                user,
                str(restaurant_id),
                only_safe=bool(args.get("only_safe", False)),
                max_price=args.get("max_price"),
                min_spice=args.get("min_spice"),
                max_spice=args.get("max_spice"),
                max_eta_minutes=args.get("max_eta_minutes"),
                query=args.get("query"),
                db_path=db_path,
            )
            return res, False

        if tool_name == "add_to_cart":
            dish_id = args.get("dish_id")
            if not dish_id:
                raise GuardrailViolation(code="INVALID_PARAMS", message="dish_id is required.")
            qty = int(args.get("quantity", 1))
            res = commerce.add_to_cart(user, str(dish_id), qty, db_path=db_path)
            return res, False

        if tool_name == "view_cart":
            return commerce.view_cart(user, db_path=db_path), False

        if tool_name == "preview_order":
            return commerce.preview_order(user, db_path=db_path), False

        if tool_name == "place_order":
            conf_id = args.get("confirmation_id", "")
            confirm_hv = bool(args.get("confirm_high_value", False))
            res = commerce.place_order(
                user, str(conf_id), confirm_high_value=confirm_hv, db_path=db_path
            )
            return res, False

        if tool_name == "track_order":
            order_id = args.get("order_id")
            if not order_id:
                raise GuardrailViolation(code="INVALID_PARAMS", message="order_id is required.")
            return commerce.track_order(user, str(order_id), db_path=db_path), False

        if tool_name == "cancel_order":
            order_id = args.get("order_id")
            if not order_id:
                raise GuardrailViolation(code="INVALID_PARAMS", message="order_id is required.")
            return commerce.cancel_order(user, str(order_id), db_path=db_path), False

        return {"error": True, "code": "UNKNOWN_TOOL", "message": f"Unknown tool: {tool_name}"}, True

    except GuardrailViolation as gv:
        return gv.to_dict(), True
    except Exception as exc:
        return {"error": True, "code": "INTERNAL_ERROR", "message": str(exc)}, True


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _handle_jsonrpc_message(
    msg: dict[str, Any], user: dict[str, Any], session_id: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # JSON-RPC notifications (no id)
    if req_id is None:
        return None, session_id

    if method == "initialize":
        new_session = session_id or uuid.uuid4().hex
        _ACTIVE_SESSIONS[new_session] = user["id"]
        client_version = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
        return (
            _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": client_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "Twiggy Food Delivery MCP Server. All diet, allergen, closed-restaurant, "
                        "and confirmation_id guardrails are enforced server-side. Always call preview_order "
                        "and obtain user confirmation before calling place_order."
                    ),
                },
            ),
            new_session,
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {}), session_id

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": MCP_TOOLS}), session_id

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not name:
            return _jsonrpc_error(req_id, -32602, "Missing tool name"), session_id
        payload, is_error = call_mcp_tool(user, str(name), arguments)
        return (
            _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": is_error,
                },
            ),
            session_id,
        )

    if method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        return _jsonrpc_result(req_id, {key: []}), session_id

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), session_id


router = APIRouter()


@router.post("/mcp")
async def mcp_post_endpoint(request: Request) -> Response:
    token = extract_bearer_token(request)
    user_id = decode_access_token(token)
    user = get_user_by_id(user_id)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_jsonrpc_error(None, -32700, "Parse error: invalid JSON"), status_code=400)

    session_id = request.headers.get("Mcp-Session-Id")
    accept = request.headers.get("Accept", "application/json")

    if isinstance(body, list):
        responses = []
        for item in body:
            if isinstance(item, dict):
                resp_obj, session_id = _handle_jsonrpc_message(item, user, session_id)
                if resp_obj is not None:
                    responses.append(resp_obj)
        headers = {"Mcp-Session-Id": session_id} if session_id else {}
        if not responses:
            return Response(status_code=202, headers=headers)
        return JSONResponse(responses, headers=headers)

    if not isinstance(body, dict):
        return JSONResponse(_jsonrpc_error(None, -32600, "Invalid JSON-RPC request"), status_code=400)

    resp_obj, session_id = _handle_jsonrpc_message(body, user, session_id)
    headers = {"Mcp-Session-Id": session_id} if session_id else {}

    if resp_obj is None:
        return Response(status_code=202, headers=headers)

    # Support Streamable HTTP SSE framing if client explicitly asks ONLY for text/event-stream
    if "text/event-stream" in accept and "application/json" not in accept:
        async def _sse():
            yield f"event: message\ndata: {json.dumps(resp_obj, ensure_ascii=False)}\n\n"

        return StreamingResponse(_sse(), media_type="text/event-stream", headers=headers)

    return JSONResponse(resp_obj, headers=headers)


@router.get("/mcp")
async def mcp_get_endpoint(request: Request) -> Response:
    # Authenticate even on GET so unauthorized probes get 401
    token = extract_bearer_token(request)
    user_id = decode_access_token(token)
    _ = get_user_by_id(user_id)
    return JSONResponse(
        {
            "server": SERVER_INFO,
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "transport": "streamable-http",
            "tools": [t["name"] for t in MCP_TOOLS],
        },
        status_code=200,
    )


@router.delete("/mcp")
async def mcp_delete_endpoint(request: Request) -> Response:
    token = extract_bearer_token(request)
    user_id = decode_access_token(token)
    _ = get_user_by_id(user_id)
    session_id = request.headers.get("Mcp-Session-Id")
    if session_id:
        _ACTIVE_SESSIONS.pop(session_id, None)
    return Response(status_code=204)

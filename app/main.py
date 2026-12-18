from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.policy import ToolError, authenticate_caller
from app.registry import TOOL_REGISTRY
from app.store import store
from app.tools import TOOL_HANDLERS

app = FastAPI(title="Alcovia Assistant Tool Service", version="1.0.0")


def _error_response(code: str, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error": {"code": code, "message": message}},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error_response("invalid_request", f"Invalid request payload: {exc.errors()}", status_code=400)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = "not_found" if exc.status_code == 404 else "invalid_request"
    return _error_response(code, str(exc.detail), status_code=exc.status_code)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "now": store.now.isoformat(), "timezone": store.timezone_name}


@app.get("/tools")
def get_tools() -> dict[str, Any]:
    return {"tools": TOOL_REGISTRY}


@app.post("/reset")
def reset_state() -> dict[str, Any]:
    store.reset()
    return {"ok": True, "data": {"status": "reset"}}


@app.post("/tools/{tool_name}")
async def call_tool(tool_name: str, request: Request) -> JSONResponse:
    handler = TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return _error_response("not_found", f"Unknown tool '{tool_name}'.", status_code=404)

    try:
        body = await request.json()
    except Exception:
        return _error_response("invalid_request", "Request body must be valid JSON.", status_code=400)

    if not isinstance(body, dict):
        return _error_response("invalid_request", "Request body must be a JSON object.", status_code=400)

    args = body.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return _error_response("invalid_request", "'args' must be a JSON object.")

    try:
        caller = authenticate_caller(store, body.get("caller_id"), body.get("role"))
        data = handler(store, caller, args)
        return JSONResponse(status_code=200, content={"ok": True, "data": data})
    except ToolError as err:
        return _error_response(err.code, err.message, status_code=200)

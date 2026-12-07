"""Long-term memory JSON endpoints."""

from __future__ import annotations

from aiohttp import web

from ...services import memory as memory_service
from ..handlers.memory import store_from
from .envelope import error, ok


async def index(request: web.Request) -> web.Response:
    query = request.query.get("q") or None
    items = await memory_service.list_all(store_from(request), query)
    return ok({"memories": items, "enabled": memory_service.enabled()})


async def create(request: web.Request) -> web.Response:
    body = await request.json()
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, str) or not content.strip():
        return error("missing_field", "content is required", status=400)
    result = await memory_service.add(store_from(request), content)
    if "error" in result:
        return error("invalid_field", str(result["error"]), status=400)
    return ok(result, status=201)


async def delete(request: web.Request) -> web.Response:
    try:
        memory_id = int(request.match_info["id"])
    except ValueError:
        return error("not_found", "no such memory", status=404)
    result = await memory_service.delete(store_from(request), memory_id)
    if "error" in result:
        return error("not_found", str(result["error"]), status=404)
    return ok(result)

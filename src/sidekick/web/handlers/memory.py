"""Long-term memory page: see what the assistant remembers, add or delete."""

from __future__ import annotations

from typing import Any

import aiohttp_jinja2
from aiohttp import web

from ...services import memory as memory_service
from ..helpers import read_form

MEMORY_STORE_KEY = "memory_store"


def store_from(request: web.Request) -> Any:
    store = request.config_dict.get(MEMORY_STORE_KEY)
    if store is None:
        raise web.HTTPServiceUnavailable(reason="memory store not ready")
    return store


@aiohttp_jinja2.template("memory/list.html")
async def index(request: web.Request) -> dict[str, Any]:
    memories = await memory_service.list_all(store_from(request))
    return {"memories": memories, "enabled": memory_service.enabled()}


async def create(request: web.Request) -> web.Response:
    form = await read_form(request)
    content = str(form.get("content", "")).strip()
    result = await memory_service.add(store_from(request), content)
    if "error" in result:
        raise web.HTTPBadRequest(reason=result["error"])
    raise web.HTTPSeeOther(location="/memory")


async def delete(request: web.Request) -> web.Response:
    try:
        memory_id = int(request.match_info["id"])
    except ValueError as exc:
        raise web.HTTPNotFound(reason="no such memory") from exc
    result = await memory_service.delete(store_from(request), memory_id)
    if "error" in result:
        raise web.HTTPNotFound(reason=result["error"])
    raise web.HTTPSeeOther(location="/memory")

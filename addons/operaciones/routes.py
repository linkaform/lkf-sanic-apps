# -*- coding: utf-8 -*-
# Rutas del módulo Operaciones: pantalla Operaciones > Tareas del front clave10.
# Las llama app/modules/operaciones/items/scripts/Operaciones/tareas_sdk.py.
# Mismo patrón que base/routes.py (Usuarios): el usuario sale del JWT que el
# middleware de auth deja en el contexto del request.
import asyncio

from sanic import Blueprint
from sanic.request import Request
from sanic.response import json

from config.account_settings import *

from lkf_addons.operaciones.app import Tareas

tareas_service = Tareas(settings)

operaciones_bp = Blueprint("operaciones", url_prefix="/operaciones")


def _payload(request: Request) -> dict:
    try:
        if request.json:
            return request.json
    except Exception:
        pass
    return {}


@operaciones_bp.post("/list_tareas")
async def post_list_tareas(request: Request):
    p = _payload(request)
    response = tareas_service.list_tareas(
        page=p.get('page', 1), page_size=p.get('page_size'),
        status=p.get('status'), priority=p.get('priority'),
        responsible=p.get('responsible'), search=p.get('search', ''),
        overdue=p.get('overdue'), facets=p.get('facets') or [],
        dateFrom=p.get('dateFrom', ''), dateTo=p.get('dateTo', ''), filterDate=p.get('filterDate', ''),
    )
    return json({"data": response}, status=200)


@operaciones_bp.get("/get_search_fields")
async def get_get_search_fields(request: Request):
    response = await asyncio.to_thread(tareas_service.get_search_fields)
    return json({"data": response}, status=200)


@operaciones_bp.post("/count_tareas")
async def post_count_tareas(request: Request):
    p = _payload(request)
    response = tareas_service.count_tareas(
        facets=p.get('facets') or [], candidates=p.get('candidates') or [],
        dateFrom=p.get('dateFrom', ''), dateTo=p.get('dateTo', ''), filterDate=p.get('filterDate', ''),
    )
    return json({"data": response}, status=200)


@operaciones_bp.post("/get_tarea")
async def post_get_tarea(request: Request):
    return json({"data": tareas_service.get_tarea(_payload(request).get('id', ''))}, status=200)


@operaciones_bp.get("/get_tarea_options")
async def get_get_tarea_options(request: Request):
    response = await asyncio.to_thread(tareas_service.get_tarea_options)
    return json({"data": response}, status=200)


@operaciones_bp.post("/create_tarea")
async def post_create_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.create_tarea,
        title=p.get('title', ''), description=p.get('description', ''),
        responsible=p.get('responsible'), due_date=p.get('due_date', ''),
        priority=p.get('priority', ''), evidences=p.get('evidences'),
        photos=p.get('photos'),
    )
    return json({"data": response}, status=200)


@operaciones_bp.post("/update_tarea")
async def post_update_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.update_tarea,
        id=p.get('id', ''), title=p.get('title'), description=p.get('description'),
        responsible=p.get('responsible'), due_date=p.get('due_date'),
        priority=p.get('priority'), evidences=p.get('evidences'),
        photos=p.get('photos'),
    )
    return json({"data": response}, status=200)


@operaciones_bp.post("/change_status")
async def post_change_status(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.change_status, id=p.get('id', ''), status=p.get('status', ''))
    return json({"data": response}, status=200)


@operaciones_bp.post("/add_comment")
async def post_add_comment(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.add_comment, id=p.get('id', ''), text=p.get('text', ''),
        photos=p.get('photos'), files=p.get('files'))
    return json({"data": response}, status=200)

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

from loader import CUSTOM_MODULE_PATHS, find_module_file, load_class_from_file
from lkf_addons.operaciones.app import Tareas as TareasBase


def _tareas_class():
    """ La clase de Tareas que atiende a la cuenta: la `Tareas` de su `operaciones_service.py` (una
    subclase de la genérica que declara, por ejemplo, tipos de solicitud con campos propios) y, si la
    cuenta no trae ese archivo, o no trae la clase, la genérica. """
    path, _ = find_module_file(CUSTOM_MODULE_PATHS, 'Operaciones', ['operaciones_service.py'])
    return (load_class_from_file(path, 'Tareas') if path else None) or TareasBase


tareas_service = _tareas_class()(settings)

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
        locations=p.get('locations') or [], requests_only=p.get('requests_only'),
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
        locations=p.get('locations') or [], requests_only=p.get('requests_only'),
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
        photos=p.get('photos'), type_=p.get('type', 'tarea'),
        root_cause=p.get('root_cause', ''), location=p.get('location', ''),
        area=p.get('area', ''), specialty=p.get('specialty', ''), extra=p.get('extra'),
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
        photos=p.get('photos'), type_=p.get('type'), root_cause=p.get('root_cause'),
        location=p.get('location'), area=p.get('area'), specialty=p.get('specialty'),
        extra=p.get('extra'), updated_at=p.get('updated_at'),
    )
    return json({"data": response}, status=200)


# Acciones del ciclo de vida (spec 002). Todas reciben el `updated_at` que leyó quien las pide.

@operaciones_bp.post("/start_tarea")
async def post_start_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.start_tarea, id=p.get('id', ''), comment=p.get('comment', ''),
        updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/pause_tarea")
async def post_pause_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.pause_tarea, id=p.get('id', ''), wait_reason=p.get('wait_reason', ''),
        next_review=p.get('next_review', ''), comment=p.get('comment', ''),
        updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/resume_tarea")
async def post_resume_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.resume_tarea, id=p.get('id', ''), comment=p.get('comment', ''),
        updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/complete_tarea")
async def post_complete_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.complete_tarea, id=p.get('id', ''), comment=p.get('comment', ''),
        closing_photos=p.get('closing_photos'), closing_files=p.get('closing_files'),
        updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/discard_tarea")
async def post_discard_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.discard_tarea, id=p.get('id', ''), discard_reason=p.get('discard_reason', ''),
        justification=p.get('justification', ''), updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/reassign_tarea")
async def post_reassign_tarea(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.reassign_tarea, id=p.get('id', ''), responsible=p.get('responsible'),
        comment=p.get('comment', ''), updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)


@operaciones_bp.post("/add_comment")
async def post_add_comment(request: Request):
    p = _payload(request)
    response = await asyncio.to_thread(
        tareas_service.add_comment, id=p.get('id', ''), text=p.get('text', ''),
        photos=p.get('photos'), files=p.get('files'), updated_at=p.get('updated_at'))
    return json({"data": response}, status=200)

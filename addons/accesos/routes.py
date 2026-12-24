

import os
import sys
import asyncio
import importlib.util
import pytz
from datetime import datetime, timedelta
from pathlib import Path
from sanic import Blueprint
from sanic.request import Request
from sanic.response import json

from loader import get_module_class

########
#### version funcionado
#########


print('>>> Iniciando carga de módulo Accesos')

# ============================================
# CONFIGURACIÓN
# ============================================

# Configuración de settings
print('>>> Cargando configuración')
from config.account_settings import *
print('>>> Configuración cargada')


# ============================================
# CARGAR CLASE ACCESOS
# ============================================

# account_id = os.getenv("ACCOUNT_ID", 1256)

# Cargar la clase (esto se hace UNA VEZ al importar el módulo)
ModuleClass = get_module_class('Accesos')

# Crear instancia global del servicio
print('>>> Creando instancia del servicio Accesos')

service = ModuleClass(settings)
print('>>> Servicio Accesos inicializado correctamente')

# Instancia de Schedule para endpoints de programacion de tareas (cron/airflow),
# usada por ejemplo para programar recorridos de rondines (migrado de config_recorridos.py).
from lkf_addons.base.app import Schedule
from lkf_addons.accesos.candado_procesos import CandadoProcesos
schedule_service = Schedule(settings)

# ============================================
# BLUEPRINT
# ============================================

accesos_bp = Blueprint("accesos", url_prefix="/accesos")


@accesos_bp.get("/acceso")
async def get_acceso(request: Request):
    res = {'demo':'true', 'message':'Acceso registrado'}
    return json(res, status=201)


@accesos_bp.get("/get_config_accesos")
async def get_config_accesos(request: Request):
    res = service.get_config_accesos()
    return json({"data": res}, status=201)

@accesos_bp.post("/incidentes")
async def post_incidente(request: Request):
    payload = request.json or {}
    res = await service.crear_incidente(payload)
    return json(res, status=201)


@accesos_bp.get("/lista_pases")
async def get_lista_pases(request: Request):
    allowed_params = ["location", "status", "inActive"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_lista_pase(**filters)
    return json({"data": records}, status=200)


@accesos_bp.get("/pases")
async def get_pases(request: Request):
    print('request.asrgs:', request.args)
    empresa = request.args.get("empresa")
    # records = service.get_locations_address()
    records = service.get_config_accesos()
    print('records:', records)
    # records = await service.listar_pases_por_empresa(empresa=empresa)
    # records = [{"empresa": empresa, "count": 42}]
    return json({"data": records})

@accesos_bp.get("/load_shift")
async def get_shift_data(request: Request):
    allowed_params = ["booth_location", "booth_area"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    print('filters:', filters)
    records = service.get_shift_data(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/assets_access_pass")
async def assets_access_pass(request: Request):
    allowed_params = ["location"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.assets_access_pass(**filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/assing_gafete")
async def assing_gafete(request: Request):
    # POST porque data_gafete es un dict — no cabe de forma confiable en query string.
    payload = _ocr_payload(request)
    allowed_params = ["data_gafete", "id_bitacora", "tipo_movimiento"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    records = service.assing_gafete(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/list_bitacora")
async def get_list_bitacora(request: Request):
    allowed_params = ["location", "area", "dateFrom", "dateTo", "limit", "offset", "filterDate"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    # prioridades es una lista (usada con $in en el match_query) -- con
    # request.args.get() solo llega el primer valor como string suelto,
    # rompiendo el $in de Mongo ("$in needs an array"). getlist() reconstruye
    # la lista completa de los parametros repetidos que manda requests.get().
    prioridades = request.args.getlist("prioridades")
    if prioridades:
        filters['prioridades'] = prioridades
    if filters.get('limit') is not None:
        filters['limit'] = int(filters['limit'])
    if filters.get('offset') is not None:
        filters['offset'] = int(filters['offset'])
    records = service.get_list_bitacora(**filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/list_bitacora")
async def post_list_bitacora(request: Request):
    # POST porque dynamic_filters es una lista de dicts -- no cabe de forma
    # confiable en query string (a diferencia de prioridades, que sí via getlist).
    payload = _ocr_payload(request)
    allowed_params = ["location", "area", "dateFrom", "dateTo", "limit", "offset", "filterDate", "prioridades", "dynamic_filters"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    if filters.get('limit') is not None:
        filters['limit'] = int(filters['limit'])
    if filters.get('offset') is not None:
        filters['offset'] = int(filters['offset'])
    records = service.get_list_bitacora(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_user_booths")
async def get_user_booths(request: Request):
    allowed_params = ["turn_areas"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_user_booths_availability(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_boot_guards")
async def get_booths_guards(request: Request):
    allowed_params = ["location", "area", "solo_disponibles", "position"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    filters['solo_disponibles'] = True
    filters['position'] = 'guardia_de_apoyo'
    records = service.get_booths_guards(**filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/checkout")
async def post_checkout(request: Request):
    # POST porque fotografia/guards son listas — no caben de forma confiable en query string.
    payload = _ocr_payload(request)
    allowed_params = ["checkin_id", "location", "area", "guards", "forzar", "comments", "fotografia", "guard_id"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    records = service.do_checkout(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_estados")
async def get_catalogo_estados(request: Request):
    records = service.catalogo_estados()
    return json({"data": records}, status=200)

@accesos_bp.post("/checkin")
async def post_checkin(request: Request):
    # POST porque employee_list/fotografia/roles son listas.
    payload = _ocr_payload(request)
    allowed_params = ["location", "area", "employee_list", "fotografia", "check_in_manual", "nombre_suplente", "checkin_id", "roles"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    records = service.do_checkin(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/search_access_pass")
async def get_search_access_pass(request: Request):
    allowed_params = ["qr_code", "location"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.search_access_pass(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/do_out")
async def get_do_out(request: Request):
    allowed_params = ["location", "area", "gafete_id", "record_id"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    qr = request.args.get("qr_code")
    records = service.do_out(qr=qr, **filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/do_access")
async def post_do_access(request: Request):
    # POST porque "data" es el payload completo con el que do_access arma el registro de bitacora.
    payload = _ocr_payload(request)
    allowed_params = ["qr_code", "location", "area"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    records = service.do_access(data=payload, **filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_bitacora_entrada")
async def post_update_bitacora_entrada(request: Request):
    payload = _ocr_payload(request)
    record_id = payload.get("record_id")
    folio = payload.get("folio")
    records = service.update_bitacora_entrada(payload, record_id=record_id, folio=folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/vehiculo_tipo")
async def get_vehiculo_tipo(request: Request):
    tipo = request.args.get("tipo")
    marca = request.args.get("marca")
    if tipo and marca:
        records = service.vehiculo_modelo(tipo, marca)
    elif tipo:
        records = service.vehiculo_marca(tipo)
    else:
        records = service.vehiculo_tipo()
    return json({"data": records}, status=200)

@accesos_bp.post("/update_guards")
async def post_update_guards(request: Request):
    # POST porque support_guards es una lista de dicts.
    payload = _ocr_payload(request)
    allowed_params = ["location", "area", "checkin_id"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    support_guards = payload.get("support_guards", [])
    records = service.update_guards_checkin(support_guards, filters.pop("checkin_id", None), filters.get("location"), filters.get("area"))
    return json({"data": records}, status=200)

@accesos_bp.get("/visita_a")
async def get_visita_a(request: Request):
    location = request.args.get("location")
    records = service.visita_a(location)
    return json({"data": records}, status=200)

@accesos_bp.get("/visita_a_detail")
async def get_visita_a_detail(request: Request):
    location = request.args.get("location")
    visita_a = request.args.get("visita_a")
    records = service.visita_a_detail(location, visita_a)
    return json({"data": records}, status=200)

@accesos_bp.post("/enviar_msj")
async def post_enviar_msj(request: Request):
    payload = _ocr_payload(request)
    data_msj = payload.get("data_msj", {})
    data_cel_msj = payload.get("data_cel_msj", {})
    records = service.create_enviar_msj(data_msj=data_msj, data_cel_msj=data_cel_msj)
    return json({"data": records}, status=200)

@accesos_bp.post("/send_msj_by_access")
async def post_send_msj_by_access(request: Request):
    payload = _ocr_payload(request)
    data_msj = payload.get("data_msj", {})
    records = service.send_email_and_sms(data=data_msj)
    return json({"data": records}, status=200)

@accesos_bp.get("/update_delete_suplente")
async def get_update_delete_suplente(request: Request):
    nombre_suplente = request.args.get("nombre_suplente", "")
    records = service.update_delete_suplente(nombre_suplente=nombre_suplente)
    return json({"data": records}, status=200)

@accesos_bp.get("/force_quit_all_persons")
async def get_force_quit_all_persons(request: Request):
    location = request.args.get("location")
    records = service.force_quit_all_persons(location=location)
    return json({"data": records}, status=200)

# ============================================
# Pase de Acceso (migrado de pase_de_acceso.py)
# ============================================

@accesos_bp.post("/crear_pase")
async def post_crear_pase(request: Request):
    # POST porque access_pass es el objeto completo con todos los campos del pase.
    payload = _ocr_payload(request)
    records = service.create_access_pass(access_pass=payload)
    return json({"data": records}, status=201)

@accesos_bp.post("/update_pass")
async def post_update_pass(request: Request):
    payload = _ocr_payload(request)
    folio = payload.get("folio")
    records = service.update_pass(access_pass=payload, folio=folio)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_full_pass")
async def post_update_full_pass(request: Request):
    # Body: {"access_pass": {...}, "folio": "...", "qr_code": "...", "location": "..."}
    payload = _ocr_payload(request)
    access_pass = payload.get("access_pass", {})
    records = service.update_full_pass(
        access_pass=access_pass,
        folio=payload.get("folio"),
        qr_code=payload.get("qr_code"),
        location=payload.get("location"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/update_active_pass")
async def post_update_active_pass(request: Request):
    # Body: {"folio": "...", "qr_code": "...", "update_obj": {...}}
    payload = _ocr_payload(request)
    records = service.update_active_pass(
        folio=payload.get("folio"),
        qr_code=payload.get("qr_code"),
        update_obj=payload.get("update_obj", {}),
    )
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogos_pase_area")
async def get_catalogos_pase_area(request: Request):
    location_name = request.args.get("location_name")
    uso = request.args.get("uso") or None
    records = service.catalogos_pase_area(location_name, uso=uso)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogos_pase_location")
async def get_catalogos_pase_location(request: Request):
    records = service.catalogos_pase_location()
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogos_pase_no_jwt")
async def get_catalogos_pase_no_jwt(request: Request):
    qr_code = request.args.get("qr_code")
    records = service.catalagos_pase_no_jwt(qr_code)
    return json({"data": records}, status=200)

@accesos_bp.post("/pase_enviar_msj")
async def post_pase_enviar_msj(request: Request):
    payload = _ocr_payload(request)
    records = service.create_enviar_msj_pase(folio=payload.get("folio"))
    return json({"data": records}, status=200)

@accesos_bp.post("/pase_enviar_correo")
async def post_pase_enviar_correo(request: Request):
    # POST porque envio es una lista.
    payload = _ocr_payload(request)
    records = service.create_enviar_correo(folio=payload.get("folio"), envio=payload.get("envio", []))
    return json({"data": records}, status=200)

@accesos_bp.post("/send_pase_sms")
async def post_send_pase_sms(request: Request):
    payload = _ocr_payload(request)
    records = service.send_pase_sms(
        qr_code=payload.get("qr_code"),
        pre_sms=payload.get("pre_sms", False),
        account=payload.get("cuenta", ""),
    )
    return json({"data": records}, status=200)

@accesos_bp.get("/get_pass")
async def get_get_pass(request: Request):
    qr_code = request.args.get("qr_code")
    records = service.get_pass_custom(qr_code)
    return json({"data": records}, status=200)

@accesos_bp.post("/get_my_pases")
async def post_get_my_pases(request: Request):
    # POST porque dynamic_filters/locations son listas.
    payload = _ocr_payload(request)
    allowed_params = ["tab_status", "limit", "skip", "search_name", "location", "dynamic_filters", "dateFrom", "dateTo", "filterDate", "locations"]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    if filters.get('limit') is not None:
        filters['limit'] = int(filters['limit'])
    if filters.get('skip') is not None:
        filters['skip'] = int(filters['skip'])
    records = service.get_my_pases(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_pdf")
async def get_get_pdf(request: Request):
    qr_code = request.args.get("qr_code")
    template_id = request.args.get("template_id")
    name_pdf = request.args.get("name_pdf")
    records = service.get_pdf(qr_code, template_id=template_id, name_pdf=name_pdf)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_pdf_seg")
async def get_get_pdf_seg(request: Request):
    qr_code = request.args.get("qr_code")
    template_id = request.args.get("template_id")
    name_pdf = request.args.get("name_pdf")
    records = service.get_pdf_seg(qr_code, template_id=template_id, name_pdf=name_pdf)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_user_contacts")
async def get_get_user_contacts(request: Request):
    records = service.get_user_contacts()
    return json({"data": records}, status=200)

@accesos_bp.get("/get_config_modulo_seguridad")
async def get_get_config_modulo_seguridad(request: Request):
    # acepta ?locations=a&locations=b (lista) o ?location=a (una sola).
    # legacy pasa 'location' tal cual (string, sin envolver en lista) cuando
    # solo se manda una ubicacion, asi que replicamos ese shape exacto.
    ubicaciones = request.args.getlist("locations")
    if not ubicaciones:
        ubicaciones = request.args.get("location", "")
    records = service.get_config_modulo_seguridad(ubicaciones=ubicaciones)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_areas_by_locations")
async def get_get_areas_by_locations(request: Request):
    locations = request.args.getlist("locations")
    if not locations:
        location = request.args.get("location")
        locations = [location] if location else []
    records = service.get_areas_by_locations(locations)
    return json({"data": records}, status=200)

@accesos_bp.post("/extends_date_of_pass")
async def post_extends_date_of_pass(request: Request):
    # POST porque update_obj es un dict.
    payload = _ocr_payload(request)
    qr_code = payload.get("qr_code")
    update_obj = payload.get("update_obj", {})
    records = service.extends_date_of_pass(qr_code, update_obj)
    return json({"data": records}, status=200)

# ============================================
# Menus (migrado de menus.py)
# ============================================

@accesos_bp.get("/get_menus")
async def get_get_menus(request: Request):
    print('--- rute get_menus---')
    platform = request.args.get("platform", "")
    records = service.get_user_menus(platform=platform)
    return json({"data": records}, status=200)

@accesos_bp.post("/set_permissions")
async def post_set_permissions(request: Request):
    # Deshabilitado (1509): set_item_permits descomparte sin guardas.
    return json({"error": "set_permissions deshabilitado (1509)"}, status=503)

# ============================================
# OCR (self.ai / OpenRouter)
# Todos reciben la imagen como file_url (image_source), no como archivo subido.
# La opción de subida directa de archivo se agrega en una fase posterior.
# ============================================

def _ocr_payload(request: Request) -> dict:
    """
    Acepta el payload venga como JSON (pruebas directas con curl/Postman) o
    como form-data (así lo manda middleware.auth.dispatch cuando los scripts
    CLI de app/modules invocan estas rutas con method='post').
    """
    try:
        if request.json:
            return request.json
    except Exception:
        pass
    if request.form:
        return {
            k: (v[0] if isinstance(v, list) and len(v) == 1 else v)
            for k, v in request.form.items()
        }
    return dict(request.args)


@accesos_bp.post("/ocr_identificacion")
async def post_ocr_identificacion(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_identificacion(
        image_source=payload.get('image_source'),
        form_id=payload.get('form_id'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
        name=payload.get('name'),
        is_employee=payload.get('is_employee', False),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_documento")
async def post_ocr_documento(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_documento(
        image_source=payload.get('image_source'),
        fields=payload.get('fields'),
        extra_instructions=payload.get('extra_instructions'),
        form_id=payload.get('form_id'),
        model=payload.get('model'),
        is_employee=payload.get('is_employee', False),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_batch")
async def post_ocr_batch(request: Request):
    payload = _ocr_payload(request)
    images = payload.get('images') or ([payload['image_source']] if payload.get('image_source') else [])
    res = service.ocr_batch(
        images=images,
        option_type=payload.get('option_type', 'ocr_id'),
        form_id=payload.get('form_id'),
        model=payload.get('model'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_articulo_perdido")
async def post_ocr_articulo_perdido(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_articulo_perdido(
        image_source=payload.get('image_source'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/transcribir_audio")
async def post_transcribir_audio(request: Request):
    payload = _ocr_payload(request)
    res = service.transcribir_audio(
        audio_source=payload.get('audio_source'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_paquete")
async def post_ocr_paquete(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_paquete(
        image_source=payload.get('image_source'),
        fields=payload.get('fields', {}),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_equipo")
async def post_ocr_equipo(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_equipo(
        image_source=payload.get('image_source'),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_persona")
async def post_ocr_persona(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_persona(
        image_source=payload.get('image_source'),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_vehiculo")
async def post_ocr_vehiculo(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_vehiculo(
        image_source=payload.get('image_source'),
        fields=payload.get('fields', {}),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_truck")
async def post_ocr_truck(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_truck(
        image_source=payload.get('image_source'),
        fields=payload.get('fields', {}),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_acceso_transportista")
async def post_ocr_acceso_transportista(request: Request):
    # IA de Nuevo acceso / Registrar llegada de transportistas (2610-1382).
    # image_source: lista de {'file_url', 'file_name', 'tipo_hint'}.
    payload = _ocr_payload(request)
    if not payload.get('image_source'):
        return json({'status_code': 400, 'msg': 'image_source es requerido'}, status=400)
    res = service.ocr_acceso_transportista(
        image_source=payload.get('image_source'),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash'),
    )
    return json(res, status=res.get('status_code', 200))

@accesos_bp.post("/ocr_articulo_concesionado")
async def post_ocr_articulo_concesionado(request: Request):
    payload = _ocr_payload(request)
    res = service.ocr_articulo_concesionado(
        image_source=payload.get('image_source'),
        extra_instructions=payload.get('extra_instructions'),
        model=payload.get('model', 'google/gemini-3.5-flash-lite'),
    )
    return json(res, status=res.get('status_code', 200))

# ============================================
# Hooks de formulario (migrados de scripts que corrian on-save)
# Reciben las respuestas ACTUALES del formulario y regresan
# {"status": 101, "replace_ans": {...}} para que la plataforma
# reemplace las respuestas antes de finalizar el guardado.
# ============================================

@accesos_bp.post("/bitacora_incidencias")
async def post_bitacora_incidencias_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    answers[service.incidence_fields['total_deposito_incidencia']] = service.calcula_total_depositos(answers=answers)
    return json({"status": 101, "replace_ans": answers}, status=200)

# ============================================
# Stats (migrado de get_stats.py)
# ============================================

@accesos_bp.get("/get_stats")
async def get_get_stats(request: Request):
    area = request.args.get("area", "")
    # Con varias ubicaciones elegidas llega repetido: hay que contar todas.
    location = request.args.getlist("location") or [""]
    location = location[0] if len(location) == 1 else location
    page = request.args.get("page", "")
    records = service.get_page_stats(booth_area=area, location=location, page=page)
    return json({"data": records}, status=200)

# ============================================
# SMS (migrado de sms_status.py)
# ============================================

@accesos_bp.post("/send_cel_msj")
async def post_send_cel_msj(request: Request):
    # POST porque data_cel_msj es un dict.
    payload = _ocr_payload(request)
    data_cel_msj = payload.get("data_cel_msj", {})
    records = service.send_cel_msj(data_cel_msj)
    return json({"data": records}, status=200)

# ============================================
# Notas (migrado de notes.py)
# ============================================

@accesos_bp.post("/new_notes")
async def post_new_notes(request: Request):
    # POST porque data_notes es un dict.
    payload = _ocr_payload(request)
    records = service.create_note(payload.get("location", ""), payload.get("area", ""), payload.get("data_notes", {}))
    return json({"data": records}, status=200)

@accesos_bp.get("/get_notes")
async def get_get_notes(request: Request):
    location = request.args.get("location", "")
    area = request.args.get("area", "")
    allowed_params = ["status", "dateFrom", "dateTo"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    limit = request.args.get("limit")
    offset = request.args.get("offset")
    if limit is not None:
        filters['limit'] = int(limit)
    if offset is not None:
        filters['offset'] = int(offset)
    records = service.get_list_notes(location, area, **filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_note")
async def post_update_note(request: Request):
    # POST porque data_update es un dict.
    payload = _ocr_payload(request)
    records = service.update_notes(payload.get("data_update", {}), payload.get("folio", ""))
    return json({"data": records}, status=200)

# ============================================
# Checkin/Checkout de caseta (migrado de boot_checkin.py)
# ============================================

def _get_from_answers(answers, key):
    """Busca un valor dentro de `answers` por una key con notacion de puntos
    (equivalente a self.get_answer(key) de linkaform_api, sin depender del
    estado compartido de `service.answers`)."""
    d = answers
    for k in (key or '').split('.'):
        if not isinstance(d, dict):
            return None
        d = d.get(k)
        if d is None:
            return None
    return d

@accesos_bp.post("/boot_checkin")
async def post_boot_checkin(request: Request):
    payload = _ocr_payload(request)
    location = payload.get('location')
    area = payload.get('area')
    employee_list = payload.get('support_guards', [])
    checkin_id = payload.get('checkin_id')
    checkin_type = payload.get('checkin_type')
    answers = payload.get('answers', {})

    if checkin_type and checkin_type not in ('in', 'out'):
        return json({"error": "Checking type can ONLY be 'in' or 'out'"}, status=400)
    if not location:
        location = _get_from_answers(answers, service.checkin_fields['cat_location'])
    if not area:
        area = _get_from_answers(answers, service.checkin_fields['cat_area'])
    if not checkin_type:
        checkin_type = _get_from_answers(answers, service.checkin_fields['checkin_type'])
    if not checkin_type:
        return json({
            "exception": {
                service.checkin_fields['checkin_type']: {"msg": ["Es requerido indicar el tipo de checking"], "label": "Estatus", "error": []}
            }
        }, status=400)

    if checkin_type == "in":
        records = service.do_checkin(location, area, employee_list)
    else:
        records = service.do_checkout(checkin_id, location, area, employee_list)
    return json({"data": records}, status=200)

# ============================================
# Articulos concesionados (migrado de articulos_consecionados.py)
# ============================================

@accesos_bp.post("/new_article")
async def post_new_article(request: Request):
    payload = _ocr_payload(request)
    records = service.create_article_concessioned(payload.get("data_article", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_articles")
async def get_get_articles(request: Request):
    allowed_params = ["location", "area", "status", "dateFrom", "dateTo", "filterDate"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_list_articulos_concesionados(**filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/get_reporte_concesionados")
async def post_get_reporte_concesionados(request: Request):
    # Reporte de artículos concesionados de clave10: una fila por unidad prestada
    payload = _ocr_payload(request)
    records = service.get_reporte_concesionados(
        locations=payload.get("locations") or [],
        date_from=payload.get("date_from"),
        date_to=payload.get("date_to"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/get_reporte_fallas")
async def post_get_reporte_fallas(request: Request):
    # Reporte de fallas de clave10: una fila por falla
    payload = _ocr_payload(request)
    records = service.get_reporte_fallas(
        locations=payload.get("locations") or [],
        date_from=payload.get("date_from"),
        date_to=payload.get("date_to"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/get_reporte_incidencias")
async def post_get_reporte_incidencias(request: Request):
    # Reporte de incidencias de clave10: una fila por incidencia
    payload = _ocr_payload(request)
    records = service.get_reporte_incidencias(
        locations=payload.get("locations") or [],
        date_from=payload.get("date_from"),
        date_to=payload.get("date_to"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/get_reporte_accesos")
async def post_get_reporte_accesos(request: Request):
    # Reporte de accesos de clave10: una fila por entrada
    payload = _ocr_payload(request)
    records = service.get_reporte_accesos(
        locations=payload.get("locations") or [],
        date_from=payload.get("date_from"),
        date_to=payload.get("date_to"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/get_reporte_acceso_detalle")
async def post_get_reporte_acceso_detalle(request: Request):
    payload = _ocr_payload(request)
    return json({"data": service.get_reporte_acceso_detalle(payload.get("record_id"))}, status=200)

@accesos_bp.post("/corregir_acceso")
async def post_corregir_acceso(request: Request):
    # Solo administradores; el servicio valida el rol
    payload = _ocr_payload(request)
    res = service.corregir_acceso(
        record_id=payload.get("record_id"),
        accion=payload.get("accion"),
        motivo=payload.get("motivo"),
        entrada=payload.get("entrada"),
        salida=payload.get("salida"),
    )
    return json({"data": res}, status=200)

@accesos_bp.post("/update_article")
async def post_update_article(request: Request):
    payload = _ocr_payload(request)
    # update_article_concessioned trabaja con el _id de un solo registro; el
    # front lo manda como record_id y el script viejo lo leia igual.
    record_id = payload.get("record_id") or payload.get("folio")
    if isinstance(record_id, list):
        record_id = record_id[0] if record_id else None
    data = payload.get("data_article_update") or payload
    records = service.update_article_concessioned(data, record_id)
    return json({"data": records}, status=200)

@accesos_bp.get("/delete_article")
async def get_delete_article(request: Request):
    folio = request.args.getlist("folio")
    records = service.delete_article_concessioned(folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_tipo_concesion")
async def get_catalogo_tipo_concesion(request: Request):
    location = request.args.get("location", "")
    tipo = request.args.get("tipo", "")
    records = service.catalogo_tipo_concesion(location, tipo=tipo)
    return json({"data": records}, status=200)

@accesos_bp.post("/assigne_bitacora")
async def post_assigne_bitacora_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    record_id = payload.get("record_id")
    records = service.assigne_bitacora(answers, record_id)
    return json({"data": records}, status=200)

# ============================================
# Paqueteria (migrado de paqueteria.py)
# ============================================

@accesos_bp.post("/nuevo_paquete")
async def post_nuevo_paquete(request: Request):
    payload = _ocr_payload(request)
    records = service.create_paquete(payload.get("data_paquete", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_paquetes")
async def get_get_paquetes(request: Request):
    allowed_params = ["location", "area", "status", "dateFrom", "dateTo", "filterDate"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_paquetes(**filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/actualizar_paquete")
async def post_actualizar_paquete(request: Request):
    payload = _ocr_payload(request)
    records = service.update_paquete(payload.get("data_paquete_actualizar", {}), payload.get("folio"))
    return json({"data": records}, status=200)

@accesos_bp.get("/eliminar_paquete")
async def get_eliminar_paquete(request: Request):
    folio = request.args.get("folio")
    records = service.delete_paquete(folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_catalogo_paquetes")
async def get_get_catalogo_paquetes(request: Request):
    records = service.get_catalogo_paquetes()
    return json({"data": records}, status=200)

# ============================================
# Gafetes/Lockers (migrado de gafetes_lockers.py)
# ============================================

@accesos_bp.post("/update_gafet_status")
async def post_update_gafet_status_hook(request: Request):
    payload = _ocr_payload(request)
    records = service.update_gafet_status(answers=payload.get("answers", {}))
    return json({"data": records}, status=200)

@accesos_bp.post("/new_badge")
async def post_new_badge(request: Request):
    payload = _ocr_payload(request)
    records = service.create_badge(payload.get("data_gafete", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_gafetes")
async def get_get_gafetes(request: Request):
    allowed_params = ["status", "location", "area", "gafete_id"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    # legacy siempre pasa 'status' explicitamente (aunque sea None), por lo que
    # el default 'Disponible' de get_gafetes nunca se aplica; si el query string
    # no trae 'status' debemos forzar None para igualar ese comportamiento.
    filters.setdefault("status", None)
    limit = request.args.get("limit")
    skip = request.args.get("skip")
    if limit is not None:
        filters['limit'] = int(limit)
    if skip is not None:
        filters['skip'] = int(skip)
    records = service.get_gafetes(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_lockers")
async def get_get_lockers(request: Request):
    allowed_params = ["status", "location", "area", "tipo_locker", "locker_id"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    # igual que en get_gafetes: legacy siempre pasa 'status' y 'tipo_locker'
    # explicitamente (aunque sean None), por lo que sus defaults ('Disponible'
    # y 'Locker') nunca se aplican en legacy; forzamos None si faltan en el query.
    filters.setdefault("status", None)
    filters.setdefault("tipo_locker", None)
    limit = request.args.get("limit")
    skip = request.args.get("skip")
    if limit is not None:
        filters['limit'] = int(limit)
    if skip is not None:
        filters['skip'] = int(skip)
    records = service.get_lockers(**filters)
    return json({"data": records}, status=200)

@accesos_bp.get("/deliver_badge")
async def get_deliver_badge(request: Request):
    folio = request.args.get("folio")
    records = service.deliver_badge(folio)
    return json({"data": records}, status=200)

# ============================================
# Articulos perdidos (migrado de articulos_perdidos.py)
# ============================================

@accesos_bp.post("/nuevo_articulo")
async def post_nuevo_articulo(request: Request):
    payload = _ocr_payload(request)
    records = service.create_article_lost(payload.get("data_article", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_articles_perdidos")
async def get_get_articles_perdidos(request: Request):
    location = request.args.get("location", "")
    area = request.args.get("area", "")
    status = request.args.get("status", "")
    allowed_params = ["dateFrom", "dateTo", "filterDate"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_list_article_lost(location, area, status, **filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_article_perdido")
async def post_update_article_perdido(request: Request):
    payload = _ocr_payload(request)
    records = service.update_article_lost(payload.get("data_article_update", {}), payload.get("folio"))
    return json({"data": records}, status=200)

@accesos_bp.get("/delete_article_perdido")
async def get_delete_article_perdido(request: Request):
    folio = request.args.getlist("folio")
    records = service.delete_article_lost(folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_tipo_articulo")
async def get_catalogo_tipo_articulo(request: Request):
    tipo = request.args.get("tipo", "")
    records = service.catalogo_tipo_articulo(tipo)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_area_empleado")
async def get_catalogo_area_empleado(request: Request):
    location = request.args.get("location", "")
    records = service.catalogo_config_area_empleado(bitacora='Objetos Perdidos', location=location)
    return json({"data": records}, status=200)

# ============================================
# Fallas (migrado de fallas.py)
# ============================================

@accesos_bp.post("/new_failure")
async def post_new_failure(request: Request):
    payload = _ocr_payload(request)
    records = service.create_failure(payload.get("data_failure", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_fallas")
async def get_get_fallas(request: Request):
    location = request.args.get("location", "")
    area = request.args.get("area", "")
    allowed_params = ["status", "folio", "dateFrom", "dateTo", "filterDate"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_list_fallas(location, area, **filters)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_failure_seguimiento")
async def post_update_failure_seguimiento(request: Request):
    payload = _ocr_payload(request)
    records = service.update_failure_seguimiento(
        location=payload.get("location"),
        area=payload.get("area"),
        status=payload.get("status"),
        folio=payload.get("folio"),
        falla_grupo_seguimiento=payload.get("falla_grupo_seguimiento"),
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/update_failure")
async def post_update_failure(request: Request):
    payload = _ocr_payload(request)
    records = service.update_failure(payload.get("data_failure_update", {}), payload.get("folio"))
    return json({"data": records}, status=200)

@accesos_bp.get("/delete_failure")
async def get_delete_failure(request: Request):
    folio = request.args.getlist("folio")
    records = service.delete_failure(folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_area_empleado_apoyo")
async def get_catalogo_area_empleado_apoyo(request: Request):
    employees = service.Employee.get_employee_data()
    records = [employee.get('worker_name') for employee in employees]
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_fallas")
async def get_catalogo_fallas(request: Request):
    tipo = request.args.get("tipo", "")
    records = service.catalogo_falla(tipo)
    return json({"data": records}, status=200)

# ============================================
# Pase de acceso (variantes de pase_de_acceso_use_api.py)
# ============================================

@accesos_bp.get("/catalogo_vehiculos_pase")
async def get_catalogo_vehiculos_pase(request: Request):
    records = service.catalogo_vehiculos()
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_tipo_equipo")
async def get_catalogo_tipo_equipo(request: Request):
    records = service.catalogo_tipo_equipo()
    return json({"data": records}, status=200)

@accesos_bp.get("/get_pass_img")
async def get_get_pass_img(request: Request):
    qr_code = request.args.get("qr_code")
    records = service.get_pass_img(qr_code)
    return json({"data": records}, status=200)

# ============================================
# Incidencias (migrado de incidencias.py)
# ============================================

@accesos_bp.post("/nueva_incidencia")
async def post_nueva_incidencia(request: Request):
    payload = _ocr_payload(request)
    records = service.create_incidence(payload.get("data_incidence", {}))
    return json({"data": records}, status=201)

@accesos_bp.get("/get_incidences")
async def get_get_incidences(request: Request):
    area = request.args.get("area", "")
    prioridades = request.args.getlist("prioridades")
    locations = request.args.getlist("locations")
    allowed_params = ["dateFrom", "dateTo", "filterDate", "folio"]
    filters = {k: request.args.get(k) for k in allowed_params if request.args.get(k) is not None}
    records = service.get_list_incidences(locations, area, prioridades=prioridades, **filters)
    return json({"data": records}, status=200)

def _lista(valor):
    """ locations/prioridades pueden llegar como lista o como texto suelto. """
    if not valor:
        return []
    return valor if isinstance(valor, list) else [valor]

# Listado con estatus, paginación (limit/skip) y buscador (facets). POST porque
# facets es una lista de objetos; el GET de arriba se queda para compatibilidad.
@accesos_bp.post("/get_incidences")
async def post_get_incidences(request: Request):
    payload = _ocr_payload(request)
    records = service.get_list_incidences(
        _lista(payload.get("locations") or payload.get("location")),
        payload.get("area", ""),
        prioridades=_lista(payload.get("prioridades")),
        dateFrom=payload.get("dateFrom", ""),
        dateTo=payload.get("dateTo", ""),
        filterDate=payload.get("filterDate", ""),
        status=payload.get("estatus") or payload.get("status") or None,
        limit=payload.get("limit"),
        skip=payload.get("skip", 0) or 0,
        facets=payload.get("facets", []) or [],
    )
    return json({"data": records}, status=200)

@accesos_bp.get("/get_search_fields_incidencias")
async def get_search_fields_incidencias(request: Request):
    return json({"data": service.get_search_fields_incidencias()}, status=200)

@accesos_bp.post("/get_search_counts_incidencias")
async def post_get_search_counts_incidencias(request: Request):
    payload = _ocr_payload(request)
    records = service.get_search_counts_incidencias(
        _lista(payload.get("locations") or payload.get("location")),
        payload.get("area", ""),
        dateFrom=payload.get("dateFrom", ""),
        dateTo=payload.get("dateTo", ""),
        filterDate=payload.get("filterDate", ""),
        status=payload.get("estatus") or payload.get("status") or None,
        facets=payload.get("facets", []) or [],
        candidates=payload.get("candidates", []) or [],
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/update_incidence")
async def post_update_incidence(request: Request):
    payload = _ocr_payload(request)
    records = service.update_incidence(payload.get("data_incidence_update", {}), payload.get("folio"))
    return json({"data": records}, status=200)

@accesos_bp.post("/update_incidence_seguimiento")
async def post_update_incidence_seguimiento(request: Request):
    payload = _ocr_payload(request)
    records = service.update_incidence_seguimiento(
        folio=payload.get("folio"),
        incidencia_grupo_seguimiento=payload.get("seguimientos_incidencia", []),
        estatus=payload.get("estatus"),
        location=payload.get("location"),
        area=payload.get("area"),
    )
    return json({"data": records}, status=200)

@accesos_bp.get("/get_incidence_permissions")
async def get_incidence_permissions(request: Request):
    records = service.get_incidence_permissions()
    return json({"data": records}, status=200)

@accesos_bp.get("/get_historial_incidencia")
async def get_get_historial_incidencia(request: Request):
    records = service.get_historial_incidencia(request.args.get("record_id", ""))
    return json({"data": records}, status=200)

@accesos_bp.get("/delete_incidence")
async def get_delete_incidence(request: Request):
    folio = request.args.getlist("folio")
    records = service.delete_incidence(folio)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_area_empleado_incidencias")
async def get_catalogo_area_empleado_incidencias(request: Request):
    location = request.args.get("location", "")
    records = service.catalogo_config_area_empleado(bitacora='Incidencias', location=location)
    return json({"data": records}, status=200)

@accesos_bp.get("/catalogo_usuarios_incidencias")
async def get_catalogo_usuarios_incidencias(request: Request):
    return json({"data": service.catalogo_usuarios_incidencias()}, status=200)

@accesos_bp.get("/get_tags_incidencias")
async def get_get_tags_incidencias(request: Request):
    return json({"data": service.get_tags_incidencias()}, status=200)

@accesos_bp.get("/catalogo_incidencias_plano")
async def get_catalogo_incidencias_plano(request: Request):
    return json({"data": service.catalogo_incidencias_plano()}, status=200)

@accesos_bp.post("/update_qr")
async def post_update_qr_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    data = service.format_data_area(answers)
    response = service.update_area_tag_id(data)
    answers[service.f['status_new_qr']] = response.get('status', 'error')
    answers[service.f['details_new_qr']] = response.get('details', 'No details provided')
    return json({"status": 101, "replace_ans": answers}, status=200)

# ============================================
# Checkout masivo automatico (migrado de check_out_all.py)
# ============================================

@accesos_bp.post("/check_out_all")
async def post_check_out_all(request: Request):
    records = service.do_checkout_all()
    return json({"response": records}, status=200)

@accesos_bp.post("/check_out_all_users")
async def post_check_out_all_users(request: Request):
    # Ya existia en service.py (check_out_all_users/set_checkout_all_users, cierre
    # automatico de VISITANTES tras 2hrs), pero nunca quedo conectado a ninguna ruta.
    records = service.check_out_all_users()
    return json({"response": records}, status=200)

# ============================================
# Cierre automatico de rondines (migrado de close_rondines.py)
# ============================================

@accesos_bp.post("/close_rondines")
async def post_close_rondines(request: Request):
    rondines = service.get_rondines_by_status()
    if rondines:
        records = service.close_rondines(rondines)
    else:
        records = "No hay rondines para evaluar"
    return json({"response": records}, status=200)

# ============================================
# Google Wallet (migrado de create_pass_google_wallet.py)
# ============================================

@accesos_bp.post("/create_pass_google_wallet")
async def post_create_pass_google_wallet(request: Request):
    payload = _ocr_payload(request)
    qr_code = payload.get('qr_code', '')
    if not qr_code:
        return json({"exception": {"title": "Error", "msg": "No se proporciono el codigo QR"}}, status=400)

    data = service.get_pass_custom(qr_code=qr_code)
    visita_a = [i.get('nombre') for i in data.get('visita_a', [])]
    data_to_google_pass = {
        "nombre": data.get("nombre"),
        "visita_a": visita_a,
        "empresa": data.get("empresa"),
        "ubicaciones": data.get("ubicacion"),
        "num_accesos": data.get("limite_de_acceso"),
        "fecha_desde": data.get("fecha_de_expedicion"),
        "fecha_hasta": data.get("fecha_de_caducidad"),
        "geolocations": data.get("ubicaciones_geolocation"),
    }
    google_wallet_pass_url = service.create_class_google_wallet(data=data_to_google_pass, qr_code=qr_code)

    if not google_wallet_pass_url:
        return json({"exception": {"title": "Error al crear el pase de Google Wallet", "msg": "No se pudo crear el pase de Google Wallet"}}, status=400)

    service.assign_google_pass_url(qr_code, google_wallet_pass_url)

    return json({
        "data": {"google_wallet_url": google_wallet_pass_url},
        "json": {"msg": "Pase de Google Wallet creado exitosamente."}
    }, status=200)

# ============================================
# Apple Wallet (migrado de create_pass_apple_wallet.py)
# ============================================

@accesos_bp.post("/create_pass_apple_wallet")
async def post_create_pass_apple_wallet(request: Request):
    payload = _ocr_payload(request)
    record_id = payload.get('record_id', '')
    file_url = service.create_pass_apple_wallet(record_id)
    return json({"status": 101, "file_url": file_url}, status=200)

# ============================================
# SMS nuevo proveedor (migrado de send_sms_new.py, hook de formulario)
# ============================================

@accesos_bp.post("/send_sms_new")
async def post_send_sms_new_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    qr_code = payload.get("record_id", "")
    pre_sms_value = payload.get('pre_sms', '')
    cuenta_value = payload.get('cuenta', '')
    pre_sms = pre_sms_value if isinstance(pre_sms_value, bool) else str(pre_sms_value).lower() == 'true'

    telefono_invitado = answers.get(service.mf['telefono_pase'], '')
    telefono_formateado = telefono_invitado[1:] if telefono_invitado else ''
    nombre_invitado = answers.get(service.mf['nombre_pase'], '')
    link_completar_pase = answers.get(service.pase_entrada_fields['link'], '')
    grupo_visitados = answers.get(service.mf['grupo_visitados'], [])
    nombre_visita_a = ''
    for visita_a in grupo_visitados:
        vista_catalog = visita_a.get(service.Employee.CONF_AREA_EMPLEADOS_CAT_OBJ_ID, {})
        nombre = vista_catalog.get(service.mf['nombre_empleado'])
        if nombre:
            if len(nombre_visita_a) > 0:
                nombre_visita_a += ', '
            nombre_visita_a += nombre

    ubicacion = answers.get(service.mf['grupo_ubicaciones_pase'], [])
    fecha_desde = answers.get(service.mf['fecha_desde_visita'], '')
    fecha_hasta = answers.get(service.mf['fecha_desde_hasta'], '')

    data_cel_msj = {
        'numero': telefono_formateado,
        'nombre': nombre_invitado,
        'link': link_completar_pase,
        'visita_a': nombre_visita_a,
        'ubicacion': ubicacion,
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'qr_code': qr_code,
        'pre_sms': pre_sms
    }

    seleccion_de_visitante = answers.get(service.pase_entrada_fields['tipo_visita'])
    if seleccion_de_visitante == 'Buscar visitantes registrados':
        visitante_registrado = answers.get(service.pase_entrada_fields['catalogo_visitante_registrado'], {})
        nombre_visitante_registrado = visitante_registrado.get(service.pase_entrada_fields['nombre_visitante_registrado'], '')
        telefono_vistante_registrado = visitante_registrado.get(service.mf['telefono_visita'], [])[0][0]
        data_cel_msj['nombre'] = nombre_visitante_registrado
        data_cel_msj['numero'] = telefono_vistante_registrado

    mensaje, phone_to = service.format_pass_sms(data_cel_msj=data_cel_msj, pre_sms=pre_sms, account=cuenta_value)

    data_cel_msj['numero'] = telefono_invitado
    response = service.send_sms_alprotel(phone_number=phone_to, message=mensaje, data_cel_msj=data_cel_msj, pre_sms=pre_sms, account=cuenta_value)

    return json({"status": 101, "response_sms": response}, status=200)

# ============================================
# SMS masivo/MasivApp (migrado de send_sms_masiv.py, hook de formulario)
# ============================================

@accesos_bp.post("/send_sms_masiv")
async def post_send_sms_masiv_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    qr_code = payload.get("record_id", "")
    pre_sms_value = payload.get('pre_sms', '')
    cuenta_value = payload.get('cuenta', '')
    pre_sms = pre_sms_value if isinstance(pre_sms_value, bool) else str(pre_sms_value).lower() == 'true'

    sms_creds = service.lkf_api.get_sms_creds(use_api_key=True, jwt_settings_key=False)
    masiv_user = sms_creds.get('json', {}).get('masiv_user', '')
    masiv_token = sms_creds.get('json', {}).get('masiv_token', '')

    telefono_invitado = answers.get(service.mf['telefono_pase'], '').replace("+", "")
    nombre_invitado = answers.get(service.mf['nombre_pase'], '')
    link_completar_pase = answers.get(service.pase_entrada_fields['link'], '')
    grupo_visitados = answers.get(service.mf['grupo_visitados'], [])
    nombre_visita_a = ''
    for visita_a in grupo_visitados:
        vista_catalog = visita_a.get(service.Employee.CONF_AREA_EMPLEADOS_CAT_OBJ_ID, {})
        nombre = vista_catalog.get(service.mf['nombre_empleado'])
        if nombre:
            if len(nombre_visita_a) > 0:
                nombre_visita_a += ', '
            nombre_visita_a += nombre

    ubicaciones_list = []
    ubicaciones_group = answers.get(service.mf['grupo_ubicaciones_pase'], '')
    for item in ubicaciones_group:
        ubicacion = item.get(service.Location.UBICACIONES_CAT_OBJ_ID, {}).get(service.Location.f['location'], '')
        ubicaciones_list.append(ubicacion)

    if len(ubicaciones_list) == 1:
        ubicaciones_str = ubicaciones_list[0]
    elif len(ubicaciones_list) == 2:
        ubicaciones_str = f"{ubicaciones_list[0]} y {ubicaciones_list[1]}"
    elif len(ubicaciones_list) > 2:
        ubicaciones_str = f"{ubicaciones_list[0]}, {ubicaciones_list[1]} y {len(ubicaciones_list) - 2} más"
    else:
        ubicaciones_str = ''

    fecha_desde = answers.get(service.mf['fecha_desde_visita'], '')
    fecha_hasta = answers.get(service.mf['fecha_desde_hasta'], '')

    data_cel_msj = {
        'numero': telefono_invitado,
        'nombre': nombre_invitado,
        'link': link_completar_pase,
        'visita_a': nombre_visita_a,
        'ubicacion': ubicaciones_str,
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'qr_code': qr_code,
        'pre_sms': pre_sms
    }

    seleccion_de_visitante = answers.get(service.pase_entrada_fields['tipo_visita'])
    if seleccion_de_visitante == 'Buscar visitantes registrados':
        visitante_registrado = answers.get(service.pase_entrada_fields['catalogo_visitante_registrado'], {})
        nombre_visitante_registrado = visitante_registrado.get(service.pase_entrada_fields['nombre_visitante_registrado'], '')
        telefono_vistante_registrado = visitante_registrado.get(service.mf['telefono_visita'], [])[0][0]
        data_cel_msj['nombre'] = nombre_visitante_registrado
        data_cel_msj['numero'] = telefono_vistante_registrado

    mensaje, phone_to = service.format_message(data_cel_msj=data_cel_msj, pre_sms=pre_sms, account=cuenta_value)
    response = service.send_sms_masiv(para=phone_to, texto=mensaje, masiv_user=masiv_user, masiv_token=masiv_token)

    return json({"status": 101, "response_sms": response}, status=200)

# ============================================
# Bitacora de rondines (migrado de bitacora_rondines.py, hook de formulario)
# ============================================

@accesos_bp.post("/bitacora_rondines")
async def post_bitacora_rondines_hook(request: Request):
    from bson import ObjectId as _ObjectId
    payload = _ocr_payload(request)
    current_record = payload.get("current_record", {})
    answers = current_record.get('answers', {})
    if not answers:
        answers = payload.get('answers', {})

    record_id = current_record.get('_id')
    if isinstance(record_id, dict):
        record_id = record_id.get('$oid')
    if not record_id:
        record_id = str(_ObjectId())

    answers = service.calcluta_tiempo_traslados(answers)

    is_child_record = answers.get(service.rondin_keys['registro_padre'])
    if not is_child_record:
        if answers.get(service.f['estatus_del_recorrido']) == 'programado':
            if not answers.get(service.f['areas_del_rondin']):
                service.get_and_set_areas_recorrido(answers)
            if not answers.get(service.USUARIOS_OBJ_ID):
                service.get_and_set_user(answers, record_id, current_record)

    return json({
        "status": 101,
        "replace_ans": answers,
        "metadata": {"id": record_id}
    }, status=200)

# ============================================
# Programacion de recorridos/rondines (migrado de config_recorridos.py, hook)
# Usa la clase Schedule (base/app.py), no Accesos.
# ============================================

@accesos_bp.post("/config_recorridos")
async def post_config_recorridos_hook(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    current_record = payload.get("current_record", {})

    res = schedule_service.schedule_task_recorrido(answers=answers, current_record=current_record)
    data = res.get('data') if res else None

    if not res or res.get('status_code') == 0:
        return json({"msg": "Ningun cambio"}, status=200)
    elif res.get('status_code') == 200:
        if res.get('deleted'):
            answers[schedule_service.f['status_cron']] = 'eliminado'
        else:
            answers[schedule_service.f['cron_id']] = data.get('dag_id')
            answers.update(schedule_service.get_dag_dates(data))
            if res.get('is_paused') == True:
                answers[schedule_service.f['status_cron']] = 'pausado'
            else:
                answers[schedule_service.f['status_cron']] = 'corriendo'
        return json({"status": 101, "replace_ans": answers}, status=200)
    else:
        msg_error_app = "Something went wrong!!!"
        if res.get('json', {}).get('error') or res.get('status_code') == 400:
            if res.get('json', {}).get('error'):
                msg_error_app = res['json']['error']
            else:
                msg_error_app = res['json'].get('message', 'Something went wrong!!!')
        else:
            msg_error_app = {
                "error": {"msg": [msg_error_app], "label": "Cron Id", "error": [msg_error_app]},
            }
        return json({"exception": msg_error_app}, status=400)

# ============================================
# Check de rondines por tag fisico (migrado de create_record_check.py)
# ============================================

@accesos_bp.post("/add_record_check")
async def post_add_record_check(request: Request):
    payload = _ocr_payload(request)
    form_information = payload.get('formInformation', {})
    folio_update = payload.get('folioUpdate', '')
    records = service.set_add_record_check(form_information, folio_update)
    return json({"data": records}, status=200)

@accesos_bp.post("/add_inspection_check")
async def post_add_inspection_check(request: Request):
    payload = _ocr_payload(request)
    form_information = payload.get('formInformation', {})
    records = service.set_add_inspection_record(form_information)
    return json({"data": records}, status=200)

@accesos_bp.post("/add_record_bitacora_tag")
async def post_add_record_bitacora_tag(request: Request):
    payload = _ocr_payload(request)
    records = service.set_add_record_bitacora_tag(payload.get('tagId', ''), payload.get('config', ''))
    return json({"data": records}, status=200)

@accesos_bp.get("/get_catalog_tag")
async def get_get_catalog_tag(request: Request):
    tag_id = request.args.get('tagId', '')
    records = service.get_information_catalog(tag_id)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_config_rondines_tag")
async def get_get_config_rondines_tag(request: Request):
    tag_id = request.args.get('tagId', '')
    records = service.get_config_rondines(tag_id)
    return json({"data": records}, status=200)

@accesos_bp.get("/update_record_bitacora_tag")
async def get_update_record_bitacora_tag(request: Request):
    folio_update = request.args.get('folioUpdate', '')
    records = service.update_record_rondin_tag(folio_update)
    return json({"data": records}, status=200)

@accesos_bp.get("/get_information_tag")
async def get_get_information_tag(request: Request):
    tag_id = request.args.get('tagId', '')
    records = service.get_data_tag(tag_id)
    return json({"data": records}, status=200)

@accesos_bp.post("/update_information_tag")
async def post_update_information_tag(request: Request):
    payload = _ocr_payload(request)
    records = service.set_update_tag(
        payload.get('tagId', ''),
        payload.get('listImagesDic', []),
        payload.get('idCatalog', ''),
    )
    return json({"data": records}, status=200)

# ============================================
# Actualizacion/creacion de areas (migrado de update_area.py, hook)
# ============================================

@accesos_bp.post("/update_area")
async def post_update_area_hook(request: Request):
    payload = _ocr_payload(request)
    current_record = payload.get("current_record", {})
    answers = current_record.get('answers', {}) or payload.get('answers', {})

    data = service.format_data_area_config(answers)

    geolocation_raw = current_record.get('geolocation', [])
    geolocation_area = None
    if geolocation_raw:
        geolocation_area = {"latitude": geolocation_raw[1], "longitude": geolocation_raw[0]}

    statuss = 'ok'
    status_comment = ''

    if data.get('qr_area') and not data.get('ubicacion') and not data.get('area'):
        qr_data = service.get_area_ubicacion_record(tag_id_area=data.get('qr_area'))
        if qr_data:
            data['ubicacion'] = qr_data.get('ubicacion', '')
            data['area'] = qr_data.get('area', '')

    nueva_area = data.get('nombre_nueva_area') or None
    if nueva_area and service.exists_area(data.get('ubicacion', ''), nueva_area):
        # El usuario pudo elegir "area nueva" con un nombre que ya existe: se trata
        # como area seleccionada (se valida y se actualiza) en vez de crearla.
        data['area'] = nueva_area
        nueva_area = None

    if nueva_area:
        res_create = service.create_new_area(data, geolocation_area=geolocation_area)
        if isinstance(res_create, dict) and res_create.get('status_code') == 400:
            return json({"exception": res_create.get('json')}, status=400)
        if isinstance(res_create, dict) and res_create.get('status_code') == 208:
            status_comment = res_create.get('msg', '')
        data['area'] = data.get('nombre_nueva_area')
    else:
        search_area = None
        if data.get('area'):
            search_area = service.get_area_ubicacion_record(ubicacion=data.get('ubicacion'), area=data.get('area'))

        if not search_area:
            msg = 'Revisa el catalogo, no se encontró el área seleccionada en la forma Areas de las Ubicaciones.'
            return json({"exception": {"title": "Área no encontrada", "msg": msg}}, status=400)

        searched_ubicacion = service.unlist(search_area.get('ubicacion', ''))
        searched_area = service.unlist(search_area.get('area', ''))
        if not (search_area and searched_ubicacion == data.get('ubicacion') and searched_area == data.get('area')):
            msg = 'No se encontró el área seleccionada en la forma Areas de las Ubicaciones.'
            msg += 'Intenta creandola primero y solicita a soporte borrar el area creada en catalogo.'
            return json({"exception": {"title": "Área no encontrada", "msg": msg}}, status=400)

    exists_qr = False
    is_a_different_area = True
    if data.get('qr_area'):
        qr_data = service.get_area_ubicacion_record(tag_id_area=data.get('qr_area'))
        if qr_data and qr_data.get('tag_id_area') == data.get('qr_area'):
            if qr_data.get('ubicacion') == data.get('ubicacion') and qr_data.get('area') == data.get('area'):
                is_a_different_area = False
            exists_qr = True

    if exists_qr and is_a_different_area:
        return json({"exception": {"title": "QR ya asignado", "msg": "Ya se ha registrado este QR en otra area."}}, status=400)
    elif data.get('area'):
        result = service.update_area_config(data) or {}
        if result.get('statuss') == 'error':
            statuss = 'error'
            status_comment = result.get('status_comment', status_comment)

    answers[service.f['status_details']] = statuss
    answers[service.f['status_details_message']] = status_comment

    return json({"status": 101, "replace_ans": answers}, status=200)

# ============================================
# Checkin manual con horarios (migrado de check_in_manual.py, hook)
# ============================================

@accesos_bp.post("/check_in_manual")
async def post_check_in_manual_hook(request: Request):
    payload = _ocr_payload(request)
    current_record = payload.get("current_record", {})
    answers = current_record.get('answers', {}) or payload.get('answers', {})

    user_id = payload.get('user_id') or service.user.get('user_id')
    timezone = payload.get('timezone', 'America/Mexico_City')
    record_id = current_record.get('_id')
    if isinstance(record_id, dict):
        record_id = record_id.get('$oid')

    option = answers.get(service.f['option_checkin'], '')

    if option == 'iniciar_turno':
        answers = service.check_in_manual(answers, user_id, timezone)
    elif option == 'cerrar_turno':
        answers = service.check_out_manual(answers, user_id, timezone, record_id)

    if answers.get(service.f['start_shift']) and answers.get(service.f['end_shift']) \
            and not answers.get(service.f['horas_trabajadas']):
        answers = service.set_work_hours(answers, answers.get(service.f['start_shift']), answers.get(service.f['end_shift']))

    return json({"status": 101, "replace_ans": answers}, status=200)

# ============================================
# Check de ubicacion de rondin (migrado de check_ubicacion_rondin.py, hook)
# ============================================

@accesos_bp.post("/check_ubicacion_rondin")
async def post_check_ubicacion_rondin_hook(request: Request):
    payload = _ocr_payload(request)
    current_record = payload.get("current_record", {})
    answers = current_record.get('answers', {}) or payload.get('answers', {})
    folio = current_record.get('folio', '')

    record_id = current_record.get('_id')
    if isinstance(record_id, dict):
        record_id = record_id.get('$oid')

    cat_area_rondin = answers.get(service.Location.AREAS_DE_LAS_UBICACIONES_CAT_OBJ_ID, {})
    nombre_area_rondin = service.unlist(cat_area_rondin.get(service.f['nombre_area'], []))
    nombre_ubicacion_rondin = service.unlist(cat_area_rondin.get(service.Location.f['location'], []))

    nombres_recorrido = service.get_recorridos_by_area(nombre_ubicacion_rondin, nombre_area_rondin)
    rondin = service.search_rondin_by_name(names=nombres_recorrido)

    if not rondin:
        if nombres_recorrido:
            service.create_rondin(answers, nombre_area_rondin, record_id, nombres_recorrido)
    else:
        rondin_areas = service.unlist(rondin).get('areas_del_rondin', [])
        for area in rondin_areas:
            if nombre_area_rondin == area.get('incidente_area', ''):
                fecha_area_registrada = area.get('fecha_hora_inspeccion_area', '')
                if fecha_area_registrada:
                    tz = pytz.timezone('America/Mexico_City')
                    fecha_reg = datetime.strptime(fecha_area_registrada, '%Y-%m-%d %H:%M:%S')
                    fecha_reg = tz.localize(fecha_reg)
                    ahora = datetime.now(tz)
                    ha_pasado_una_hora = (ahora - fecha_reg) >= timedelta(hours=1)
                    if ha_pasado_una_hora:
                        rondines = service.get_rondines_by_status()
                        service.close_rondines(rondines)
                        service.create_rondin(answers, nombre_area_rondin, record_id, nombres_recorrido)
                        nombre_area_rondin = ''
                    else:
                        nombre_area_rondin = ''

        if nombre_area_rondin:
            service.check_area_in_rondin(data_rondin=answers, area_rondin=nombre_area_rondin, rondin=rondin, record_id=record_id)

    grupo_incidencias = answers.get(service.f['grupo_incidencias_check'], [])
    if grupo_incidencias:
        format_grupo_incidencias = service.format_grupo_incidencias(grupo_incidencias, answers, folio)
        for incidencia in format_grupo_incidencias:
            service.create_incidence_record(answers=incidencia)

    # El script legacy no devuelve replace_ans (solo tiene efectos secundarios
    # en otros registros: BITACORA_RONDINES, BITACORA_INCIDENCIAS), asi que
    # aqui solo se confirma que el hook corrio, sin tocar las respuestas.
    return json({"status": 200, "msg": "ok"}, status=200)

# ============================================
# Rondines cache: resolucion de checks concurrentes por rondin
# (migrado de rondines_cache.py, hook, use_api). Implementacion alterna
# a /check_ubicacion_rondin: en vez de actualizar el rondin directo, junta
# los checks de varios guardias en una cache (rondin_caches) y resuelve un
# "ganador" por ubicacion+usuario antes de crear/actualizar la bitacora.
# ============================================

@accesos_bp.post("/rondines_cache")
async def post_rondines_cache_hook(request: Request):
    payload = _ocr_payload(request)
    current_record = payload.get("current_record", {})
    answers = current_record.get('answers', {}) or payload.get('answers', {})

    record_id = current_record.get('_id')
    if isinstance(record_id, dict):
        record_id = record_id.get('$oid')
    record_id = str(record_id) if record_id else record_id

    user_name = current_record.get('created_by_name', '')
    user_id = current_record.get('created_by_id', 0)
    user_email = current_record.get('created_by_email', '')
    timestamp = current_record.get('start_timestamp', '')
    timezone = current_record.get('timezone', 'America/Mexico_City')
    folio = current_record.get('folio', '')
    tz = pytz.timezone(timezone)

    location_data = answers.get(service.Location.AREAS_DE_LAS_UBICACIONES_CAT_OBJ_ID, {})
    location = service.unlist(location_data.get(service.Location.f['location'], ''))
    check_area = service.unlist(location_data.get(service.Location.f['area'], ''))

    #! 1. Obtener los recorridos existentes para el area ejecutada
    recorridos = service.search_rondin_by_area(location, check_area)
    if not recorridos:
        service.update_check_ubicacion(record_id)
        text_no_conf = 'Esta area no pertenece a este rondin.'
        comentario_actual = answers.get(service.f['comentario_check_area'], '')
        answers[service.f['comentario_check_area']] = (
            comentario_actual + '\n' + text_no_conf if comentario_actual else text_no_conf
        )

    #! 2. Se crea un cache con la informacion de el check
    service.create_cache(record_id, user_name, location, folio, timestamp, answers)
    await asyncio.sleep(5)
    cache = service.search_cache()

    #! 3. Se obtienen las ubicaciones(sin repetir) del cache
    service.get_locations_cache(cache)

    #! 4. Se verifica si ya hay ganadores y si no se buscan por ubicacion y si ya tiene tiempo el check
    winners = service.select_winner(cache)
    winners_ids = [winner.get('winner_id') for winner in winners]
    service.set_winners(winners_ids)
    cache = service.search_cache()

    #! 5. Verificar si eres un ganador
    if record_id in winners_ids:
        selected_winner = [winner for winner in winners if winner.get('winner_id') == record_id]
        winner = selected_winner[0] if selected_winner else None
        if winner:
            winner_timestamp = winner.get('winner_record', {}).get('timestamp')
            winner_date = winner_timestamp and datetime.fromtimestamp(winner_timestamp, tz).strftime('%Y-%m-%d %H:%M:%S')
            now = datetime.now(tz)
            if winner_date:
                winner_dt = tz.localize(datetime.strptime(winner_date, '%Y-%m-%d %H:%M:%S'))
                diff = now - winner_dt
                winner_hour = winner_dt.strftime('%Y-%m-%d %H:%M:%S')

                #! Verificar si hay rondines que cerrar
                rondines = service.get_rondines_by_status()
                service.close_rondines(rondines)

                #! 7. Verificamos si ha pasado mas de 15 minutos de este check pasado
                if diff.total_seconds() > 900 and winner.get('type') == 'closed_winner':
                    #! 7-1 Se busca una bitacora cerrada para la hora en que se hizo este check
                    bitacora = service.search_closed_bitacora_by_time(winner.get('location'), user_name, winner_hour)
                    await asyncio.sleep(5)
                    winner_checks = service.search_cache(winner_id=winner.get('winner_id'), location=winner.get('location'), user_name=user_name)
                    #! 7-1-1 Se filtran los checks que pertenezcan a la hora del check ganador
                    window_seconds = 30 * 60  # 30 minutos
                    start_dt = winner_dt
                    end_dt = winner_dt + timedelta(seconds=window_seconds)
                    filter_winner_checks = []
                    for check in winner_checks:
                        check_timestamp = check.get('timestamp')
                        if not check_timestamp:
                            continue
                        check_dt = datetime.fromtimestamp(check_timestamp, tz)
                        if start_dt <= check_dt <= end_dt:
                            filter_winner_checks.append(check)
                    winner_checks = filter_winner_checks
                    winner_checks.append(winner.get('winner_record', {}))
                    if bitacora:
                        #! 7-1-2. Actualizar una bitacora ya cerrada con los checks perdidos
                        service.update_bitacora(winner_checks, bitacora, current_record, timezone, user_id, user_email, timestamp)
                    else:
                        #! 7-1-3. Crea una bitacora ya cerrada con los checks perdidos
                        winner_record = winner.get('winner_record', {})
                        winner_record.update({'checks': winner_checks})
                        service.create_bitacora(winner_record, recorridos, location, timezone, user_name, user_id, user_email, check_area, closed=True)
                    clear_ids = [check.get('_id') for check in winner_checks]
                    service.clear_cache(list_ids=clear_ids)
                else:
                    #! 7-2-1 Se busca una bitacora activa para la hora en que se hizo este check
                    bitacora = service.search_active_bitacora_by_rondin(recorridos, location, user_name)
                    await asyncio.sleep(5)
                    winner_checks = service.search_cache(winner_id=winner.get('winner_id'), location=winner.get('location'), user_name=user_name)
                    winner_checks.append(winner.get('winner_record', {}))
                    if bitacora:
                        #! 7-2-2. Actualizar una bitacora con los checks realizados
                        service.update_bitacora(winner_checks, bitacora, current_record, timezone, user_id, user_email, timestamp)
                    else:
                        #! 7-2-3. Crea una bitacora con los checks realizados
                        winner_record = winner.get('winner_record', {})
                        winner_record.update({'checks': winner_checks})
                        service.create_bitacora(winner_record, recorridos, location, timezone, user_name, user_id, user_email, check_area)
                    clear_ids = [check.get('_id') for check in winner_checks]
                    service.clear_cache(list_ids=clear_ids)

    # El script legacy no devuelve replace_ans mas alla del comentario de "area
    # no configurada" (efectos secundarios en BITACORA_RONDINES via cache).
    return json({"status": 101, "replace_ans": answers}, status=200)

# ============================================
# Rondines: API de gestion de recorridos (migrado de rondines.py)
# ============================================

def _bool_param(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() == 'true'

@accesos_bp.post("/create_rondin")
async def post_create_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.create_recorrido_rondin(payload.get("rondin_data", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/claim_rondin")
async def post_claim_rondin(request: Request):
    payload = _ocr_payload(request)
    ok, data = service.claim_rondin(payload.get("record_id", ""), user_id=payload.get("user_id"))
    return json({"success": ok, "data": data}, status=200 if ok else 400)

@accesos_bp.post("/create_incidencia_by_rondin")
async def post_create_incidencia_by_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.create_incidencia_by_rondin(payload.get("rondin_data", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/crear_incidencia_desde_rondin")
async def post_crear_incidencia_desde_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.crear_incidencia_desde_rondin(
        record_id=payload.get("record_id", ""),
        index=payload.get("index", -1),
        fecha=payload.get("fecha"),
        comentario=payload.get("comentario"),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/get_incidence_by_id")
async def post_get_incidence_by_id(request: Request):
    payload = _ocr_payload(request)
    response = service.get_incidence_by_id(record_id=payload.get("record_id", ""))
    return json({"data": response}, status=200)

@accesos_bp.post("/get_inspeccion")
async def post_get_inspeccion(request: Request):
    payload = _ocr_payload(request)
    response = service.get_inspeccion(record_id=payload.get("record_id", ""), rondin_id=payload.get("rondin_id"))
    return json({"data": response}, status=200)

@accesos_bp.post("/delete_rondin")
async def post_delete_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.delete_rondin(folio=payload.get("folio", ""))
    return json({"data": response}, status=200)

@accesos_bp.post("/edit_areas_rondin")
async def post_edit_areas_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.edit_areas_rondin(
        areas=payload.get("areas", []),
        folio=payload.get("folio", ""),
        record_id=payload.get("record_id", "")
    )
    return json({"data": response}, status=200)



def _rondines_params(request: Request) -> dict:
    """ Parametros de los listados de rondines: query string (GET) o JSON/form (POST, para facets). """
    if request.method == "POST":
        return _ocr_payload(request) or {}
    return {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in request.args.items()}

def _rondines_int(value, default):
    try:
        return int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default

@accesos_bp.route("/get_recorridos", methods=["GET", "POST"])
async def get_get_recorridos(request: Request):
    p = _rondines_params(request)
    response = service.get_recorridos(
        date_from=p.get("date_from"),
        date_to=p.get("date_to"),
        area_details=_bool_param(p.get("area_details"), default=False),
        limit=_rondines_int(p.get("limit"), 20),
        offset=_rondines_int(p.get("offset"), 0),
        facets=p.get("facets", []) or [],
        paginated=_bool_param(p.get("paginated"), default=False),
    )
    return json({"data": response}, status=200)

@accesos_bp.route("/get_bitacora", methods=["GET", "POST"])
async def get_get_bitacora(request: Request):
    p = _rondines_params(request)
    response = service.get_bitacora(
        date_from=p.get("date_from"),
        date_to=p.get("date_to"),
        area_details=_bool_param(p.get("area_details"), default=False),
        limit=_rondines_int(p.get("limit"), 15),
        offset=_rondines_int(p.get("offset"), 0),
        ubicacion=p.get("ubicacion", ""),
        nombre_rondin=p.get("nombre_rondin", ""),
        locations=_lista(p.get("locations")),
        facets=p.get("facets", []) or [],
        paginated=_bool_param(p.get("paginated"), default=False),
        record_id=p.get("record_id") or None,
    )
    return json({"data": response}, status=200)

@accesos_bp.route("/get_all_checks", methods=["GET", "POST"])
async def get_get_all_checks(request: Request):
    p = _rondines_params(request)
    response = service.get_all_checks(
        ubicacion=p.get("ubicacion", ""),
        nombre_rondin=p.get("nombre_rondin", ""),
        locations=_lista(p.get("locations")),
        facets=p.get("facets", []) or [],
        limit=_rondines_int(p.get("limit_checks", p.get("limit")), None),
        skip=_rondines_int(p.get("skip"), 0),
        dateFrom=p.get("dateFrom", ""),
        dateTo=p.get("dateTo", ""),
        filterDate=p.get("filterDate", ""),
    )
    return json({"data": response}, status=200)

@accesos_bp.route("/get_incidencias_rondines", methods=["GET", "POST"])
async def get_get_incidencias_rondines(request: Request):
    p = _rondines_params(request)
    limit = _rondines_int(p.get("limit"), 20)
    offset = _rondines_int(p.get("offset"), 0)
    if _bool_param(p.get("paginated"), default=False):
        # Buscador avanzado: paginado por incidencia, con filtros.
        response = service.get_incidencias_rondines_page(
            locations=_lista(p.get("locations")), date_from=p.get("date_from"), date_to=p.get("date_to"),
            facets=p.get("facets", []) or [], limit=limit, skip=offset)
    else:
        response = service.get_incidencias_rondines(
            location=p.get("ubicacion"), area=p.get("area"), date_from=p.get("date_from"),
            date_to=p.get("date_to"), limit=limit, offset=offset)
    return json({"data": response}, status=200)

@accesos_bp.get("/get_search_fields_recorridos")
async def get_search_fields_recorridos(request: Request):
    return json({"data": service.get_search_fields_recorridos()}, status=200)

@accesos_bp.post("/get_search_counts_recorridos")
async def post_get_search_counts_recorridos(request: Request):
    p = _ocr_payload(request)
    return json({"data": service.get_search_counts_recorridos(
        date_from=p.get("date_from"), date_to=p.get("date_to"),
        facets=p.get("facets", []) or [], candidates=p.get("candidates", []) or [])}, status=200)

@accesos_bp.get("/get_search_fields_rondines")
async def get_search_fields_rondines(request: Request):
    return json({"data": service.get_search_fields_rondines()}, status=200)

@accesos_bp.post("/get_search_counts_rondines")
async def post_get_search_counts_rondines(request: Request):
    p = _ocr_payload(request)
    return json({"data": service.get_search_counts_rondines(
        date_from=p.get("date_from"), date_to=p.get("date_to"), locations=_lista(p.get("locations")),
        facets=p.get("facets", []) or [], candidates=p.get("candidates", []) or [])}, status=200)

@accesos_bp.get("/get_search_fields_check_areas")
async def get_search_fields_check_areas(request: Request):
    return json({"data": service.get_search_fields_check_areas()}, status=200)

@accesos_bp.post("/get_search_counts_check_areas")
async def post_get_search_counts_check_areas(request: Request):
    p = _ocr_payload(request)
    return json({"data": service.get_search_counts_check_areas(
        locations=_lista(p.get("locations")), dateFrom=p.get("dateFrom", ""), dateTo=p.get("dateTo", ""),
        filterDate=p.get("filterDate", ""), facets=p.get("facets", []) or [],
        candidates=p.get("candidates", []) or [])}, status=200)

@accesos_bp.get("/get_search_fields_incidencias_rondines")
async def get_search_fields_incidencias_rondines(request: Request):
    return json({"data": service.get_search_fields_incidencias_rondines()}, status=200)

@accesos_bp.post("/get_search_counts_incidencias_rondines")
async def post_get_search_counts_incidencias_rondines(request: Request):
    p = _ocr_payload(request)
    return json({"data": service.get_search_counts_incidencias_rondines(
        locations=_lista(p.get("locations")), date_from=p.get("date_from"), date_to=p.get("date_to"),
        facets=p.get("facets", []) or [], candidates=p.get("candidates", []) or [])}, status=200)

@accesos_bp.get("/get_catalog_areas")
async def get_get_catalog_areas(request: Request):
    response = service.get_catalog_areas(ubicacion=request.args.get("ubicacion", ""))
    return json({"data": response}, status=200)


@accesos_bp.get("/get_rondin_by_id")
async def get_get_rondin_by_id(request: Request):
    response = service.get_rondin_by_id(record_id=request.args.get("record_id", ""))
    return json({"data": response}, status=200)


@accesos_bp.get("/get_rondines_images")
async def get_get_rondines_images(request: Request):
    areas = request.args.getlist("areas") or None
    response = service.get_rondines_images(
        location=request.args.get("ubicacion"),
        areas=areas,
        date_from=request.args.get("date_from"),
        date_to=request.args.get("date_to"),
        limit=int(request.args.get("limit", 20)),
        offset=int(request.args.get("offset", 0)),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_bitacora_rondines")
async def get_get_bitacora_rondines(request: Request):
    response = service.get_bitacora_rondines(
        location=request.args.get("ubicacion"),
        nombre_rondin=request.args.get("nombre_rondin"),
        year=request.args.get("year"),
        month=request.args.get("month"),
        timezone=request.args.get("timezone"),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_check_by_id")
async def get_get_check_by_id(request: Request):
    response = service.get_check_by_id(
        record_id=request.args.get("record_id", ""),
        timezone=request.args.get("timezone"),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_bitacora_by_id")
async def get_get_bitacora_by_id(request: Request):
    response = service.get_bitacora_by_id(
        record_id=request.args.get("record_id", ""),
        timezone=request.args.get("timezone"),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_catalog_areas_formatted")
async def get_get_catalog_areas_formatted(request: Request):
    response = service.get_catalog_areas_formatted(ubicacion=request.args.get("ubicacion", ""))
    return json({"data": response}, status=200)

@accesos_bp.post("/get_catalog_areas_formatted")
async def post_get_catalog_areas_formatted(request: Request):
    # POST porque dynamic_filters es una lista de dicts -- no cabe de forma
    # confiable en query string (mismo motivo que list_bitacora).
    payload = _ocr_payload(request)
    response = service.get_catalog_areas_formatted(
        locations= payload.get('locations', []),
        limit= payload.get('limit', 25),
        skip= payload.get('offset',0),
        search= payload.get('search', ''),
        search_fields= payload.get('search_fields',[]),
        dynamic_filters= payload.get('dynamic_filters', []),
        facets= payload.get('facets', []) or [],
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_search_fields_areas")
async def get_search_fields_areas(request: Request):
    return json({"data": service.get_search_fields_areas()}, status=200)

@accesos_bp.post("/get_search_counts_areas")
async def post_get_search_counts_areas(request: Request):
    payload = _ocr_payload(request)
    records = service.get_search_counts_areas(
        locations=_lista(payload.get("locations")),
        facets=payload.get("facets", []) or [],
        candidates=payload.get("candidates", []) or [],
    )
    return json({"data": records}, status=200)

@accesos_bp.post("/get_rondines_by_area")
async def post_get_rondines_by_area(request: Request):
    payload = _ocr_payload(request)
    response = service.get_rondines_by_area(
        area_id= payload.get('area_id', []),
        limit= payload.get('limit', 25),
        skip= payload.get('offset',0),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/get_incidencias_by_area")
async def post_get_incidencias_by_area(request: Request):
    payload = _ocr_payload(request)
    response = service.get_incidencias_by_area(
        area_id= payload.get('area_id', []),
        limit= payload.get('limit', 25),
        skip= payload.get('offset',0),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/catalago_grupos_recorridos")
async def get_catalago_grupos_recorridos(request: Request):
    response = service.catalago_grupos_recorridos()
    return json({"data": response}, status=200)

@accesos_bp.get("/catalogo_inspecciones")
async def get_catalogo_inspecciones(request: Request):
    response = service.catalogo_inspecciones()
    return json({"data": response}, status=200)

@accesos_bp.post("/pause_or_play_rondin")
async def post_pause_or_play_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.pause_or_play_rondin(
        record_id=payload.get("record_id", ""),
        paused=_bool_param(payload.get("paused"), default=True),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/update_rondin")
async def post_update_rondin(request: Request):
    payload = _ocr_payload(request)
    response = service.update_rondin(folio=payload.get("folio", ""), rondin_data=payload.get("rondin_data", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/update_inspeccion")
async def post_update_inspeccion(request: Request):
    payload = _ocr_payload(request)
    response = service.update_inspeccion(folio=payload.get("folio", ""), rondin_data=payload.get("rondin_data", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/asignar_recorrido")
async def post_asignar_recorrido(request: Request):
    payload = _ocr_payload(request)
    response = service.asignar_recorrido(folio=payload.get("folio", ""), asignado_a=payload.get("asignado_a", []))
    return json({"data": response}, status=200)

@accesos_bp.post("/run_cron")
async def post_run_cron(request: Request):
    payload = _ocr_payload(request)
    response = service.run_cron(dag_id=payload.get("dag_id", []))
    return json({"data": response}, status=200)

# ============================================
# Actualizacion de status de pases vencidos (migrado de Rutinas/update_status_pass.py, use_api)
# ============================================

@accesos_bp.post("/update_status_pass")
async def post_update_status_pass(request: Request):
    payload = _ocr_payload(request)
    answers = payload.get("answers", {})
    matched_documents = service.update_pass_status()
    return json({"status": 101, "replace_ans": answers, "matched_documents": matched_documents}, status=200)

# ============================================
# Filtros de listados (migrado de filters.py)
# ============================================

@accesos_bp.get("/filters_recorridos")
async def get_filters_recorridos(request: Request):
    return json({"data": service.get_filters_recorridos()}, status=200)

@accesos_bp.get("/filters_rondines")
async def get_filters_rondines(request: Request):
    return json({"data": service.get_filters_rondines()}, status=200)

@accesos_bp.get("/filters_check_areas")
async def get_filters_check_areas(request: Request):
    return json({"data": service.get_filters_check_areas()}, status=200)

@accesos_bp.get("/filters_incidencias_rondines")
async def get_filters_incidencias_rondines(request: Request):
    return json({"data": service.get_filters_incidencias_rondines()}, status=200)

@accesos_bp.get("/filters_incidencias")
async def get_filters_incidencias(request: Request):
    return json({"data": service.get_filters_incidencias()}, status=200)

@accesos_bp.get("/filters_fallas")
async def get_filters_fallas(request: Request):
    return json({"data": service.get_filters_fallas()}, status=200)

@accesos_bp.get("/filters_in_and_out")
async def get_filters_in_and_out(request: Request):
    return json({"data": service.get_filters_in_and_out()}, status=200)

@accesos_bp.get("/filters_pases")
async def get_filters_pases(request: Request):
    return json({"data": service.get_filters_pases()}, status=200)

@accesos_bp.get("/catalog_direcciones")
async def get_catalog_direcciones(request: Request):
    return json({"data": service.get_catalog_direcciones()}, status=200)

@accesos_bp.get("/filters_areas")
async def get_filters_areas(request: Request):
    return json({"data": service.get_filters_areas()}, status=200)

@accesos_bp.get("/get_area_by_id")
async def get_get_area_by_id(request: Request):
    response = service.get_area_by_id(record_id=request.args.get("record_id", ""))
    return json({"data": response}, status=200)

@accesos_bp.post("/create_area")
async def post_create_area(request: Request):
    # Ruta directa (sin el envoltorio de workflow-hook de /update_area) para
    # crear un area dado {ubicacion, nombre, tipo_de_area} desde el front --
    # ver create_new_area más abajo, requiere tipo_de_area (catalogo
    # tipo_de_areas, ver /filters_areas para valores vistos en uso).
    payload = _ocr_payload(request)
    data = {
        'ubicacion': payload.get('ubicacion', ''),
        'nombre_nueva_area': payload.get('nombre', ''),
        'tipo_de_area': payload.get('tipo_de_area', ''),
        'foto_area': payload.get('foto_area', []),
        'qr_area': payload.get('qr_area', ''),
        # Select de la forma con valores "si"/"no"; el front manda "no" si el switch esta apagado
        'multiple_ubicacion': 'si' if payload.get('multiple_ubicacion') == 'si' else 'no',
        # nombre_direccion del catálogo de contacto; si no viene se usa la de la ubicación
        'direccion': payload.get('direccion', ''),
        # Checkbox "Utilizar Area en:" (pases, incidencias, rondines, ...)
        'usos': payload.get('usos') or [],
    }
    # Mismas validaciones que el hook update_area.py de addons
    ubicacion, nombre, qr = data['ubicacion'], data['nombre_nueva_area'], data['qr_area']
    if not ubicacion or not nombre:
        return json({"exception": {"title": "Datos incompletos", "msg": "La ubicación y el nombre del área son obligatorios."}}, status=400)
    if service.exists_area(ubicacion, nombre):
        return json({"exception": {"title": "Área duplicada", "msg": "Ya existe un área con ese nombre en esta ubicación."}}, status=400)
    if qr:
        qr_data = service.get_area_ubicacion_record(tag_id_area=qr)
        if qr_data and service.unlist(qr_data.get('tag_id_area')) == qr:
            area_qr = service.unlist(qr_data.get('area', ''))
            ubicacion_qr = service.unlist(qr_data.get('ubicacion', ''))
            msg = f"Ya se ha registrado este QR en el área {area_qr} ({ubicacion_qr})."
            return json({"exception": {"title": "QR ya asignado", "msg": msg}}, status=400)

    response = service.create_new_area(data, geolocation_area=payload.get('geolocalizacion'))
    if isinstance(response, dict) and response.get('status_code') == 208:
        return json({"exception": {"title": "Área duplicada", "msg": "Ya existe un área con ese nombre en esta ubicación."}}, status=400)
    if not isinstance(response, dict) or response.get('status_code') not in (200, 201, 202):
        # LKF regresa los errores de campo como {field_id: {label, msg: [...]}}
        errores = (response or {}).get('json') if isinstance(response, dict) else None
        if isinstance(errores, dict):
            textos = [f"{e.get('label', '')}: {', '.join(e.get('msg', []) if isinstance(e.get('msg'), list) else [str(e.get('msg', ''))])}"
                      for e in errores.values() if isinstance(e, dict)]
            msg = '; '.join(t for t in textos if t.strip(': ')) or str(errores)
        else:
            msg = str(errores or response)
        return json({"exception": {"title": "Error al crear el área", "msg": msg}}, status=400)
    # No se regresa la respuesta cruda de LKF: su llave "json" hace que errorMsj
    # del front la tome como errores de campo aunque el registro sí se creó.
    creado = response.get('json') or {}
    return json({"data": {
        "status": "ok",
        "msg": "Área creada correctamente",
        "record_id": creado.get('id', ''),
        "folio": creado.get('folio', ''),
    }}, status=200)

@accesos_bp.post("/update_full_area")
async def post_update_full_area(request: Request):
    # Edición de todos los campos de un área desde el front. Solo se parchan las
    # llaves que manda el front; mismas validaciones que /create_area, sin
    # contar al área que se está editando.
    payload = _ocr_payload(request)
    record_id = payload.get('record_id', '')
    if not record_id:
        return json({"exception": {"title": "Datos incompletos", "msg": "Falta el record_id del área."}}, status=400)
    actual = service.get_area_by_id(record_id)
    if not actual:
        return json({"exception": {"title": "Área no encontrada", "msg": "No se encontró el área a editar."}}, status=400)

    campos = ('nombre', 'ubicacion', 'direccion', 'tipo_de_area', 'area_status', 'area_state',
              'qr_area', 'foto_area', 'geolocalizacion', 'multiple_ubicacion', 'usos')
    data = {k: payload[k] for k in campos if k in payload}
    for k in ('nombre', 'ubicacion', 'qr_area'):
        if isinstance(data.get(k), str):
            data[k] = data[k].strip()
    if 'nombre' in data and not data['nombre']:
        return json({"exception": {"title": "Datos incompletos", "msg": "El nombre del área es obligatorio."}}, status=400)
    if 'ubicacion' in data and not data['ubicacion']:
        return json({"exception": {"title": "Datos incompletos", "msg": "La ubicación del área es obligatoria."}}, status=400)
    if 'tipo_de_area' in data and not data['tipo_de_area']:
        return json({"exception": {"title": "Datos incompletos", "msg": "El tipo de área es obligatorio."}}, status=400)
    if 'area_state' in data and data['area_state'] not in ('activa', 'inactiva'):
        return json({"exception": {"title": "Dato inválido", "msg": "El estado debe ser activa o inactiva."}}, status=400)
    if 'multiple_ubicacion' in data and data['multiple_ubicacion'] not in ('si', 'no'):
        return json({"exception": {"title": "Dato inválido", "msg": "Múltiple ubicación debe ser si o no."}}, status=400)

    nombre_actual = service.unlist(actual.get('rondin_area', ''))
    ubicacion_actual = service.unlist(actual.get('ubicacion', ''))
    nombre = data.get('nombre', nombre_actual)
    ubicacion = data.get('ubicacion', ubicacion_actual)
    if (nombre, ubicacion) != (nombre_actual, ubicacion_actual) and service.exists_area(ubicacion, nombre):
        return json({"exception": {"title": "Área duplicada", "msg": "Ya existe un área con ese nombre en esta ubicación."}}, status=400)

    qr = data.get('qr_area')
    if qr:
        qr_data = service.get_area_ubicacion_record(tag_id_area=qr)
        if qr_data and service.unlist(qr_data.get('tag_id_area')) == qr and str(qr_data.get('_id')) != record_id:
            area_qr = service.unlist(qr_data.get('area', ''))
            ubicacion_qr = service.unlist(qr_data.get('ubicacion', ''))
            msg = f"Ya se ha registrado este QR en el área {area_qr} ({ubicacion_qr})."
            return json({"exception": {"title": "QR ya asignado", "msg": msg}}, status=400)

    response = service.update_full_area(record_id, data)
    if not isinstance(response, dict) or response.get('status_code') not in (200, 201, 202):
        errores = (response or {}).get('json') if isinstance(response, dict) else None
        msg = errores.get('error') if isinstance(errores, dict) and errores.get('error') else str(errores or response)
        return json({"exception": {"title": "Error al editar el área", "msg": msg}}, status=400)
    # Igual que /create_area: sin la respuesta cruda de LKF (su llave "json"
    # hace que errorMsj del front la tome como error).
    return json({"data": {"status": "ok", "msg": "Área actualizada correctamente", "record_id": record_id}}, status=200)

@accesos_bp.post("/update_area_estado")
async def post_update_area_estado(request: Request):
    payload = _ocr_payload(request)
    response = service.update_area_estado(
        record_id=payload.get("record_id", ""),
        estado=payload.get("estado", ""),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/update_area_disponibilidad")
async def post_update_area_disponibilidad(request: Request):
    payload = _ocr_payload(request)
    response = service.update_area_disponibilidad(
        record_id=payload.get("record_id", ""),
        disponibilidad=payload.get("disponibilidad", ""),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/create_impresion_qr")
async def post_create_impresion_qr(request: Request):
    payload = _ocr_payload(request)
    try:
        paginas = int(payload.get('paginas', 0))
    except (TypeError, ValueError):
        paginas = 0
    if paginas < 1:
        return json({"exception": {"title": "Datos incompletos", "msg": "Indica cuántas páginas quieres imprimir (mínimo 1)."}}, status=400)

    response = service.create_impresion_qr(paginas)
    if not isinstance(response, dict) or response.get('status_code') not in (200, 201, 202):
        errores = response.get('json') if isinstance(response, dict) else response
        return json({"exception": {"title": "Error al crear la plantilla", "msg": str(errores)}}, status=400)
    creado = response.get('json') or {}
    return json({"data": {
        "status": "ok",
        "msg": "Plantilla creada correctamente",
        "record_id": creado.get('id', ''),
        "folio": creado.get('folio', ''),
    }}, status=200)

@accesos_bp.get("/get_plantillas_impresion_qr")
async def get_plantillas_impresion_qr(request: Request):
    response = service.get_plantillas_impresion_qr()
    return json({"data": response}, status=200)

@accesos_bp.get("/filters_paqueteria")
async def get_filters_paqueteria(request: Request):
    return json({"data": service.get_filters_paqueteria()}, status=200)

@accesos_bp.get("/filters_concesionados")
async def get_filters_concesionados(request: Request):
    return json({"data": service.get_filters_concesionados()}, status=200)

@accesos_bp.get("/filters_perdidos")
async def get_filters_perdidos(request: Request):
    return json({"data": service.get_filters_perdidos()}, status=200)

@accesos_bp.get("/filters_notas")
async def get_filters_notas(request: Request):
    return json({"data": service.get_filters_notas()}, status=200)

@accesos_bp.get("/filters_transportistas")
async def get_filters_transportistas(request: Request):
    return json({"data": service.get_filters_transportistas()}, status=200)

# ============================================
# Config de accesos: permisos legacy (migrado de config_access.py, hook)
# ============================================

@accesos_bp.post("/set_config")
async def post_set_config(request: Request):
    # Deshabilitado (1509): set_config comparte/descomparte con set_item_permits sin guardas.
    return json({"error": "set_config deshabilitado (1509)"}, status=503)

# ============================================
# Transportistas: pases, bitacora de recepcion e inspecciones CTPAT
# (migrado de transportistas.py / transportistas_bitacoras.py, use_api)
# ============================================

@accesos_bp.post("/create_pass_transportista")
async def post_create_pass_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.create_pass_transportista(payload.get("payload", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/create_visit_transportista")
async def post_create_visit_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.create_visit_transportista(payload.get("payload", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/generate_submit_token_transportista")
async def post_generate_submit_token_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.generate_submit_token_transportista(payload.get("record_id"))
    return json({"data": response}, status=200)

@accesos_bp.get("/get_andenes")
async def get_get_andenes(request: Request):
    return json({"data": service.get_andenes()}, status=200)

@accesos_bp.get("/get_bitac_transportista_record")
async def get_get_bitac_transportista_record(request: Request):
    record_id = request.args.get("record_id")
    response = service.get_bitac_transportista_record(record_id)
    if response:
        response["etapas"] = service.get_etapas_transportista(record_id)
    return json({"data": response}, status=200)

@accesos_bp.get("/get_bitac_transportista_records")
async def get_get_bitac_transportista_records(request: Request):
    return json({"data": service.get_bitac_transportista_records()}, status=200)

@accesos_bp.post("/get_bitac_transportista_records")
async def post_get_bitac_transportista_records(request: Request):
    # POST porque facets es una lista de dicts y los filtros son listas.
    payload = _ocr_payload(request)
    allowed_params = [
        "date_from", "date_to", "tipo_de_vehiculo", "proveedor_cliente", "anden_asignado",
        "estatus", "tipo_de_operacion", "conductor", "material", "search",
        "skip", "limit", "pagination", "facets", "locations",
    ]
    filters = {k: payload.get(k) for k in allowed_params if payload.get(k) is not None}
    if filters.get('skip') is not None:
        filters['skip'] = int(filters['skip'])
    if filters.get('limit') is not None:
        filters['limit'] = int(filters['limit'])
    return json({"data": service.get_bitac_transportista_records(**filters)}, status=200)

@accesos_bp.get("/get_horarios_data")
async def get_get_horarios_data(request: Request):
    dia = request.args.get("dia")
    response = service.get_horarios_data(dia=int(dia) if dia is not None else None)
    return json({"data": response}, status=200)

@accesos_bp.get("/get_pass_transportista")
async def get_get_pass_transportista(request: Request):
    response = service.get_pass_transportista(
        record_id=request.args.get("record_id"),
        token=request.args.get("token"),
        folio=request.args.get("folio"),
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_users_data_transportista")
async def get_get_users_data_transportista(request: Request):
    locations = request.args.getlist("locations") or None
    response = service.get_users_data(locations=locations)
    return json({"data": response}, status=200)

@accesos_bp.get("/get_location_data")
async def get_get_location_data(request: Request):
    response = service.get_location_data(request.args.get("location"))
    return json({"data": response}, status=200)

@accesos_bp.get("/get_proveedores_transportista")
async def get_get_proveedores_transportista(request: Request):
    return json({"data": service.get_proveedores_transportista()}, status=200)

@accesos_bp.get("/validate_token_transportista")
async def get_validate_token_transportista(request: Request):
    response = service.validate_token(
        record_id=request.args.get("record_id"),
        token=request.args.get("token"),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/update_information_transportista")
async def post_update_information_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.update_information_transportista(payload.get("payload", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/save_bitac_transportista_record")
async def post_save_bitac_transportista_record(request: Request):
    payload = _ocr_payload(request)
    response = service.save_bitac_transportista_record(payload.get("record_id"), payload.get("payload", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/delete_bitac_transportista_items")
async def post_delete_bitac_transportista_items(request: Request):
    payload = _ocr_payload(request)
    response = service.delete_bitac_transportista_items(payload.get("record_id"), payload.get("payload", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/save_inspecciones")
async def post_save_inspecciones(request: Request):
    payload = _ocr_payload(request)
    response = service.save_inspecciones(payload.get("record_id"), payload.get("inspecciones", []))
    return json({"data": response}, status=200)

@accesos_bp.post("/save_inspecciones_sello")
async def post_save_inspecciones_sello(request: Request):
    payload = _ocr_payload(request)
    response = service.save_inspecciones_sello(payload.get("record_id"), payload.get("inspecciones", []))
    return json({"data": response}, status=200)

@accesos_bp.get("/get_search_fields_transportistas")
async def get_get_search_fields_transportistas(request: Request):
    return json({"data": service.get_search_fields_transportistas()}, status=200)

@accesos_bp.post("/get_search_counts_transportistas")
async def post_get_search_counts_transportistas(request: Request):
    payload = _ocr_payload(request)
    response = service.get_search_counts_transportistas(
        date_from=payload.get("date_from"),
        date_to=payload.get("date_to"),
        locations=payload.get("locations"),
        facets=payload.get("facets", []) or [],
        candidates=payload.get("candidates", []) or [],
    )
    return json({"data": response}, status=200)

@accesos_bp.get("/get_inspeccion_record")
async def get_get_inspeccion_record(request: Request):
    response = service.get_inspeccion_record(request.args.get("record_id"), request.args.get("tipo", ""))
    return json({"data": response}, status=200)

@accesos_bp.post("/get_fotografias_transportista")
async def post_get_fotografias_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.get_fotografias(payload.get("registros", []) or [])
    return json({"data": response}, status=200)

@accesos_bp.post("/get_form_fields_transportista")
async def post_get_form_fields_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.get_form_fields(payload.get("form_ids", []) or [])
    return json({"data": response}, status=200)

@accesos_bp.get("/get_config_flujo_transportistas")
async def get_get_config_flujo_transportistas(request: Request):
    return json({"data": service.get_config_flujo_transportistas()}, status=200)

@accesos_bp.get("/get_formas_inspeccion_transportista")
async def get_get_formas_inspeccion_transportista(request: Request):
    response = service.get_formas_inspeccion(request.args.get("ubicacion"))
    return json({"data": response}, status=200)

@accesos_bp.post("/send_aviso_correo_transportista")
async def post_send_aviso_correo_transportista(request: Request):
    payload = _ocr_payload(request)
    response = service.send_aviso_correo_transportista(payload.get("record_id"), payload.get("email_to"))
    return json({"data": response}, status=200)

# ============================================
# Offline services: sincronizacion CouchDB <-> LinkaForm
# (migrado de offline_services.py, use_api)
#
# cr_db se resuelve una vez por request (nunca se guarda en el singleton
# `service`) a partir de user_id, igual que hacia el script legacy con
# self.cr_db = self.get_couch_user_db(f'clave_{user_id}').
# ============================================

def _resolve_offline_user_id(payload):
    current_record = payload.get("current_record", {}) or {}
    return current_record.get('created_by_id') or payload.get('user_id') or 0

@accesos_bp.post("/get_user_catalogs")
async def post_get_user_catalogs(request: Request):
    response = service.get_user_catalogs()
    return json({"data": response}, status=200)

@accesos_bp.post("/assign_user_inbox")
async def post_assign_user_inbox(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.assign_user_inbox(
        cr_db,
        data=payload.get("answers", {}),
        record_id=payload.get("record_id"),
        geolocation=payload.get("geolocation", []),
        folio=payload.get("folio"),
    )
    return json({"data": response}, status=200)

@accesos_bp.post("/complete_rondines")
async def post_complete_rondines(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.complete_rondines(cr_db, payload.get("records", []))
    return json({"data": response}, status=200)

@accesos_bp.post("/delete_rondines")
async def post_delete_rondines_offline(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.delete_rondines(cr_db, payload.get("records", []))
    return json({"data": response}, status=200)

@accesos_bp.post("/reasignar_rondines")
async def post_reasignar_rondines(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.reasignar_rondines(cr_db, payload.get("records", []), payload.get("user_to_assign", {}))
    return json({"data": response}, status=200)

@accesos_bp.post("/get_active_guards")
async def post_get_active_guards(request: Request):
    response = service.get_active_guards()
    return json({"data": response}, status=200)

@accesos_bp.post("/sync_records")
async def post_sync_records(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.sync_records(cr_db, app_records=payload.get("records", []), test=bool(payload.get("test", False)))
    return json({"data": response}, status=200)

@accesos_bp.post("/clean_db")
async def post_clean_db(request: Request):
    payload = _ocr_payload(request)
    user_id = _resolve_offline_user_id(payload)
    cr_db = service.get_couch_user_db(f'clave_{user_id}')
    response = service.clean_db(cr_db, status=payload.get("status", "received"), batch_size=payload.get("batch_size", 300))
    return json({"data": response}, status=200)

@accesos_bp.post("/fix_rondines")
async def post_fix_rondines(request: Request):
    service.fix_rondines()
    return json({"data": {"status_code": 200, "msg": "OK"}}, status=200)

# ============================================
# Contratistas · Contratos (ME-14). Script puente: contratos_sdk.py
# Las escrituras van en un hilo: hacen requests síncronos a LinkaForm.
# ============================================

# ME-13: mapeo y homologación de requerimientos del contrato (contratos_sdk.py).
@accesos_bp.post("/contratos/get_mapeo_contrato")
async def post_get_mapeo_contrato(request: Request):
    response = await asyncio.to_thread(service.get_mapeo_contrato, _ocr_payload(request).get("contrato_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/sugerir_mapeo")
async def post_sugerir_mapeo(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.sugerir_mapeo, p.get("filas"), bool(p.get("solo_sin_match")))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/save_mapeo_contrato")
async def post_save_mapeo_contrato(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_mapeo_contrato, p.get("contrato_id"), p.get("filas"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/crear_en_catalogo")
async def post_crear_en_catalogo(request: Request):
    response = await asyncio.to_thread(service.crear_en_catalogo, _ocr_payload(request).get("requerimiento"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/list_contratos")
async def post_list_contratos(request: Request):
    p = _ocr_payload(request)
    response = service.list_contratos(
        relacion_id=p.get("relacion_id"), estatus=p.get("estatus"),
        fin_desde=p.get("fin_desde"), fin_hasta=p.get("fin_hasta"), search=p.get("search"),
        limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/get_contrato")
async def post_get_contrato(request: Request):
    response = service.get_contrato(_ocr_payload(request).get("contrato_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/create_contrato")
async def post_create_contrato(request: Request):
    response = await asyncio.to_thread(service.create_contrato, _ocr_payload(request).get("contrato"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/update_contrato")
async def post_update_contrato(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.update_contrato, p.get("contrato_id"), p.get("contrato"))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/change_status_contrato")
async def post_change_status_contrato(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.change_status_contrato, p.get("contrato_id"), p.get("estatus_manual"), p.get("motivo", ""))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/aceptar_contrato")
async def post_aceptar_contrato(request: Request):
    response = await asyncio.to_thread(service.aceptar_contrato, _ocr_payload(request).get("contrato_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/conexiones/<op>")
async def post_conexiones(request: Request, op: str):
    """Invitación y alta de Conexiones entre cuentas (conexiones_sdk.py).
    ver_invitacion, canjear, solicitar_cuenta y completar_invitacion son públicas:
    las protege el token de la liga."""
    p = _ocr_payload(request)
    ops = {
        "invitar_conexion": lambda: service.invitar_conexion(p.get("relacion_id"), p.get("email"), p.get("mensaje"), p.get("origen")),
        "ver_invitacion": lambda: service.ver_invitacion(p.get("conexion_id"), p.get("token")),
        "canjear_invitacion": lambda: service.canjear_invitacion(p.get("conexion_id"), p.get("token"), p.get("credenciales"), p.get("llave")),
        "revisar_invitacion": lambda: service.revisar_invitacion(p.get("cuenta"), p.get("conexion_id"), p.get("token")),
        "aceptar_conexion": lambda: service.aceptar_conexion(p.get("cuenta"), p.get("conexion_id"), p.get("token")),
        "list_conexiones": lambda: service.list_conexiones(p.get("relacion_id")),
        "invitar_empresa": lambda: service.invitar_empresa(p.get("direccion"), p.get("invitacion"), p.get("origen")),
        "reenviar_invitacion": lambda: service.reenviar_invitacion(p.get("conexion_id"), p.get("origen")),
        "cancelar_invitacion": lambda: service.cancelar_invitacion(p.get("conexion_id")),
        "list_invitaciones": lambda: service.list_invitaciones(p.get("direccion")),
        "solicitar_cuenta": lambda: service.solicitar_cuenta(p.get("conexion_id"), p.get("token"), p.get("solicitud")),
        "completar_invitacion": lambda: service.completar_invitacion(
            p.get("conexion_id"), p.get("token"), p.get("cuenta_cliente"), p.get("conexion_cliente"), p.get("token_cliente")),
        "estado_conexion": lambda: service.estado_conexion(p.get("conexion_id"), p.get("estado")),
    }
    if op not in ops:
        return json({"error": f"Operación desconocida: {op}"}, status=404)
    response = await asyncio.to_thread(ops[op])
    return json({"data": response}, status=200)


@accesos_bp.after_server_start
async def retomar_cola_sync(app, *_):
    """Lo que quedó sin mandar a otra cuenta antes de un reinicio (contratistas_sync_cola.py)."""
    service.sync_vigilar_cola()


@accesos_bp.post("/sync/<op>")
async def post_sync(request: Request, op: str):
    """Llamadas de la cuenta del cliente o del contratista (script sync_sdk.py).
    La guarda está en service.sync_recibir: solo el usuario entrante de una
    Conexión Aceptada."""
    response = await asyncio.to_thread(service.sync_recibir, op, _ocr_payload(request))
    return json({"data": response}, status=200)


@accesos_bp.post("/contratos/get_historial_contrato")
async def post_get_historial_contrato(request: Request):
    response = service.get_historial_contrato(_ocr_payload(request).get("contrato_id"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Relaciones (R-01). Script puente: relaciones_sdk.py
# ---------------------------------------------------------------------------

@accesos_bp.post("/relaciones/list_relaciones")
async def post_list_relaciones(request: Request):
    p = _ocr_payload(request)
    response = service.list_relaciones(
        p.get("direccion"), estatus=p.get("estatus"), search=p.get("search"),
        limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/get_relacion")
async def post_get_relacion(request: Request):
    response = service.get_relacion(_ocr_payload(request).get("relacion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/create_relacion")
async def post_create_relacion(request: Request):
    response = await asyncio.to_thread(service.create_relacion, _ocr_payload(request).get("relacion"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/get_asignacion_requerimientos")
async def post_get_asignacion_requerimientos(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.get_asignacion_requerimientos, p.get("search"), p.get("estatus"), p.get("requerimiento_ids"),
        p.get("limit", 25), p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/save_asignacion_requerimientos")
async def post_save_asignacion_requerimientos(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_asignacion_requerimientos, p.get("asignaciones"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/get_incumplimientos")
async def post_get_incumplimientos(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.get_incumplimientos, p.get("relacion_ids"), p.get("requerimiento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/notificar_incumplimientos")
async def post_notificar_incumplimientos(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.notificar_incumplimientos, p.get("relacion_ids"), p.get("motivo"), p.get("requerimiento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/get_equivalencias")
async def post_get_equivalencias(request: Request):
    response = await asyncio.to_thread(service.get_equivalencias, _ocr_payload(request).get("relacion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/save_equivalencias")
async def post_save_equivalencias(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_equivalencias, p.get("relacion_id"), p.get("filas"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/update_relacion")
async def post_update_relacion(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.update_relacion, p.get("relacion_id"), p.get("cambios"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/get_arbol_relacion")
async def post_get_arbol_relacion(request: Request):
    response = service.get_arbol_relacion(_ocr_payload(request).get("relacion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/relaciones/change_status_relacion")
async def post_change_status_relacion(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.change_status_relacion, p.get("relacion_id"), p.get("estatus"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Cumplimiento (ME-15). Script puente: cumplimiento_sdk.py
# ---------------------------------------------------------------------------

@accesos_bp.post("/cumplimiento/list_cumplimiento")
async def post_list_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = service.list_cumplimiento(
        relacion_id=p.get("relacion_id"), contrato_id=p.get("contrato_id"), sujeto_tipo=p.get("sujeto_tipo"),
        empleado_id=p.get("empleado_id"), anio=p.get("anio"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/set_estado_cumplimiento")
async def post_set_estado_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.set_estado_cumplimiento, p.get("cumplimiento_id"), p.get("estado"), p.get("motivo", ""))
    return json({"data": response}, status=200)


_DIARIAS = CandadoProcesos("tareas_diarias")  # una corrida a la vez entre todos los workers
_en_fondo = set()


def _lanzar_en_fondo(fn, candado):
    """Corre `fn` en un hilo sin esperar y responde 202: pasa del límite de 60 s de
    Sanic. Si `candado` está tomado, ya hay una corrida y esta se omite."""
    async def correr():
        # to_thread copia el contexto de la tarea: el usuario y el JWT del request
        # siguen disponibles aunque el request ya haya respondido.
        try:
            await asyncio.to_thread(fn)
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            candado.release()

    ya_corria = not candado.acquire(blocking=False)
    if ya_corria:
        print(f"[en_fondo] {fn.__name__} omitida: ya había una corrida", flush=True)
    else:
        # Se guarda la referencia para que el recolector no se lleve la tarea a medias.
        tarea = asyncio.create_task(correr())
        _en_fondo.add(tarea)
        tarea.add_done_callback(_en_fondo.discard)
    return json({"data": {"en_curso": True, "ya_corria": ya_corria}}, status=202)


@accesos_bp.post("/cumplimiento/recalcular_cumplimiento")
async def post_recalcular_cumplimiento(request: Request):
    p = _ocr_payload(request)
    if p.get("contrato_id") or p.get("relacion_id"):
        response = await asyncio.to_thread(
            service.recalcular_cumplimiento, p.get("contrato_id"), p.get("relacion_id"))
        return json({"data": response}, status=200)
    return _lanzar_en_fondo(service.recalcular_cumplimiento, service.RECALCULO)


# Proceso diario de la cuenta (2612-1865). Script puente: tareas_diarias_sdk.py
@accesos_bp.post("/tareas_diarias")
async def post_tareas_diarias(request: Request):
    return _lanzar_en_fondo(service.correr_tareas_diarias, _DIARIAS)


# Cumplimiento documental de Mi Empresa (ME-07-B), mismo script puente.
@accesos_bp.post("/cumplimiento/get_cumplimiento_documental")
async def post_get_cumplimiento_documental(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.get_cumplimiento_documental, p.get("anio"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/get_periodo_cumplimiento")
async def post_get_periodo_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.get_periodo_cumplimiento, p.get("requerimiento_id"), p.get("periodo_clave"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/subir_acuse")
async def post_subir_acuse(request: Request):
    response = await asyncio.to_thread(service.subir_acuse, _ocr_payload(request).get("acuse"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/generar_cumplimiento")
async def post_generar_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.generar_cumplimiento, p.get("requerimiento_id"), p.get("periodo_clave"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/descargar_cumplimiento")
async def post_descargar_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.descargar_cumplimiento, p.get("anio"), p.get("pestanas"))
    return json({"data": response}, status=200)


@accesos_bp.post("/cumplimiento/get_resumen_cumplimiento")
async def post_get_resumen_cumplimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.get_resumen_cumplimiento, p.get("limit", 50))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Activos y mantenimientos (ME-08-B). Script puente: activos_sdk.py
# ---------------------------------------------------------------------------

def _act_ruta(nombre, *claves, defaults=None):
    """Ruta /activos/<nombre> que pasa al servicio las claves del payload en orden."""
    defaults = defaults or {}

    async def handler(request: Request):
        p = _ocr_payload(request)
        args = [p.get(k, defaults.get(k)) for k in claves]
        response = await asyncio.to_thread(getattr(service, nombre), *args)
        return json({"data": response}, status=200)
    handler.__name__ = f"post_{nombre}"
    accesos_bp.add_route(handler, f"/activos/{nombre}", methods=["POST"], name=f"activos_{nombre}")


_act_ruta("get_opciones_activo")
_act_ruta("list_activos", "clase", "disponible", "estado", "inventario", "ubicacion", "mantenimiento_desde",
          "mantenimiento_hasta", "search", "limit", "offset", defaults={"limit": 25, "offset": 0})
_act_ruta("get_activo", "activo_id")
_act_ruta("create_activo", "activo")
_act_ruta("update_activo", "activo_id", "cambios")
_act_ruta("change_estado_activo", "activo_id", "estado")
_act_ruta("delete_activo", "activo_id")
_act_ruta("list_concesiones_activo", "activo_id")
_act_ruta("ligar_activos_contrato", "contrato_id", "equipo_id", "activo_ids")
_act_ruta("analizar_foto_activo", "archivo")
_act_ruta("list_mantenimientos", "activo_id")
_act_ruta("save_mantenimiento", "mantenimiento", "mantenimiento_id")
_act_ruta("change_status_mantenimiento", "mantenimiento_id", "estatus", "comentario", "evidencias",
          defaults={"comentario": ""})
_act_ruta("delete_mantenimiento", "mantenimiento_id")


# ---------------------------------------------------------------------------
# Contratistas · Sanciones (R-07 y ME-05). Script puente: sanciones_sdk.py
# ---------------------------------------------------------------------------

def _san_ruta(nombre, *claves, defaults=None):
    defaults = defaults or {}

    async def handler(request: Request):
        p = _ocr_payload(request)
        response = await asyncio.to_thread(getattr(service, nombre), *[p.get(k, defaults.get(k)) for k in claves])
        return json({"data": response}, status=200)
    handler.__name__ = f"post_{nombre}"
    accesos_bp.add_route(handler, f"/sanciones/{nombre}", methods=["POST"], name=f"sanciones_{nombre}")


_san_ruta("get_opciones_sancion")
_san_ruta("list_sanciones", "empleado_id", "relacion_id", "sujeto_tipo", "estatus", "search", "limit", "offset",
          defaults={"limit": 25, "offset": 0})
_san_ruta("get_sancion", "sancion_id")
_san_ruta("save_sancion", "sancion", "sancion_id")
_san_ruta("comment_sancion", "sancion_id", "texto", "evidencias", defaults={"texto": ""})
_san_ruta("delete_sancion", "sancion_id")
_san_ruta("imprimir_acta", "sancion_id")


# ---------------------------------------------------------------------------
# Contratistas · Requerimientos (CF-01-B). Script puente: configuracion_sdk.py
# ---------------------------------------------------------------------------

@accesos_bp.post("/configuracion/list_recursos")
async def post_list_recursos(request: Request):
    p = _ocr_payload(request)
    response = service.list_recursos(
        p.get("tipo"), categoria=p.get("categoria"), clase=p.get("clase"), estatus=p.get("estatus"),
        search=p.get("search"), limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_recurso")
async def post_get_recurso(request: Request):
    response = service.get_recurso(_ocr_payload(request).get("recurso_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/save_recurso")
async def post_save_recurso(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_recurso, p.get("recurso"), p.get("recurso_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_aplicacion_recurso")
async def post_get_aplicacion_recurso(request: Request):
    response = service.get_aplicacion_recurso(_ocr_payload(request).get("recurso_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/list_requerimientos")
async def post_list_requerimientos(request: Request):
    p = _ocr_payload(request)
    response = service.list_requerimientos(
        tipo=p.get("tipo"), ambito=p.get("ambito"), estatus=p.get("estatus"), search=p.get("search"),
        limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_requerimiento")
async def post_get_requerimiento(request: Request):
    response = service.get_requerimiento(_ocr_payload(request).get("requerimiento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/save_requerimiento")
async def post_save_requerimiento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_requerimiento, p.get("requerimiento"), p.get("requerimiento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_aplicacion_requerimiento")
async def post_get_aplicacion_requerimiento(request: Request):
    response = service.get_aplicacion_requerimiento(_ocr_payload(request).get("requerimiento_id"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Documentos (F0-11 lectura con IA). Script puente: documentos_sdk.py
# ---------------------------------------------------------------------------

@accesos_bp.post("/documentos/list_documentos")
async def post_list_documentos(request: Request):
    p = _ocr_payload(request)
    response = service.list_documentos(
        dueno_tipo=p.get("dueno_tipo"), empresa_id=p.get("empresa_id"), empleado_id=p.get("empleado_id"),
        contrato_id=p.get("contrato_id"), requerimiento_id=p.get("requerimiento_id"), estatus=p.get("estatus"),
        search=p.get("search"), limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/get_documento")
async def post_get_documento(request: Request):
    response = service.get_documento(_ocr_payload(request).get("documento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/upload_documento")
async def post_upload_documento(request: Request):
    response = await asyncio.to_thread(service.upload_documento, _ocr_payload(request).get("documento"))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/review_documento")
async def post_review_documento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.review_documento, p.get("documento_id"), p.get("decision"), p.get("motivo", ""))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/update_compartido_documento")
async def post_update_compartido_documento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.update_compartido_documento, p.get("documento_id"), p.get("compartido_con"))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/delete_documento")
async def post_delete_documento(request: Request):
    response = await asyncio.to_thread(service.delete_documento, _ocr_payload(request).get("documento_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/comment_documento")
async def post_comment_documento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.comment_documento, p.get("documento_id"), p.get("texto", ""))
    return json({"data": response}, status=200)


@accesos_bp.post("/documentos/analizar_documento")
async def post_analizar_documento(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.analizar_documento, p.get("archivo"), p.get("requerimiento_id"), p.get("propietario_id"),
        p.get("model"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Registro (RG-01). Script puente PÚBLICO: registro_sdk.py
# (corre con el API key de la cuenta del account_id de la página, sin sesión).
# ---------------------------------------------------------------------------

@accesos_bp.post("/registro/registrar_empresa")
async def post_registrar_empresa(request: Request):
    response = await asyncio.to_thread(service.registrar_empresa, _ocr_payload(request).get("registro"))
    return json({"data": response}, status=200)


@accesos_bp.post("/registro/leer_documento_registro")
async def post_leer_documento_registro(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.leer_documento_registro, p.get("archivo"), p.get("tipo"), p.get("rfc"))
    return json({"data": response}, status=200)

print('fin de rutas...')

# ---------------------------------------------------------------------------
# Contratistas · Empleados (ME-03-B). Script puente: empleados_sdk.py
# ---------------------------------------------------------------------------
@accesos_bp.post("/empleados/list_empleados")
async def post_list_empleados(request: Request):
    p = _ocr_payload(request)
    response = service.list_empleados(
        empresa_id=p.get("empresa_id"), estatus=p.get("estatus"), usuario=p.get("usuario"),
        cumplimiento=p.get("cumplimiento"), perfil_id=p.get("perfil_id"), contrato_id=p.get("contrato_id"),
        search=p.get("search"), limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/get_empleado")
async def post_get_empleado(request: Request):
    response = service.get_empleado(_ocr_payload(request).get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/create_empleado")
async def post_create_empleado(request: Request):
    response = await asyncio.to_thread(service.create_empleado, _ocr_payload(request).get("empleado"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/update_empleado")
async def post_update_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.update_empleado, p.get("empleado_id"), p.get("empleado"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/change_status_empleado")
async def post_change_status_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.change_status_empleado, p.get("empleado_id"), p.get("estatus"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/analizar_documentos_empleado")
async def post_analizar_documentos_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.analizar_documentos_empleado, p.get("archivos"), p.get("model"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/validar_carga_empleados")
async def post_validar_carga_empleados(request: Request):
    response = await asyncio.to_thread(service.validar_carga_empleados, _ocr_payload(request).get("archivo"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/cargar_empleados")
async def post_cargar_empleados(request: Request):
    response = await asyncio.to_thread(service.cargar_empleados, _ocr_payload(request).get("archivo"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/list_documentos_empleado")
async def post_list_documentos_empleado(request: Request):
    p = _ocr_payload(request)
    response = service.list_documentos_empleado(
        p.get("empleado_id"), estatus=p.get("estatus"), origen=p.get("origen"), search=p.get("search"),
        limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/get_qr_empleado")
async def post_get_qr_empleado(request: Request):
    response = service.get_qr_empleado(_ocr_payload(request).get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/notificar_empleados")
async def post_notificar_empleados(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.notificar_empleados, p.get("empleado_ids"), p.get("tipo") or "documentos")
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/buscar_qr_caseta")
async def post_buscar_qr_caseta(request: Request):
    response = await asyncio.to_thread(service.buscar_qr_caseta, _ocr_payload(request).get("qr_code"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/acceso_empleado")
async def post_acceso_empleado(request: Request):
    p = _ocr_payload(request)
    # Por form-data el booleano llega como texto.
    autorizar = str(p.get("autorizar") or "").strip().lower() in ("1", "true", "si", "sí")
    response = await asyncio.to_thread(service.acceso_empleado, p.get("qr_code"), p.get("location"), p.get("area"),
                                       autorizar, p.get("motivo_autorizacion") or "")
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/salida_empleado")
async def post_salida_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.salida_empleado, p.get("qr_code"), p.get("location"), p.get("area"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/vetar_empleado")
async def post_vetar_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.vetar_empleado, p.get("empleado_id"), p.get("motivo"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/levantar_veto_empleado")
async def post_levantar_veto_empleado(request: Request):
    response = await asyncio.to_thread(service.levantar_veto_empleado, _ocr_payload(request).get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/update_preferencias_empleado")
async def post_update_preferencias_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.update_preferencias_empleado, p.get("empleado_id"),
                                       p.get("preferencias"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/restaurar_password_empleado")
async def post_restaurar_password_empleado(request: Request):
    response = await asyncio.to_thread(service.restaurar_password_empleado,
                                       _ocr_payload(request).get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/get_centros_empleado")
async def post_get_centros_empleado(request: Request):
    response = await asyncio.to_thread(service.get_centros_empleado, _ocr_payload(request).get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/update_centros_empleado")
async def post_update_centros_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.update_centros_empleado, p.get("empleado_id"), p.get("centros"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/list_nomina_empleado")
async def post_list_nomina_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.list_nomina_empleado, p.get("empleado_id"),
                                       p.get("limit", 25), p.get("offset", 0))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Mi Empresa (ME-01-B). Script puente: empresa_sdk.py
# ---------------------------------------------------------------------------
@accesos_bp.post("/empresa/get_mi_empresa")
async def post_get_mi_empresa(request: Request):
    response = service.get_mi_empresa()
    return json({"data": response}, status=200)


@accesos_bp.post("/empresa/get_empresa")
async def post_get_empresa(request: Request):
    response = service.get_empresa(_ocr_payload(request).get("empresa_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empresa/update_mi_empresa")
async def post_update_mi_empresa(request: Request):
    response = await asyncio.to_thread(service.update_mi_empresa, _ocr_payload(request).get("empresa"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empresa/save_contacto")
async def post_save_contacto(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_contacto, p.get("contacto"), p.get("indice"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empresa/delete_contacto")
async def post_delete_contacto(request: Request):
    response = await asyncio.to_thread(service.delete_contacto, _ocr_payload(request).get("indice"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/list_contratos_empleado")
async def post_list_contratos_empleado(request: Request):
    p = _ocr_payload(request)
    response = service.list_contratos_empleado(
        p.get("empleado_id"), estatus=p.get("estatus"), search=p.get("search"),
        limit=p.get("limit", 25), offset=p.get("offset", 0))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/list_contratos_para_ligar")
async def post_list_contratos_para_ligar(request: Request):
    p = _ocr_payload(request)
    response = service.list_contratos_para_ligar(
        p.get("empleado_id"), cliente_id=p.get("cliente_id"), perfil_id=p.get("perfil_id"), search=p.get("search"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/ligar_contrato_empleado")
async def post_ligar_contrato_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.ligar_contrato_empleado, p.get("empleado_id"),
                                       p.get("contrato_id"), p.get("perfiles"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/editar_perfiles_contrato_empleado")
async def post_editar_perfiles_contrato_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.editar_perfiles_contrato_empleado, p.get("empleado_id"),
                                       p.get("contrato_id"), p.get("perfiles"))
    return json({"data": response}, status=200)


@accesos_bp.post("/empleados/remover_contrato_empleado")
async def post_remover_contrato_empleado(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.remover_contrato_empleado, p.get("empleado_id"),
                                       p.get("contrato_id"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · umbral de la IA para aprobar documentos (2612-1867). Script puente: configuracion_sdk.py
# ---------------------------------------------------------------------------
@accesos_bp.post("/configuracion/get_umbral_ia")
async def post_get_umbral_ia(request: Request):
    response = await asyncio.to_thread(service.get_umbral_ia)
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_contadores_ia")
async def post_get_contadores_ia(request: Request):
    response = await asyncio.to_thread(service.get_contadores_ia)
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/save_revision_ia")
async def post_save_revision_ia(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(
        service.save_revision_ia, p.get("requerimiento_id"), p.get("criterios"), p.get("prompt_ia"))
    return json({"data": response}, status=200)


PRUEBA_IA_SEGUNDOS = 55


@accesos_bp.post("/configuracion/probar_revision_ia")
async def post_probar_revision_ia(request: Request):
    p = _ocr_payload(request)
    try:
        # Antes de los 60 s de RESPONSE_TIMEOUT (app/main.py), que contesta un error genérico.
        # La lectura sigue en su hilo, pero no escribe nada.
        response = await asyncio.wait_for(asyncio.to_thread(
            service.probar_revision_ia, p.get("archivo"), p.get("criterios"), p.get("prompt_ia"),
            p.get("requerimiento_id"), p.get("nombre"), p.get("ambito")), PRUEBA_IA_SEGUNDOS)
    except asyncio.TimeoutError:
        service._doc_error("La IA tardó demasiado en leer este documento. Intenta de nuevo o prueba con un archivo "
                           "más ligero o con menos páginas.", 504)
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_vigencia_qr")
async def post_get_vigencia_qr(request: Request):
    response = await asyncio.to_thread(service.get_vigencia_qr)
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/set_vigencia_qr")
async def post_set_vigencia_qr(request: Request):
    response = await asyncio.to_thread(service.set_vigencia_qr, _ocr_payload(request).get("horas"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/set_umbral_ia")
async def post_set_umbral_ia(request: Request):
    response = await asyncio.to_thread(service.set_umbral_ia, _ocr_payload(request).get("umbral"))
    return json({"data": response}, status=200)


# ---------------------------------------------------------------------------
# Contratistas · Sesiones (CF-03-B). Script puente: configuracion_sdk.py
# ---------------------------------------------------------------------------
@accesos_bp.post("/configuracion/list_sesiones")
async def post_list_sesiones(request: Request):
    p = _ocr_payload(request)
    response = service.list_sesiones(
        tipo=p.get("tipo"), modalidad=p.get("modalidad"), estatus=p.get("estatus"), desde=p.get("desde"),
        hasta=p.get("hasta"), search=p.get("search"), limit=p.get("limit", 25), offset=p.get("offset", 0),
        empleado_id=p.get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_sesion")
async def post_get_sesion(request: Request):
    response = service.get_sesion(_ocr_payload(request).get("sesion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/save_sesion")
async def post_save_sesion(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.save_sesion, p.get("sesion"), p.get("sesion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/cancel_sesion")
async def post_cancel_sesion(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.cancel_sesion, p.get("sesion_id"), p.get("motivo", ""))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/get_participantes")
async def post_get_participantes(request: Request):
    response = service.get_participantes(_ocr_payload(request).get("sesion_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/inscribir_participantes")
async def post_inscribir_participantes(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.inscribir_participantes, p.get("sesion_id"), p.get("empleado_ids"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/quitar_participante")
async def post_quitar_participante(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.quitar_participante, p.get("sesion_id"), p.get("empleado_id"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/registrar_asistencia")
async def post_registrar_asistencia(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.registrar_asistencia, p.get("sesion_id"), p.get("asistencias"))
    return json({"data": response}, status=200)


@accesos_bp.post("/configuracion/calificar_participante")
async def post_calificar_participante(request: Request):
    p = _ocr_payload(request)
    response = await asyncio.to_thread(service.calificar_participante, p.get("sesion_id"), p.get("empleado_id"),
                                       p.get("calificaciones"))
    return json({"data": response}, status=200)


# ============================================
# Reconocimiento facial para check-in en caseta (POC, ver face_checkin.py)
# ============================================
from lkf_addons.accesos import face_checkin


async def _face_call(keys, fn, *args):
    """keys: basta una de las keys de menú para usar el endpoint (face_checkin.requiere_key)."""
    try:
        await asyncio.to_thread(face_checkin.requiere_key, service, *keys)
        return json({"data": await asyncio.to_thread(fn, service, *args)}, status=200)
    except face_checkin.FaceError as e:
        return json({"error": str(e), "msg": [str(e)]}, status=e.status)


@accesos_bp.post("/face/enroll")
async def post_face_enroll(request: Request):
    p = _ocr_payload(request)
    return await _face_call((face_checkin.KEY_REGISTRO,), face_checkin.enroll, p.get("image_b64"), p.get("employee_id"),
                            p.get("reset") in (True, "true", "1", 1), p.get("consent") in (True, "true", "1", 1))


@accesos_bp.post("/face/identify")
async def post_face_identify(request: Request):
    p = _ocr_payload(request)
    return await _face_call((face_checkin.KEY_KIOSKO,), face_checkin.identify, p.get("image_b64"), p.get("location"), p.get("area"))


@accesos_bp.post("/face/turno")
async def post_face_turno(request: Request):
    p = _ocr_payload(request)
    return await _face_call((face_checkin.KEY_KIOSKO,), face_checkin.registrar_turno, p.get("token"), p.get("location"), p.get("area"),
                            p.get("roles"))


@accesos_bp.post("/face/detect")
async def post_face_detect(request: Request):
    p = _ocr_payload(request)
    return await _face_call((face_checkin.KEY_KIOSKO,), face_checkin.detect, p.get("image_b64"))


@accesos_bp.post("/face/enrolled")
async def post_face_enrolled(request: Request):
    return await _face_call((face_checkin.KEY_REGISTRO,), face_checkin.enrolled)


@accesos_bp.post("/face/forget")
async def post_face_forget(request: Request):
    p = _ocr_payload(request)
    return await _face_call((face_checkin.KEY_REGISTRO,), face_checkin.forget, p.get("employee_id"))


@accesos_bp.post("/face/employees")
async def post_face_employees(request: Request):
    return await _face_call((face_checkin.KEY_REGISTRO,), face_checkin.employees)

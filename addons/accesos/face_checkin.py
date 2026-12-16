"""Reconocimiento facial para check-in en caseta (POC).

Sanic guarda las huellas de la cuenta (colección `face_prints` de la base de
la cuenta) y le pide el cálculo a lkf-face, que no guarda nada:

    kiosko (front) -> face_checkin_sdk.py -> /accesos/face/* -> lkf-face

El registro lo hace un usuario de kiosko o administrador (ej. kiosko.monterrey)
a nombre de un empleado de la forma Empleados; la huella queda ligada al
registro del empleado (`employee_id`) y a su usuario si tiene.

Turno: al reconocer a alguien, `identify` solo da un token de un uso; con él,
`registrar_turno` le inicia turno en la caseta del kiosko o, si ya lo tiene
abierto ahí, se lo cierra. Van separados para que el kiosko muestre "registrando
tu turno" mientras corre (tarda más que la identificación). Corre do_checkin/do_checkout
sin cambios, con el empleado como usuario de la petición; lo escrito sale con la
sesión del kiosko y lleva la marca `properties.kiosko_facial` (ver
service.owner_match).

Permisos por key de menú (la del usuario de la sesión, en CONFIGURACION_MENUS):
`kiosko_facial` reconoce y mueve turnos; `kiosko_facial_registro` da de alta,
lista y borra rostros. Sin la key, 403. Además el script de cada lado solo se
comparte a quien tiene su key (key_permits de base). La caseta que manda el
kiosko tiene que ser una de las suyas.
"""
import base64
import io
import json
import os
import secrets
import time
from datetime import datetime, timezone

import requests
from bson import ObjectId
from linkaform_api.request_context import get_current_jwt_raw, set_current_user

from .service import KIOSKO_MARCA

FACE_URL = os.getenv('FACE_SERVICE_URL', 'http://lkf-face:8020')
FACE_TIMEOUT = float(os.getenv('FACE_SERVICE_TIMEOUT', '10'))
THRESHOLD = float(os.getenv('FACE_THRESHOLD', '0.363'))
MAX_VECTORS = 5          # capturas que se guardan por persona
TURNO_COOLDOWN_S = 300   # tras iniciar/cerrar turno, la misma persona se ignora 5 min
ERROR_COOLDOWN_S = 20    # tras un error, para no repetirlo en cada cuadro
KEY_KIOSKO = 'kiosko_facial'
KEY_REGISTRO = 'kiosko_facial_registro'
KEYS_TTL_S = 60          # cache de las keys de menú por usuario (detect corre cada ~0.4 s)
TOKEN_TTL_S = 90         # vida del token entre identify y registrar_turno (incluye elegir roles)
MIN_FACE_RATIO = 0.12    # ancho de la cara / ancho de la imagen para registrar

# Token y tolerancia van en el documento de la huella (face_prints) y no en memoria:
# Sanic corre varios workers y cada petición puede caer en uno distinto.
#   turno_next: epoch a partir del cual se puede volver a mover el turno.


class FaceError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _face(path, body):
    try:
        r = requests.post(f'{FACE_URL}/{path}', json=body, timeout=FACE_TIMEOUT)
    except requests.RequestException as e:
        raise FaceError(f'lkf-face no responde: {e.__class__.__name__}', 503)
    data = r.json()
    if r.status_code >= 400:
        raise FaceError(data.get('error', 'Error en lkf-face'), r.status_code)
    return data


def _coll(service):
    return service.cr.database['face_prints']


def _unlist(v):
    while isinstance(v, list):
        v = v[0] if v else None
    return v


def _texto(value, msg):
    """Parámetro que va a un filtro de Mongo: solo texto (un dict como {"$ne": null} cambiaría el filtro)."""
    if not isinstance(value, str) or not value:
        raise FaceError(msg)
    return value


def _session_user(service):
    user_id = service.user.get('user_id')
    if not user_id:
        raise FaceError('Sin usuario en la sesión', 401)
    return int(user_id)


_keys_cache = {}


def _menu_keys(service, user_id):
    """Keys de menú del usuario (último registro de CONFIGURACION_MENUS)."""
    now = time.time()
    hit = _keys_cache.get((service.account_id, user_id))
    if hit and hit[1] > now:
        return hit[0]
    mf = service.menu_form_fields
    rec = service.cr.find_one(
        {'form_id': service.MENUS_FORM, 'deleted_at': {'$exists': False},
         f"answers.{service.USUARIOS_OBJ_ID}.{mf['usuario_id']}": user_id},
        {f"answers.{mf['elementos']}": 1}, sort=[('_id', -1)])
    keys = set()
    for el in ((rec or {}).get('answers', {}).get(mf['elementos']) or []):
        k = _unlist((el.get(service.MENUS_CATALOG_OBJ_ID) or {}).get(mf['key']))
        if k:
            keys.add(k)
    _keys_cache[(service.account_id, user_id)] = (keys, now + KEYS_TTL_S)
    return keys


def requiere_key(service, *keys):
    """403 si el usuario de la sesión no tiene ninguna de `keys`."""
    if not _menu_keys(service, _session_user(service)) & set(keys):
        raise FaceError('No tienes permiso para el kiosko facial', 403)


def _tiene_caseta(service, location, area, user_id=None):
    """¿La caseta está en Configuración de áreas y empleados del usuario? Sin user_id, el de la sesión."""
    kw = {'user_id': user_id} if user_id else {}
    default, casetas = service.Employee.get_user_booth(search_default=False, **kw)
    return any(c.get('location') == location and c.get('area') == area
               for c in [default or {}] + list(casetas or []))


def _validar_caseta(service, location, area):
    """La caseta que manda el kiosko tiene que ser una de las del usuario kiosko."""
    if not _tiene_caseta(service, location, area):
        raise FaceError('Esta caseta no está asignada al usuario del kiosko', 403)


def _employees(service, employee_id=None):
    """Empleados activos de la cuenta: id, nombre, usuario, puesto, foto."""
    E = service.Employee
    ef = E.employee_fields
    match = {'deleted_at': {'$exists': False}, 'form_id': E.EMPLEADOS}
    match.update(E._get_match_q(ef['estatus_dentro_empresa'], 'activo'))
    if employee_id:
        try:
            match['_id'] = ObjectId(employee_id)
        except Exception:
            raise FaceError('Empleado inválido')
    rows = service.cr.aggregate([
        {'$match': match},
        {'$project': {
            'name': f"$answers.{ef['worker_name']}",
            'user_id': f"$answers.{E.USUARIOS_OBJ_ID}.{ef['user_id_id']}",
            'position': f"$answers.{ef['worker_position']}",
            'pic': f"$answers.{ef['picture']}",
        }},
        {'$sort': {'name': 1}},
    ])
    out = []
    for r in rows:
        pic = _unlist(r.get('pic'))
        position = _unlist(r.get('position'))
        user_id = _unlist(r.get('user_id'))
        out.append({
            'employee_id': str(r['_id']),
            'name': _unlist(r.get('name')) or '(sin nombre)',
            'user_id': int(user_id) if isinstance(user_id, (int, float)) or (isinstance(user_id, str) and user_id.isdigit()) else None,
            'position': position if isinstance(position, str) else None,
            'pic_url': pic.get('file_url') if isinstance(pic, dict) else None,
        })
    return out


def employees(service):
    """Empleados activos con su estado de registro facial."""
    prints = {d['employee_id']: d for d in _coll(service).find(
        {'employee_id': {'$exists': True}}, {'employee_id': 1, 'vectors': 1, 'updated_at': 1})}
    out = []
    for e in _employees(service):
        p = prints.get(e['employee_id'])
        e['captures'] = len(p.get('vectors') or []) if p else 0
        e['enrolled_at'] = p['updated_at'].isoformat(timespec='seconds') if p and p.get('updated_at') else None
        out.append(e)
    return {'employees': out, 'max_vectors': MAX_VECTORS}


def enroll(service, image_b64, employee_id, reset=False, consent=False):
    """Agrega una captura al empleado. reset=True empieza el registro desde cero."""
    employee_id = _texto(employee_id, 'Elige a quién vas a registrar')
    if reset and not consent:
        raise FaceError('Falta confirmar el consentimiento del empleado')
    found = _employees(service, employee_id)
    if not found:
        raise FaceError('El empleado no existe o no está activo', 404)
    emp = found[0]
    res = _face('embed', {'image_b64': image_b64})
    if res.get('faces', 0) == 0:
        raise FaceError('No se detectó una cara')
    if res.get('faces') > 1:
        raise FaceError('Hay más de una cara en cuadro')
    if res.get('face_ratio', 0) < MIN_FACE_RATIO:
        raise FaceError('Acércate a la cámara')
    coll = _coll(service)
    now = datetime.now(timezone.utc)
    doc = None if reset else coll.find_one({'employee_id': emp['employee_id']})
    vectors = ((doc or {}).get('vectors') or []) + [res['embedding']]
    vectors = vectors[-MAX_VECTORS:]
    update = {'$set': {'employee_id': emp['employee_id'], 'user_id': emp['user_id'], 'name': emp['name'],
                       'account_id': service.user.get('parent_id'), 'vectors': vectors, 'updated_at': now,
                       'enrolled_by': _session_user(service)},
              '$setOnInsert': {'created_at': now}}
    if reset:
        update['$set']['consent_at'] = now
        # Registros de la primera versión de la POC, ligados solo al usuario.
        if emp['user_id']:
            coll.delete_many({'user_id': emp['user_id'], 'employee_id': {'$exists': False}})
    coll.update_one({'employee_id': emp['employee_id']}, update, upsert=True)
    return {'employee_id': emp['employee_id'], 'name': emp['name'], 'captures': len(vectors),
            'max_vectors': MAX_VECTORS, 'ms': res.get('ms')}


def forget(service, employee_id):
    employee_id = _texto(employee_id, 'Falta el empleado')
    return {'deleted': _coll(service).delete_many({'employee_id': employee_id}).deleted_count}


def enrolled(service):
    return [{'employee_id': d.get('employee_id'), 'name': d.get('name'), 'captures': len(d.get('vectors') or [])}
            for d in _coll(service).find({'employee_id': {'$exists': True}}, {'employee_id': 1, 'name': 1, 'vectors': 1})]


def detect(service, image_b64):
    """Solo dice si hay cara y qué tan cerca está. El kiosko lo usa durante la
    cuenta regresiva; no identifica ni hace check-in."""
    res = _face('embed', {'image_b64': image_b64})
    return {'faces': res.get('faces', 0), 'face_ratio': res.get('face_ratio'), 'box_rel': res.get('box_rel'),
            'close_enough': res.get('face_ratio', 0) >= MIN_FACE_RATIO, 'ms': res.get('ms')}


def _error_msg(e):
    """Texto de un LKFException (llega como JSON en el mensaje) o de cualquier error."""
    try:
        data = json.loads(str(e))
        return _unlist(data.get('exception', {}).get('msg')) or str(e)
    except (ValueError, AttributeError):
        return str(e)


def _ok(res):
    res = _unlist(res) if isinstance(res, list) else res
    return isinstance(res, dict) and res.get('status_code') in (200, 201, 202)


def _as_employee(service, user_id, marca, fn):
    """
    Corre `fn` con el empleado como usuario de la petición, para que do_checkin /
    do_checkout hagan sus validaciones como si él lo hiciera. El JWT sigue siendo el
    del kiosko (es quien escribe) y lo que se crea lleva la marca del kiosko.
    """
    kiosko = dict(service.user)
    raw_jwt = get_current_jwt_raw()
    u = service.lkf_api.get_user_by_id(user_id) or {}
    empleado = dict(kiosko)
    empleado.update({
        'user_id': user_id, 'id': user_id,
        'email': u.get('email', ''), 'username': u.get('username') or u.get('email', ''),
        'name': u.get('name') or marca.get('name', ''), 'first_name': u.get('first_name', ''),
    })
    if u.get('timezone'):
        empleado['timezone'] = u['timezone']
    marca = dict(marca, email=u.get('email', ''))
    token = KIOSKO_MARCA.set(marca)
    try:
        set_current_user(empleado, raw_jwt)
        return fn()
    finally:
        set_current_user(kiosko, raw_jwt)
        KIOSKO_MARCA.reset(token)


def _turno_abierto(service, user_id):
    """
    Turno de caseta abierto donde `user_id` sigue dentro: {'_id', 'location', 'area'} o None.
    No usa get_employee_checkin_status: esa solo busca el id en user_id_jefes y las formas
    que lo guardan en id_usuario (como lo escribe legacy, p. ej. josepato) no salen.
    """
    gg = service.checkin_fields['guard_group']
    ap = service.Employee.CONF_AREA_EMPLEADOS_AP_CAT_OBJ_ID
    cat = service.Employee.CONF_AREA_EMPLEADOS_CAT_OBJ_ID
    query = {
        'deleted_at': {'$exists': False},
        'form_id': service.CHECKIN_CASETAS,
        f"answers.{service.checkin_fields['checkin_type']}": 'abierta',
        '$or': [{f"answers.{gg}.{ap}.{key}": user_id}
                for key in (service.f['user_id_jefes'], service.mf['id_usuario'])],
    }
    for rec in service.cr.find(query, {'answers': 1}).sort('created_at', -1):
        answers = rec.get('answers', {})
        dentro = any(
            service.same_user_id(service.guard_user_id(g)) == user_id
            and not g.get(service.checkin_fields['checkout_date'])
            for g in answers.get(gg) or []
        )
        if dentro:
            caseta = answers.get(cat, {})
            return {'_id': str(rec['_id']), 'location': caseta.get(service.f['location']),
                    'area': caseta.get(service.f['area'])}
    return None


def _subir_foto(service, image_b64, field_key):
    """
    Sube el cuadro con el que el kiosko reconoció al empleado y lo regresa en el formato
    de campo imagen ([{file_name, file_url}]). Si falla, el turno sigue sin foto.
    """
    if not image_b64:
        return []
    try:
        if ',' in image_b64[:100]:  # data:image/jpeg;base64,...
            image_b64 = image_b64.split(',', 1)[1]
        name = f"kiosko_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
        up = service.lkf_api.post_upload_file(
            data={'form_id': service.CHECKIN_CASETAS, 'field_id': service.checkin_fields[field_key]},
            up_file={'File': (name, io.BytesIO(base64.b64decode(image_b64)), 'image/jpeg')})
        url = (up.get('data') or {}).get('file')
        return [{'file_name': name, 'file_url': url}] if url else []
    except Exception as e:
        print('[face_checkin] no se pudo subir la foto del turno:', e)
        return []


def _roles_de(service, user_id):
    """Roles configurados del empleado (Configuración de áreas y empleados); [] si falla."""
    try:
        return service.get_roles_usuario(user_id) or []
    except Exception as e:
        print('[face_checkin] no se pudieron leer los roles:', e)
        return []


def turno(service, doc, location, area, score, frame=None, roles=None):
    """Inicia el turno del empleado en esta caseta o, si ya lo tiene abierto aquí, lo cierra."""
    user_id = _unlist(doc.get('user_id'))
    if not user_id:
        return {'accion': 'error', 'msg': 'No tiene usuario en Clave10, no se puede registrar su turno.'}
    if not location or not area:
        return {'accion': 'error', 'msg': 'El kiosko no tiene caseta elegida.'}
    user_id = int(user_id)
    marca = {
        'user_id': user_id, 'name': doc.get('name', ''), 'employee_id': doc.get('employee_id'),
        'kiosk_user_id': _session_user(service), 'score': score,
        'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }
    estado = _turno_abierto(service, user_id) or {}
    try:
        if estado:
            en_loc, en_area = _unlist(estado.get('location')), _unlist(estado.get('area'))
            if (en_loc, en_area) != (location, area):
                return {'accion': 'otra_caseta',
                        'msg': f'Tienes turno abierto en {en_area} · {en_loc}. Ciérralo ahí.'}
            foto = _subir_foto(service, frame, 'fotografia_cierre_turno')
            res = _as_employee(service, user_id, marca, lambda: service.do_checkout(
                checkin_id=estado.get('_id'), location=location, area=area, fotografia=foto))
            accion = 'cierre'
        else:
            # Solo puede iniciar en una caseta que tenga asignada (cerrar sí, donde esté abierto).
            if not _tiene_caseta(service, location, area, user_id=user_id):
                return {'accion': 'otra_caseta',
                        'msg': f'No tienes asignada {area}. Inicia turno en una de tus casetas.'}
            # Solo los roles que el empleado tiene configurados (los manda el kiosko).
            if roles:
                permitidos = _roles_de(service, user_id)
                rechazados = [r for r in roles if not (isinstance(r, str) and r in permitidos)]
                if rechazados:
                    print(f'[face_checkin] roles rechazados para user_id {user_id}: {rechazados}')
                roles = [r for r in roles if r not in rechazados]
            foto = _subir_foto(service, frame, 'fotografia_inicio_turno')
            res = _as_employee(service, user_id, marca, lambda: service.do_checkin(
                location=location, area=area, employee_list=[], fotografia=foto, roles=roles or []))
            accion = 'inicio'
    except Exception as e:
        return {'accion': 'error', 'msg': _error_msg(e)}
    if not _ok(res):
        return {'accion': 'error', 'msg': 'No se pudo registrar el turno.', 'detalle': str(res)[:300]}
    return {'accion': accion}


def identify(service, image_b64, location=None, area=None):
    t0 = time.perf_counter()
    # POC: todos los registrados de la cuenta. Después: solo los asignados a la caseta.
    docs = {d['employee_id']: d for d in _coll(service).find(
        {'employee_id': {'$exists': True}}, {'employee_id': 1, 'name': 1, 'vectors': 1, 'turno_next': 1, 'user_id': 1})}
    candidates = [{'id': k, 'name': d.get('name'), 'vectors': d.get('vectors') or []} for k, d in docs.items()]
    if not candidates:
        raise FaceError('Nadie tiene rostro registrado en esta cuenta')
    res = _face('identify', {'image_b64': image_b64, 'candidates': candidates, 'threshold': THRESHOLD})
    out = {'faces': res.get('faces', 0), 'match': res.get('match'), 'best': res.get('best'),
           'threshold': THRESHOLD, 'face_ms': res.get('ms'), 'box_rel': res.get('box_rel'), 'turno': None}
    match = res.get('match')
    if match:
        now = time.time()
        next_at = docs.get(match['id'], {}).get('turno_next') or 0
        if now < next_at:
            out['turno'] = {'accion': 'espera', 'seconds_left': int(next_at - now)}
        else:
            token = secrets.token_urlsafe(16)
            _coll(service).update_one({'employee_id': match['id']}, {'$set': {
                'turno_token': token, 'turno_token_exp': now + TOKEN_TTL_S, 'turno_score': match.get('score'),
                'turno_kiosk': _session_user(service),  # solo este kiosko puede canjear el token
                # Cuadro del reconocimiento: queda como foto de inicio/cierre del turno.
                'turno_frame': image_b64}})
            out['turno'] = {'accion': 'pendiente', 'token': token,
                            **_prevista(service, docs[match['id']], location, area)}
    out['total_ms'] = round((time.perf_counter() - t0) * 1000, 1)
    return out


def _prevista(service, doc, location=None, area=None):
    """
    Qué le toca al empleado (iniciar o cerrar) y, si es iniciar, sus roles para que el
    kiosko se los ofrezca antes de registrar el turno. Si no se sabe, no se agrega nada
    y el kiosko registra directo, como antes.
    """
    user_id = _unlist(doc.get('user_id'))
    if not user_id:
        return {}
    try:
        abierto = _turno_abierto(service, int(user_id))
    except Exception as e:
        print('[face_checkin] no se pudo revisar el turno abierto:', e)
        return {}
    if abierto:
        return {'prevista': 'cierre'}
    # Si no tiene esta caseta, turno() va a contestar otra_caseta: no tiene caso pedir roles.
    try:
        if not _tiene_caseta(service, location, area, user_id=int(user_id)):
            return {'prevista': 'inicio'}
    except Exception as e:
        print('[face_checkin] no se pudo revisar la caseta del empleado:', e)
        return {'prevista': 'inicio'}
    return {'prevista': 'inicio', 'roles': _roles_de(service, int(user_id))}


def registrar_turno(service, token, location=None, area=None, roles=None):
    """Inicia o cierra el turno de quien `identify` reconoció (token de un uso)."""
    token = _texto(token, 'Falta el token de la identificación')
    _validar_caseta(service, location, area)
    now = time.time()
    coll = _coll(service)
    # Consumir el token y apartar la tolerancia en un solo paso: si dos peticiones
    # llegan juntas (otro worker, otro cuadro), solo una mueve el turno.
    doc = coll.find_one_and_update(
        {'turno_token': token, 'turno_token_exp': {'$gt': now}, 'turno_kiosk': _session_user(service),
         '$or': [{'turno_next': {'$exists': False}}, {'turno_next': {'$lte': now}}]},
        {'$unset': {'turno_token': '', 'turno_token_exp': '', 'turno_score': '', 'turno_frame': '', 'turno_kiosk': ''},
         '$set': {'turno_next': now + TURNO_COOLDOWN_S}})
    if not doc:
        otro = coll.find_one({'turno_token': token}, {'turno_next': 1})
        if otro and (otro.get('turno_next') or 0) > now:
            return {'turno': {'accion': 'espera', 'seconds_left': int(otro['turno_next'] - now)}}
        raise FaceError('La identificación expiró, vuelve a colocarte frente a la cámara', 409)
    if not isinstance(roles, list):
        roles = []
    res = turno(service, doc, location, area, doc.get('turno_score'), doc.get('turno_frame'), roles)
    if res['accion'] in ('error', 'otra_caseta'):
        coll.update_one({'_id': doc['_id']}, {'$set': {'turno_next': time.time() + ERROR_COOLDOWN_S}})
    return {'turno': res}

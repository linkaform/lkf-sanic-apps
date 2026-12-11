# -*- coding: utf-8 -*-
"""
Módulo Operaciones: backend de la pantalla Operaciones > Tareas del front clave10
(specs specs/operaciones/001-base-comun-y-tareas.md y 002-modelo-y-ciclo-de-vida.md).
Lo llama tareas_sdk.py.

Visibilidad (spec 002): una tarea la ven su creador (created_by_id del registro),
su responsable o ejecutor (Id de Usuario dentro del bloque Responsable, catálogo
empleados) y un supervisor de la ubicación de la tarea. Supervisor es quien tiene,
en Configuración de áreas y empleados, un rol marcado en "Roles supervisores" de
Configuración de Tareas, o un rol administrativo; sus ubicaciones son las que ese
mismo registro le asigna. Un tercero recibe 403. El usuario sale del JWT del request.

Ciclo de vida (spec 002): Asignada -> En progreso <-> En espera -> Completada, o Descartada
(solo el supervisor). Cada acción (iniciar, pausar, reanudar, completar, descartar, reasignar)
y cada alta o edición deja un evento en el grupo Comentarios, que hace de log. Toda escritura
trae el `updated_at` que quien escribe leyó; si la tarea cambió desde entonces se rechaza (409).

Identidad de escritura:
- El alta se hace con el JWT del usuario: así LinkaForm deja created_by_* = él.
- Los cambios (edición, estatus, comentarios) se hacen con el JWT de la cuenta
  (APIKEY_JWT_KEY), porque el responsable no necesariamente tiene permiso de
  editar un registro que creó otro. La autorización (creador, responsable o
  supervisor) ya la hizo este servicio antes de escribir.
"""
import calendar
import json
import re
import unicodedata
from datetime import datetime

import pytz
from bson import ObjectId
from bson.errors import InvalidId

from lkf_addons.base.app import Base


class Tareas(Base):

    # Ids de la forma Tareas (lkf_addons/addons/operaciones/model.py en addons),
    # en dict LOCAL para no pisar self.f, que es compartido por el singleton.
    fields = {
        'title':            '6b18d9afe7e806caa7850001',
        'description':      '6b18d9afc915486f61b00002',
        'due_date':         '6b18d9afb254e8ddfab30003',
        'priority':         '6b18d9af2724b3507e810004',
        'status':           '6b18d9af15d8551b2f900005',
        'closed_at':        '6b18d9af363b8f508ec20006',
        'photos':           '6b196b8a87b074864bc80011',
        'evidences':        '6b18d9af284497cc93300007',
        'comments':         '6b18d9afed84f9f65a100008',
        'comment_text':     '6b18d9af25406d6e91330009',
        'comment_photos':   '6b196b8ad8175d1a3d9f0012',
        'comment_files':    '6b196b8a531bc3e972230013',
        'comment_author':   '6b18d9af3571281c1d03000a',
        'comment_user_id':  '6b18dc67e82576bb397e000f',
        'comment_date':     '6b18d9af092c71d31d17000b',
        'comment_type':     '6b18d9af73bd644def9a000c',
        'origin_type':      '6b18d9af81af5529ee2c000d',
        'origin_id':        '6b18d9af53f3cd5715b2000e',
        # Spec 002: tipo, causa, tiempos, espera, descarte y eventos
        'type':                  '6b1b95c5a34ac746015a2b12',
        'root_cause':            '6b1b95c5a34ac746015a2b13',
        'taken_at':              '6b1b95c5a34ac746015a2b14',
        'paused_since':          '6b1b95c5a34ac746015a2b15',
        'paused_seconds':        '6b1b95c5a34ac746015a2b16',
        'wait_reason':           '6b1b95c5a34ac746015a2b17',
        'next_review':           '6b1b95c5a34ac746015a2b18',
        'discard_reason':        '6b1b95c5a34ac746015a2b19',
        'discard_justification': '6b1b95c5a34ac746015a2b1a',
        'closing_photos':        '6b1b95c5a34ac746015a2b1b',
        'comment_event':         '6b1b95c5a34ac746015a2b1c',
        'comment_detail':        '6b1b95c5a34ac746015a2b1d',
    }
    # Dentro del bloque Responsable (catálogo empleados).
    employee_fields = {
        'name':     '62c5ff407febce07043024dd',
        'user_id':  '638a9a99616398d2e392a9f5',
        'email':    '638a9a7767c332f5d459fc82',
        'username': '6759e4a7a9a6e13c7b26da33',
    }
    # Dentro del bloque Lugar (catálogo Áreas de las Ubicaciones, el mismo de
    # "Lugar del incidente" en Incidencias).
    place_fields = {
        'location': '663e5c57f5b8a7ce8211ed0b',
        'area':     '663e5d44f5b8a7ce8211ed0f',
    }
    # Dentro del bloque Especialidad (catálogo Especialidades de operaciones).
    specialty_fields = {
        'name':   '6b1b8c369fde6f79787f40c6',
        'status': '6b1b8c369fde6f79787f40c7',
    }
    # Form Configuración de Tareas: grupo Roles supervisores; el nombre del rol
    # es el campo Rol del catálogo Rol de base y Administrador (radio 'si' | 'no')
    # marca al rol como administrador.
    CONFIG_ROLES_GROUP = '6b1b8c369fde6f79787f40c8'
    ROL_FIELD = '6a46f2730fc4d03a90da2209'
    ADMIN_FIELD = '6b1b8c369fde6f79787f40c9'
    ADMIN_YES = 'si'
    # Form Configuración de Menús (base): usuario, elementos asignados y su key.
    menu_fields = {
        'user_id': '638a9a99616398d2e392a9f5',
        'items':   '69efaf4c4a59aa2591074f45',
        'key':     '69efb57c4a59aa2591074f4e',
    }
    # Key del menú Operaciones > Tareas: quien no la tiene no entra a Tareas, así
    # que no puede ser responsable (se le asignaría algo que no puede ver).
    MENU_KEY = 'operaciones'
    # Valor de "Utilizar Area en:" (form Áreas de las Ubicaciones) que marca las
    # áreas que ofrece Tareas.
    AREA_USE = 'tareas'

    STATUSES = [
        ('asignada', 'Asignada'),
        ('en_progreso', 'En progreso'),
        ('en_espera', 'En espera'),
        ('completada', 'Completada'),
        ('descartada', 'Descartada'),
    ]
    TYPES = [
        ('tarea', 'Tarea'),
        ('correctiva', 'Correctiva'),
        ('preventiva', 'Preventiva'),
    ]
    PRIORITIES = [
        ('baja', 'Baja'),
        ('media', 'Media'),
        ('alta', 'Alta'),
        ('critica', 'Crítica'),
    ]
    WAIT_REASONS = [
        ('capex', 'CAPEX'),
        ('compras', 'Compras'),
        ('refaccion', 'Refacción'),
        ('paro_planta', 'Paro de planta'),
        ('permiso_externo', 'Permiso externo'),
        ('otro', 'Otro'),
    ]
    DISCARD_REASONS = [
        ('riesgo_eliminado', 'Riesgo eliminado'),
        ('duplicada', 'Duplicada'),
        ('cambio_alcance', 'Cambio de alcance'),
        ('no_aplica', 'No aplica'),
    ]
    ORIGIN_TYPES = ('manual', 'ticket', 'orden_servicio', 'accion_correctiva')
    # Única tabla de transiciones válidas (spec 002). Desde En progreso, volver a
    # Asignada solo ocurre al reasignar a otro responsable.
    TRANSITIONS = {
        'asignada':    ['en_progreso', 'en_espera', 'descartada'],
        'en_progreso': ['en_espera', 'completada', 'descartada', 'asignada'],
        'en_espera':   ['en_progreso', 'descartada'],
        'completada':  [],
        'descartada':  [],
    }
    OPEN_STATUSES = ('asignada', 'en_progreso', 'en_espera')
    CLOSED_STATUSES = ('completada', 'descartada')
    # Desde qué estatus aplica cada acción del panel; TRANSITIONS dice a dónde lleva.
    ACTION_FROM = {
        'start':    ('asignada',),
        'pause':    ('asignada', 'en_progreso'),
        'resume':   ('en_espera',),
        'complete': ('en_progreso',),
        'discard':  ('asignada', 'en_progreso', 'en_espera'),
        'reassign': ('asignada', 'en_progreso', 'en_espera'),
    }
    # Acciones que solo hace un supervisor de la ubicación de la tarea.
    SUPERVISOR_ONLY = ('discard',)
    # Verbo de cada acción para los mensajes y estatus al que lleva. Reasignar no tiene
    # destino fijo: desde En progreso regresa a Asignada y en los demás conserva el estatus.
    ACTION_LABELS = {'start': 'iniciar', 'pause': 'pausar', 'resume': 'reanudar',
                     'complete': 'completar', 'discard': 'descartar', 'reassign': 'reasignar'}
    ACTION_TO = {'start': 'en_progreso', 'pause': 'en_espera', 'resume': 'en_progreso',
                 'complete': 'completada', 'discard': 'descartada'}
    # Campos que edita update_tarea, con su nombre en pantalla para el texto del evento `editada`.
    EDIT_LABELS = {'title': 'Título', 'description': 'Descripción', 'root_cause': 'Causa raíz',
                   'type': 'Tipo', 'priority': 'Prioridad', 'due_date': 'Fecha compromiso',
                   'location': 'Ubicación', 'area': 'Área', 'specialty': 'Especialidad',
                   'photos': 'Fotos', 'evidences': 'Evidencias'}
    COMMENT_USER = 'usuario'
    COMMENT_SYSTEM = 'sistema'
    PAGE_SIZE = 20
    MAX_PAGE_SIZE = 100
    OK_CODES = (200, 201, 202, 204)
    JWT_CUENTA = 'APIKEY_JWT_KEY'
    TZ_DEFAULT = 'America/Mexico_City'
    DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
    # Para comparar fechas guardadas como texto: con hora (como las guarda la 002) o,
    # por tolerancia, solo fecha.
    DATE_ONLY_RX = r'^\d{4}-\d{2}-\d{2}$'
    DATETIME_RX = r'^\d{4}-\d{2}-\d{2} '

    def __init__(self, settings, folio_solicitud=None, sys_argv=None, use_api=False, **kwargs):
        super().__init__(settings, sys_argv=sys_argv, use_api=use_api, **kwargs)
        # Employee: roles y ubicaciones del usuario (quién supervisa qué).
        # Location: áreas de una ubicación según la marca "Utilizar Area en:".
        self.load(module='Employee', **self.kwargs)
        self.load(module='Location', **self.kwargs)

    # ---- ids de la cuenta ----

    @property
    def tareas_form(self):
        return self.lkm.form_id('tareas', 'id')

    @property
    def config_form(self):
        return self.lkm.form_id('configuracion_de_tareas', 'id')

    @property
    def menus_form(self):
        return self.lkm.form_id('configuracion_menus', 'id')

    @property
    def empleados_cat(self):
        return self.lkm.catalog_id('empleados') or {}

    @property
    def emp_obj_id(self):
        return self.empleados_cat.get('obj_id')

    @property
    def areas_obj_id(self):
        return self.Location.AREAS_DE_LAS_UBICACIONES_CAT_OBJ_ID

    @property
    def specialties_cat(self):
        return self.lkm.catalog_id('especialidades') or {}

    @property
    def roles_obj_id(self):
        return (self.lkm.catalog_id('rol') or {}).get('obj_id')

    @property
    def menus_obj_id(self):
        return (self.lkm.catalog_id('elementos_menu') or {}).get('obj_id')

    # ---- helpers ----

    def _fail(self, msg, status_code=400):
        raise self.LKFException({'msg': msg, 'status_code': status_code})

    @staticmethod
    def _one(value):
        """ Los catalog-detail vienen como lista de un elemento. """
        if isinstance(value, list):
            value = value[0] if value else ''
        return '' if value is None else value

    @staticmethod
    def _norm(text):
        """ Para comparar nombres de rol: sin acentos, sin mayúsculas ni espacios de más. """
        return unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode().strip().lower()

    @staticmethod
    def _int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _json(value):
        """ El Detalle de un evento es un JSON guardado como texto. """
        if isinstance(value, (dict, list)):
            return value
        if not value or not isinstance(value, str):
            return None
        try:
            return json.loads(value)
        except ValueError:
            return None

    def _labels(self, pairs):
        return dict(pairs)

    def _caller_id(self):
        try:
            return int(self.user_id)
        except (TypeError, ValueError):
            self._fail('No se pudo identificar al usuario de la sesión.', 401)

    def _tz(self):
        name = (self.user or {}).get('timezone') or self.TZ_DEFAULT
        try:
            return pytz.timezone(name)
        except pytz.UnknownTimeZoneError:
            return pytz.timezone(self.TZ_DEFAULT)

    def _now(self):
        return datetime.now(self._tz())

    def _now_str(self):
        """ Ahora, en la zona del usuario, como se guardan los campos datetime del form. """
        return self._now().strftime('%Y-%m-%d %H:%M:%S')

    @staticmethod
    def _iso(value):
        if hasattr(value, 'isoformat'):
            return value.isoformat() + 'Z'
        return str(value) if value else None

    def _oid(self, record_id):
        try:
            return ObjectId(record_id)
        except (InvalidId, TypeError):
            self._fail('La tarea no es válida.')

    def _status(self, answers):
        """ Estatus de la tarea; Asignada si el registro no lo trae. """
        return (answers or {}).get(self.fields['status']) or 'asignada'

    @staticmethod
    def _ms(value):
        """ Milisegundos de un datetime (UTC) o de su texto ISO; Mongo guarda hasta milisegundos.
        None si no se entiende. """
        if not isinstance(value, datetime):
            try:
                value = datetime.fromisoformat(str(value).strip())
            except ValueError:
                return None
        if value.tzinfo:
            value = value.astimezone(pytz.utc).replace(tzinfo=None)
        return calendar.timegm(value.timetuple()) * 1000 + value.microsecond // 1000

    def _seconds_since(self, since, now=None):
        """ Segundos desde `since` (AAAA-MM-DD HH:MM:SS, en la zona del usuario) hasta ahora.
        0 si no hay fecha, no se entiende o es futura. """
        if not since:
            return 0
        try:
            start = self._tz().localize(datetime.strptime(str(since)[:19], '%Y-%m-%d %H:%M:%S'))
        except ValueError:
            return 0
        return max(int(((now or self._now()) - start).total_seconds()), 0)

    @staticmethod
    def _humanize(seconds):
        """ 90061 -> '1 d 1 h'; como mucho dos unidades. """
        days, rest = divmod(int(seconds), 86400)
        hours, rest = divmod(rest, 3600)
        minutes, secs = divmod(rest, 60)
        parts = [f'{n} {unit}' for n, unit in ((days, 'd'), (hours, 'h'), (minutes, 'min')) if n]
        return ' '.join(parts[:2]) or f'{secs} s'

    # ---- rutas de campos en Mongo ----

    def _executor_path(self):
        return f"answers.{self.emp_obj_id}.{self.employee_fields['user_id']}"

    def _loc_path(self):
        return f"answers.{self.areas_obj_id}.{self.place_fields['location']}"

    def _area_path(self):
        return f"answers.{self.areas_obj_id}.{self.place_fields['area']}"

    def _spec_path(self):
        return f"answers.{self.specialties_cat.get('obj_id')}.{self.specialty_fields['name']}"

    # ---- quién es quien llama: roles, supervisor y ubicaciones ----

    def _config_roles(self):
        """ Roles de Configuración de Tareas (el registro más reciente de la cuenta), sin acentos
        ni mayúsculas, como (supervisores, administradores). Todo renglón es un rol supervisor; los
        que traen Administrador = Sí son además administradores. Sin registro: ninguno. """
        form = self.config_form
        if not form:
            return set(), set()
        record = self.cr.find_one({'form_id': form, 'deleted_at': {'$exists': False}},
                                  {'answers': 1}, sort=[('_id', -1)])
        group = ((record or {}).get('answers') or {}).get(self.CONFIG_ROLES_GROUP) or []
        supervisors, admins = set(), set()
        for item in group:
            item = item if isinstance(item, dict) else {}
            block = item.get(self.roles_obj_id) or {}
            role = self._one(block.get(self.ROL_FIELD)) if isinstance(block, dict) else ''
            if not role:
                continue
            supervisors.add(self._norm(role))
            if self._norm(self._one(item.get(self.ADMIN_FIELD))) == self.ADMIN_YES:
                admins.add(self._norm(role))
        return supervisors, admins

    def _supervisor_roles(self):
        """ Roles que Configuración de Tareas marca como supervisor (los administradores incluidos). """
        return self._config_roles()[0]

    def _actor(self):
        """ Quien llama y qué supervisa. Se calcula una vez por petición.
        is_admin: tiene un rol que Configuración de Tareas marca como administrador.
        is_supervisor: tiene un rol de "Roles supervisores" (el administrador es uno).
        locations: sus ubicaciones en Configuración de áreas y empleados.
        scope: de cada ubicación, si puede escribir y en qué áreas (ver _scope); al administrador
        no le aplica el límite de áreas. Un supervisor ve las tareas de ese alcance y solo de ese. """
        uid = self._caller_id()
        permisos = self.Employee.get_ubicaciones_permitidas(
            user_id=uid, username=(self.user or {}).get('username'))
        roles = self.Employee.get_roles_usuario(uid)
        mine = {self._norm(r) for r in roles}
        supervisor_roles, admin_roles = self._config_roles()
        admin = bool(mine & admin_roles)
        # Los administradores son renglones de la misma lista (ver _config_roles): también supervisan.
        supervisor = bool(mine & supervisor_roles)
        return {'user_id': uid, 'roles': roles, 'is_admin': admin, 'is_supervisor': supervisor,
                'locations': sorted(permisos), 'scope': self._scope(permisos, all_areas=admin)}

    @staticmethod
    def _scope(permisos, all_areas=False):
        """ Alcance por ubicación, de lo que entrega get_ubicaciones_permitidas:
        {ubicación: {'write': bool, 'areas': None | [áreas]}}.
        write: falso si todos sus renglones de la ubicación son de solo lectura.
        areas: None = toda la ubicación (sin límite de áreas); una lista = solo esas.
        all_areas: el administrador no tiene límite de áreas (areas None en todas); el permiso
        de escritura sí le aplica.
        Lo que no se entienda se toma por lo más estricto: sin escritura y sin áreas. """
        scope = {}
        for location, permiso in (permisos or {}).items():
            permiso = permiso if isinstance(permiso, dict) else {}
            scope[location] = {
                'write': bool(permiso.get('escritura')),
                'areas': None if all_areas or permiso.get('sin_limite') else list(permiso.get('areas') or []),
            }
        return scope

    @staticmethod
    def _supervision(actor, location, area):
        """ Cómo supervisa quien llama un lugar: 'write' (la ve y actúa), 'read' (solo la ve) o
        None (no la supervisa). Con áreas limitadas solo entran esas áreas, y una tarea sin área
        solo entra en las ubicaciones sin límite de áreas. """
        if not actor['is_supervisor'] or not location:
            return None
        scope = actor['scope'].get(location)
        if scope is None or (scope['areas'] is not None and area not in scope['areas']):
            return None
        return 'write' if scope['write'] else 'read'

    def _relation(self, record, actor):
        """ En qué calidad ve quien llama esta tarea. Sin ninguna = no la ve.
        supervisor: la supervisa y puede actuar. viewer: la supervisa con permiso de solo lectura. """
        a = record.get('answers') or {}
        place = self._place(a)
        mode = self._supervision(actor, place['location'], place['area'])
        return {
            'creator': record.get('created_by_id') == actor['user_id'],
            'executor': self._responsible(a)['user_id'] == actor['user_id'],
            'supervisor': mode == 'write',
            'viewer': mode == 'read',
        }

    @staticmethod
    def _acts(rel):
        """ Quien llama puede cambiar la tarea: es su creador, su responsable o su supervisor con
        escritura. El supervisor de solo lectura (viewer) únicamente la ve. """
        return bool(rel['creator'] or rel['executor'] or rel['supervisor'])

    def _can(self, status, rel):
        """ Qué puede hacer quien llama con una tarea en ese estatus. Lo calcula el
        backend para que el front no repita las reglas de quién puede hacer qué:
        creador, responsable y supervisor de la ubicación hacen todo menos descartar,
        que es solo del supervisor, y quien solo la ve no hace nada. Una tarea cerrada
        no admite nada, salvo comentar. """
        acts = self._acts(rel)
        can = {action: acts and status in statuses
               and (rel['supervisor'] or action not in self.SUPERVISOR_ONLY)
               for action, statuses in self.ACTION_FROM.items()}
        can['edit'] = acts and status in self.OPEN_STATUSES
        can['comment'] = acts
        return can

    # ---- usuarios con acceso a Tareas ----

    def _users_with_key(self, key=None):
        """ user_id de quienes tienen la key de menú de Tareas. Mismo criterio que
        list_users_menu_items (addons, base): cuenta el registro más reciente de cada
        usuario en Configuración de Menús. """
        form = self.menus_form
        if not form:
            return set()
        key = key or self.MENU_KEY
        m = self.menu_fields
        rows = self.cr.aggregate([
            {'$match': {'form_id': form, 'deleted_at': {'$exists': False}}},
            {'$sort': {'_id': -1}},
            {'$group': {
                '_id': f"$answers.{self.USUARIOS_OBJ_ID}.{m['user_id']}",
                'keys': {'$first': f"$answers.{m['items']}.{self.menus_obj_id}.{m['key']}"},
            }},
        ])
        users = set()
        for row in rows:
            uid = self._int(self._one(row.get('_id')))
            if uid is not None and key in {str(self._one(k)) for k in row.get('keys') or []}:
                users.add(uid)
        return users

    # ---- responsables (catálogo empleados) ----

    def _may_use_account_jwt(self):
        """ Si se puede leer con la credencial de la cuenta en nombre de quien llama: tiene la
        key de Tareas o es administrador (un rol que Configuración de Tareas marca como tal). """
        uid = self._caller_id()
        if uid in self._users_with_key():
            return True
        roles = {self._norm(r) for r in self.Employee.get_roles_usuario(uid)}
        return bool(roles & self._config_roles()[1])

    def _catalog_rows(self, cat_id, limit):
        """ Filas de un catálogo, leídas con el JWT de la cuenta y no con el de quien llama:
        quien usa Tareas puede no tener compartidos Empleados y Especialidades (se comparten
        con la key `operaciones` cuando se aplican los permisos de su menú) y sin ellos el
        selector de responsables salía vacío. La credencial de la cuenta solo se presta a quien
        tiene la key o es administrador; quien no, lee con la suya y la plataforma decide qué ve.
        Solo se regresan los datos que Tareas ofrece: los empleados con la key y los nombres
        de las especialidades. """
        query = {'selector': {}, 'limit': limit}
        if self._may_use_account_jwt():
            rows = self.lkf_api.search_catalog(cat_id, query, jwt_settings_key=self.JWT_CUENTA)
        else:
            rows = self.lkf_api.search_catalog(cat_id, query)
        return rows if isinstance(rows, list) else []

    def _employees(self, only_key=False):
        """ Empleados del catálogo con Id de Usuario: solo ellos pueden ser
        responsables, porque la visibilidad se resuelve por usuario. Sin repetir
        usuario, ordenados por nombre. only_key deja solo a quienes tienen la key
        de Tareas. """
        cat_id = self.empleados_cat.get('id')
        if not cat_id:
            return []
        e = self.employee_fields
        keyed = self._users_with_key() if only_key else None
        data = self._catalog_rows(cat_id, 10000)
        users = {}
        for item in data:
            uid = self._int(self._one(item.get(e['user_id'])))
            if uid is None or uid in users or (keyed is not None and uid not in keyed):
                continue
            users[uid] = {
                'user_id': uid,
                'name': (item.get(e['name']) or '').strip(),
                'email': self._one(item.get(e['email'])),
                'username': self._one(item.get(e['username'])),
            }
        return sorted(users.values(), key=lambda u: u['name'].lower())

    def _employee(self, user_id, employees=None):
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return None
        for emp in employees if employees is not None else self._employees():
            if emp['user_id'] == user_id:
                return emp
        return None

    def _require_key(self, emp):
        """ Solo se asigna a quien puede entrar a Tareas: sin la key no vería la tarea. """
        if emp['user_id'] not in self._users_with_key():
            self._fail(f"{emp['name'] or 'El responsable'} no tiene acceso a Tareas: le falta la "
                       "opción de menú Operaciones > Tareas. Elige a otra persona o asígnasela.")

    def _valid_responsible(self, responsible, check_key=True):
        if responsible in (None, '', [], {}):
            self._fail('El responsable es obligatorio.')
        if isinstance(responsible, dict):
            responsible = responsible.get('user_id')
        emp = self._employee(responsible)
        if not emp:
            self._fail('El responsable no está en el catálogo de empleados con usuario.')
        if check_key:
            self._require_key(emp)
        return emp

    def _responsible_answer(self, emp):
        e = self.employee_fields
        return {self.emp_obj_id: {
            e['name']: emp['name'],
            e['user_id']: [emp['user_id']],
            e['email']: [emp['email']] if emp['email'] else [],
            e['username']: [emp['username']] if emp['username'] else [],
        }}

    def _caller_name(self):
        emp = self._employee(self._caller_id())
        if emp and emp['name']:
            return emp['name']
        u = self.user or {}
        return u.get('name') or u.get('first_name') or u.get('username') or u.get('email') or ''

    # ---- especialidades (catálogo del módulo) ----

    def _specialties(self, active_only=True):
        """ Nombres del catálogo Especialidades, ordenados. Las inactivas no se ofrecen
        al capturar, pero sí pueden estar en tareas viejas. """
        cat_id = self.specialties_cat.get('id')
        if not cat_id:
            return []
        s = self.specialty_fields
        rows = self._catalog_rows(cat_id, 1000)
        names = []
        for row in rows:
            name = str(self._one(row.get(s['name'])) or '').strip()
            status = self._one(row.get(s['status'])) or 'activa'
            if name and name not in names and (status == 'activa' or not active_only):
                names.append(name)
        return sorted(names, key=str.lower)

    # ---- lectura ----

    def _supervised_clauses(self, actor):
        """ Lo que le toca a un supervisor: las tareas de las ubicaciones sin límite de áreas y,
        de cada ubicación con áreas limitadas, solo las de esas áreas (una sin área no entra). """
        scope = actor['scope']
        whole = sorted(location for location, s in scope.items() if s['areas'] is None)
        clauses = [{self._loc_path(): {'$in': whole}}] if whole else []
        for location in sorted(scope):
            areas = scope[location]['areas']
            if areas:
                clauses.append({self._loc_path(): location, self._area_path(): {'$in': areas}})
        return clauses

    def _visible_match(self, actor):
        """ Tareas que ve quien llama: las que creó, las que tiene a su cargo y, si es
        supervisor, las de su alcance (ubicaciones y áreas, aunque sea de solo lectura). """
        clauses = [
            {'created_by_id': actor['user_id']},
            {self._executor_path(): actor['user_id']},
        ]
        if actor['is_supervisor']:
            clauses += self._supervised_clauses(actor)
        return {
            'form_id': self.tareas_form,
            'deleted_at': {'$exists': False},
            '$or': clauses,
        }

    def _is_overdue(self, status, due_date, now=None):
        """ Vencida: abierta y con fecha compromiso pasada. Si la fecha trae hora (como las
        guarda la 002) se compara contra la hora actual; si es solo fecha, vence al
        terminar ese día. """
        if not due_date or status not in self.OPEN_STATUSES:
            return False
        due = str(due_date)
        now = now or self._now_str()
        return due < now[:10] if len(due) <= 10 else due[:19] < now

    def _responsible(self, answers):
        e = self.employee_fields
        block = answers.get(self.emp_obj_id) or {}
        uid = self._one(block.get(e['user_id']))
        return {'user_id': int(uid) if str(uid).isdigit() else None,
                'name': self._one(block.get(e['name']))}

    def _place(self, answers):
        """ Lugar de la tarea: ubicación y área (bloque del catálogo Áreas de las Ubicaciones). """
        block = (answers or {}).get(self.areas_obj_id)
        block = block if isinstance(block, dict) else {}
        p = self.place_fields
        return {'location': self._one(block.get(p['location'])) or None,
                'area': self._one(block.get(p['area'])) or None}

    def _specialty(self, answers):
        block = (answers or {}).get(self.specialties_cat.get('obj_id'))
        block = block if isinstance(block, dict) else {}
        return self._one(block.get(self.specialty_fields['name'])) or None

    def _row(self, record, now=None):
        f = self.fields
        a = record.get('answers') or {}
        status = self._status(a)
        due = a.get(f['due_date']) or None
        place = self._place(a)
        return {
            'id': str(record['_id']),
            'folio': record.get('folio') or '',
            'title': a.get(f['title']) or '',
            'type': a.get(f['type']) or 'tarea',
            'status': status,
            'priority': a.get(f['priority']) or '',
            'responsible': self._responsible(a),
            'created_by': {'user_id': record.get('created_by_id'),
                           'name': record.get('created_by_name') or record.get('created_by_email') or ''},
            'location': place['location'],
            'area': place['area'],
            'specialty': self._specialty(a),
            'due_date': due,
            'overdue': self._is_overdue(status, due, now),
            # Cuándo se vuelve a revisar una tarea En espera.
            'next_review': (a.get(f['next_review']) or None) if status == 'en_espera' else None,
            'created_at': self._iso(record.get('created_at')),
        }

    @staticmethod
    def _files(value):
        """ Campos images/files: [{file_name, file_url}] -> [{name, url}]. """
        return [{'name': x.get('file_name') or '', 'url': x.get('file_url') or ''}
                for x in (value or []) if isinstance(x, dict) and x.get('file_url')]

    def _comments(self, answers):
        """ Renglones del grupo Comentarios, que también es el log de eventos: los de
        la 001 no traen Evento ni Detalle, y se muestran por su texto. """
        f = self.fields
        out = []
        for c in answers.get(f['comments']) or []:
            out.append({
                'text': c.get(f['comment_text']) or '',
                'photos': self._files(c.get(f['comment_photos'])),
                'files': self._files(c.get(f['comment_files'])),
                'author': c.get(f['comment_author']) or '',
                'user_id': c.get(f['comment_user_id']),
                'date': c.get(f['comment_date']) or '',
                'system': c.get(f['comment_type']) == self.COMMENT_SYSTEM,
                'event': c.get(f['comment_event']) or None,
                'detail': self._json(c.get(f['comment_detail'])),
            })
        return out

    def _detail(self, record, rel):
        f = self.fields
        a = record.get('answers') or {}
        row = self._row(record)
        comments = self._comments(a)
        row.update({
            'description': a.get(f['description']) or '',
            'root_cause': a.get(f['root_cause']) or '',
            'closed_at': a.get(f['closed_at']) or None,
            'taken_at': a.get(f['taken_at']) or None,
            'paused_since': a.get(f['paused_since']) or None,
            'paused_seconds': self._int(a.get(f['paused_seconds'])) or 0,
            # Motivo y próxima revisión de la última pausa: se conservan al reanudar.
            'wait_reason': a.get(f['wait_reason']) or None,
            'next_review': a.get(f['next_review']) or None,
            'discard_reason': a.get(f['discard_reason']) or None,
            'discard_justification': a.get(f['discard_justification']) or '',
            # Fotos (campo images) y evidencias (campo files: video, audio, documentos).
            'photos': self._files(a.get(f['photos'])),
            'closing_photos': self._files(a.get(f['closing_photos'])),
            'evidences': self._files(a.get(f['evidences'])),
            'comments': comments,
            # Historial: los renglones del sistema, con Evento los nuevos y por texto los de la 001.
            'events': [c for c in comments if c['system']],
            'origin_type': a.get(f['origin_type']) or 'manual',
            'origin_id': a.get(f['origin_id']) or None,
            'can': self._can(row['status'], rel),
            # Versión que quien escribe debe devolver tal cual en la siguiente escritura
            # (control optimista, ver _check_version).
            'updated_at': self._iso(record.get('updated_at')),
        })
        return row

    def _str_list(self, value):
        values = value if isinstance(value, list) else [value]
        return [str(v).strip() for v in values if v not in (None, '') and str(v).strip()]

    # ---- buscador (facets) ----
    # Mismo contrato que las otras secciones (useFacetSection en el front):
    # facets = [{key, values, exact}]. Varios valores de un facet = OR, facets
    # distintos = AND. exact=True compara contra el valor de la opción;
    # exact=False es "contiene" (sin distinguir mayúsculas).
    FACET_KEYS = ('status', 'priority', 'responsible', 'creator', 'overdue', 'folio', 'title', 'search',
                  'type', 'location', 'area', 'specialty')

    @staticmethod
    def _rx(values):
        return {'$regex': '|'.join(re.escape(v) for v in values), '$options': 'i'}

    def _option_values(self, options, values):
        """ Opciones (valor, etiqueta) cuyo valor o etiqueta contiene alguno de los textos. """
        low = [v.lower() for v in values]
        return [k for k, label in options
                if any(t in k.lower() or t in label.lower() for t in low)]

    def _facet_condition(self, key, values, exact, now):
        f = self.fields
        emp = f"answers.{self.emp_obj_id}"
        if key in ('status', 'priority', 'type'):
            options = {'status': self.STATUSES, 'priority': self.PRIORITIES, 'type': self.TYPES}[key]
            wanted = values if exact else self._option_values(options, values)
            return {f"answers.{f[key]}": {'$in': wanted}}
        if key in ('location', 'area', 'specialty'):
            path = {'location': self._loc_path, 'area': self._area_path, 'specialty': self._spec_path}[key]()
            return {path: {'$in': values} if exact else self._rx(values)}
        if key in ('responsible', 'creator'):
            if exact:
                ids = []
                for v in values:
                    try:
                        ids.append(int(v))
                    except (TypeError, ValueError):
                        pass
                path = 'created_by_id' if key == 'creator' else f"{emp}.{self.employee_fields['user_id']}"
                return {path: {'$in': ids}}
            if key == 'creator':
                return {'$or': [{'created_by_name': self._rx(values)}, {'created_by_email': self._rx(values)}]}
            return {f"{emp}.{self.employee_fields['name']}": self._rx(values)}
        if key == 'overdue':
            if not any(str(v).lower() in ('true', '1', 'vencidas', 'vencida') for v in values):
                return None
            due = f"answers.{f['due_date']}"
            # Mismo criterio que _is_overdue: solo fecha vence al terminar el día; con hora, al pasar la hora.
            return {f"answers.{f['status']}": {'$in': list(self.OPEN_STATUSES)},
                    '$or': [{due: {'$regex': self.DATE_ONLY_RX, '$lt': now[:10]}},
                            {due: {'$regex': self.DATETIME_RX, '$lt': now}}]}
        if key == 'folio':
            return {'folio': {'$in': values} if exact else self._rx(values)}
        if key == 'title':
            return {f"answers.{f['title']}": {'$in': values} if exact else self._rx(values)}
        if key == 'search':
            rx = self._rx(values)
            return {'$or': [{'folio': rx},
                            {f"answers.{f['title']}": rx},
                            {f"answers.{f['description']}": rx},
                            {f"{emp}.{self.employee_fields['name']}": rx}]}
        return None

    def _facets_conditions(self, facets, now):
        conditions = []
        for facet in facets or []:
            if not isinstance(facet, dict) or facet.get('key') not in self.FACET_KEYS:
                continue
            values = self._str_list(facet.get('values'))
            if not values:
                continue
            cond = self._facet_condition(facet['key'], values, bool(facet.get('exact')), now)
            if cond:
                conditions.append(cond)
        return conditions

    def _period_range(self, filterDate):
        """ Periodo del panel (today, this_week...) como fechas AAAA-MM-DD en la zona del usuario. """
        from datetime import timedelta
        now = self._now().date()
        if filterDate == 'today':
            return now, now
        if filterDate == 'yesterday':
            d = now - timedelta(days=1)
            return d, d
        if filterDate == 'this_week':
            start = now - timedelta(days=now.weekday())
            return start, start + timedelta(days=6)
        if filterDate == 'last_week':
            start = now - timedelta(days=now.weekday() + 7)
            return start, start + timedelta(days=6)
        if filterDate == 'last_fifteen_days':
            return now - timedelta(days=15), now
        if filterDate == 'this_month':
            start = now.replace(day=1)
            nxt = (start + timedelta(days=32)).replace(day=1)
            return start, nxt - timedelta(days=1)
        if filterDate == 'last_month':
            end = now.replace(day=1) - timedelta(days=1)
            return end.replace(day=1), end
        if filterDate == 'this_year':
            return now.replace(month=1, day=1), now.replace(month=12, day=31)
        return None, None

    def _date_condition(self, dateFrom='', dateTo='', filterDate=''):
        """ Fecha del panel sobre la Fecha compromiso (texto AAAA-MM-DD, con o sin hora).
        El día final cuenta completo: como el texto con hora es mayor que la fecha sola,
        el tope es el final de ese día. """
        if filterDate and filterDate not in ('range', 'all_records'):
            start, end = self._period_range(filterDate)
            dateFrom = start.isoformat() if start else ''
            dateTo = end.isoformat() if end else ''
        elif filterDate != 'range':
            dateFrom, dateTo = '', ''
        dateFrom, dateTo = (dateFrom or '')[:10], (dateTo or '')[:10]
        rng = {}
        if dateFrom:
            rng['$gte'] = dateFrom
        if dateTo:
            rng['$lte'] = f'{dateTo} 23:59:59'
        if not rng:
            return None
        rng['$nin'] = [None, '']
        return {f"answers.{self.fields['due_date']}": rng}

    def _locations_condition(self, locations):
        """ Ubicaciones elegidas en el header del front. Sin ninguna, no se acota. """
        locs = self._str_list(locations)
        return {self._loc_path(): {'$in': locs}} if locs else None

    def _list_match(self, actor, facets=None, dateFrom='', dateTo='', filterDate='', extra=None,
                    now=None, locations=None):
        match = self._visible_match(actor)
        conditions = self._facets_conditions(list(facets or []) + list(extra or []), now or self._now_str())
        for cond in (self._date_condition(dateFrom, dateTo, filterDate), self._locations_condition(locations)):
            if cond:
                conditions.append(cond)
        if conditions:
            match['$and'] = conditions
        return match

    @staticmethod
    def _legacy_facets(status=None, priority=None, responsible=None, search='', overdue=None):
        """ Parámetros sueltos de la primera versión del front, como facets. """
        def as_list(v):
            return v if isinstance(v, list) else [v]
        facets = []
        for key, value in (('status', status), ('priority', priority), ('responsible', responsible)):
            if value not in (None, '', []):
                facets.append({'key': key, 'values': as_list(value), 'exact': True})
        if search not in (None, '', []):
            facets.append({'key': 'search', 'values': as_list(search), 'exact': False})
        if overdue in (True, 'true', 'True', 1, '1'):
            facets.append({'key': 'overdue', 'values': ['true'], 'exact': True})
        return facets

    def list_tareas(self, page=1, page_size=None, facets=None, dateFrom='', dateTo='', filterDate='',
                    status=None, priority=None, responsible=None, search='', overdue=None, locations=None):
        now = self._now_str()
        actor = self._actor()
        legacy = self._legacy_facets(status, priority, responsible, search, overdue)
        match = self._list_match(actor, facets, dateFrom, dateTo, filterDate, extra=legacy, now=now,
                                 locations=locations)
        page = max(int(page or 1), 1)
        page_size = min(max(int(page_size or self.PAGE_SIZE), 1), self.MAX_PAGE_SIZE)
        total = self.cr.count_documents(match)
        cursor = self.cr.find(match, {'answers': 1, 'folio': 1, 'created_at': 1, 'created_by_id': 1,
                                      'created_by_name': 1, 'created_by_email': 1}) \
            .sort('_id', -1).skip((page - 1) * page_size).limit(page_size)
        return {'rows': [self._row(r, now) for r in cursor], 'total': total,
                'page': page, 'page_size': page_size}

    def get_search_fields(self):
        """ Campos del buscador y del panel de filtros (FacetSearch / FloatingFiltersDrawer).
        Las llaves son las mismas que entiende _facet_condition. Ubicación y Área ofrecen
        lo que hay en las tareas que ve quien llama (y, en Ubicación, también sus ubicaciones);
        Especialidad, todo el catálogo. """
        actor = self._actor()
        visible = self._visible_match(actor)
        opts = lambda pairs: [{'value': v, 'label': l} for v, l in pairs]
        names = lambda values: [{'value': v, 'label': v} for v in values]
        in_use = lambda path: [str(v) for v in self.cr.distinct(path, visible) if v]
        return [
            {'key': 'folio', 'label': 'Folio', 'type': 'text'},
            {'key': 'title', 'label': 'Título', 'type': 'text'},
            {'key': 'type', 'label': 'Tipo', 'type': 'enum', 'options': opts(self.TYPES)},
            {'key': 'responsible', 'label': 'Responsable', 'type': 'enum',
             'options': [{'value': str(e['user_id']), 'label': e['name']} for e in self._employees()]},
            {'key': 'creator', 'label': 'Creador', 'type': 'text'},
            {'key': 'status', 'label': 'Estatus', 'type': 'enum', 'options': opts(self.STATUSES)},
            {'key': 'priority', 'label': 'Prioridad', 'type': 'enum', 'options': opts(self.PRIORITIES)},
            {'key': 'location', 'label': 'Ubicación', 'type': 'enum',
             'options': names(sorted(set(actor['locations']) | set(in_use(self._loc_path())), key=str.lower))},
            {'key': 'area', 'label': 'Área', 'type': 'enum',
             'options': names(sorted(set(in_use(self._area_path())), key=str.lower))},
            {'key': 'specialty', 'label': 'Especialidad', 'type': 'enum',
             'options': names(self._specialties(active_only=False))},
            {'key': 'overdue', 'label': 'Vencidas', 'type': 'enum',
             'options': [{'value': 'true', 'label': 'Vencidas'}]},
        ]

    def count_tareas(self, facets=None, candidates=None, dateFrom='', dateTo='', filterDate='', locations=None):
        """ Conteo por fila del menú del buscador: cuántas tareas quedarían con los
        facets actuales más ese candidato. Mismo orden que `candidates`. """
        now = self._now_str()
        actor = self._actor()
        counts = []
        for cand in candidates or []:
            if not isinstance(cand, dict):
                counts.append(0)
                continue
            extra = [{'key': cand.get('key'), 'values': [cand.get('value')], 'exact': cand.get('exact')}]
            counts.append(self.cr.count_documents(
                self._list_match(actor, facets, dateFrom, dateTo, filterDate, extra=extra, now=now,
                                 locations=locations)))
        return counts

    def _get_record(self, record_id, write=False):
        """ Registro de la tarea con quién llama y en qué calidad la ve (creador, responsable
        o supervisor de su ubicación). Un tercero recibe 403. Con write=True, que es como lo
        pide todo lo que va a cambiar la tarea, quien solo la ve (supervisor de solo lectura)
        también: _patch escribe con el JWT de la cuenta, así que este es el único freno. """
        oid = self._oid(record_id)
        record = self.cr.find_one({'_id': oid, 'form_id': self.tareas_form,
                                   'deleted_at': {'$exists': False}})
        if not record:
            self._fail('No se encontró la tarea.', 404)
        actor = self._actor()
        rel = self._relation(record, actor)
        if not any(rel.values()):
            self._fail('No tienes acceso a esta tarea.', 403)
        if write and not self._acts(rel):
            self._fail('Tu permiso en la ubicación de esta tarea es de solo lectura: puedes verla, '
                       'no cambiarla.', 403)
        return record, actor, rel

    def get_tarea(self, id=''):
        record, actor, rel = self._get_record(id)
        return {'tarea': self._detail(record, rel)}

    def get_tarea_options(self):
        actor = self._actor()
        locations = actor['locations']
        areas = self.Location.get_areas_por_uso(locations, uso=self.AREA_USE) if locations else {}
        opts = lambda pairs: [{'value': v, 'label': l} for v, l in pairs]
        return {
            'priorities': opts(self.PRIORITIES),
            'statuses': opts(self.STATUSES),
            'transitions': self.TRANSITIONS,
            'types': opts(self.TYPES),
            'wait_reasons': opts(self.WAIT_REASONS),
            'discard_reasons': opts(self.DISCARD_REASONS),
            # Solo quien tiene la key de Tareas: es quien puede ver lo que se le asigne.
            'users': [{'user_id': u['user_id'], 'name': u['name']}
                      for u in self._employees(only_key=True)],
            # Las ubicaciones del usuario y, por cada una, las áreas que ofrece Tareas
            # (las marcadas con "Utilizar Area en: Tareas", o todas si no hay ninguna marcada).
            'locations': locations,
            'areas': {location: areas.get(location, []) for location in locations},
            'specialties': [{'value': n, 'label': n} for n in self._specialties()],
            'is_supervisor': actor['is_supervisor'],
        }

    # ---- escritura ----

    @staticmethod
    def _required(label):
        """ 'El título' -> 'El título es obligatorio.'; 'La ubicación' -> '... es obligatoria.' """
        return f"{label} es {'obligatoria' if label.startswith('La ') else 'obligatorio'}."

    def _valid_text(self, value, label, required=False):
        value = (value or '').strip() if isinstance(value, str) else ('' if value is None else str(value).strip())
        if required and not value:
            self._fail(self._required(label))
        return value

    def _valid_priority(self, priority):
        """ Obligatoria: el form Tareas la pide como requerida. """
        priority = (priority or '').strip()
        if not priority:
            self._fail('La prioridad es obligatoria.')
        if priority not in dict(self.PRIORITIES):
            self._fail(f'La prioridad "{priority}" no es válida.')
        return priority

    def _valid_choice(self, value, options, label):
        """ Una de las opciones (valor, etiqueta); obligatoria. """
        value = (value or '').strip() if isinstance(value, str) else ''
        if not value:
            self._fail(self._required(label))
        if value not in dict(options):
            self._fail(f'{label} "{value}" no es válido.')
        return value

    def _valid_date(self, value, label='La fecha'):
        """ Fecha AAAA-MM-DD, o vacía. """
        value = (value or '').strip() if isinstance(value, str) else ''
        if value:
            try:
                datetime.strptime(value, '%Y-%m-%d')
            except ValueError:
                self._fail(f'{label} debe tener formato AAAA-MM-DD.')
        return value

    def _valid_datetime(self, value):
        """ Fecha compromiso: AAAA-MM-DD HH:MM (acepta la T del input datetime-local y los
        segundos). Solo fecha = el final de ese día, que es cuando vence una tarea sin hora.
        Vacía = sin fecha. """
        value = (value or '').strip() if isinstance(value, str) else ''
        if not value:
            return ''
        if self.DATE_RE.match(value):
            value += ' 23:59:59'
        value = value.replace('T', ' ')
        if len(value) == 16:
            value += ':00'
        try:
            datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            self._fail('La fecha compromiso debe tener formato AAAA-MM-DD HH:MM.')
        return value

    def _valid_review(self, value):
        """ Próxima revisión de una tarea En espera: obligatoria, hoy o después. """
        value = self._valid_date(value, 'La próxima revisión')
        if not value:
            self._fail('La próxima revisión es obligatoria.')
        if value < self._now_str()[:10]:
            self._fail('La próxima revisión no puede ser anterior a hoy.')
        return value

    def _valid_place(self, location, area):
        """ Lugar de la tarea: la ubicación es obligatoria y debe existir en Áreas de las
        Ubicaciones; el área es opcional y debe ser de esa ubicación. Se acepta cualquiera de sus
        áreas, estén o no marcadas para Tareas: las tareas que lleguen de otros módulos (004)
        traen la del origen. """
        location = self._valid_text(location, 'La ubicación', required=True)
        areas = self.Location.get_areas_por_uso([location], uso=None).get(location)
        if areas is None:
            self._fail(f'La ubicación "{location}" no existe.')
        area = self._valid_text(area, 'El área')
        if area and area not in areas:
            self._fail(f'El área "{area}" no es de la ubicación "{location}".')
        return location, area

    def _valid_specialty(self, specialty):
        """ Opcional; si viene, debe ser una especialidad activa del catálogo. """
        specialty = self._valid_text(specialty, 'La especialidad')
        if specialty and specialty not in self._specialties():
            self._fail(f'La especialidad "{specialty}" no existe o está inactiva.')
        return specialty

    def _valid_evidences(self, evidences):
        out = []
        for ev in evidences or []:
            if not isinstance(ev, dict):
                continue
            url = (ev.get('url') or ev.get('file_url') or '').strip()
            if not url.startswith('https://'):
                self._fail('La evidencia no tiene una URL válida.')
            out.append({'file_name': (ev.get('name') or ev.get('file_name') or url.rsplit('/', 1)[-1]).strip(),
                        'file_url': url})
        return out

    @staticmethod
    def _form_errors(res):
        """ Lo que LinkaForm rechazó al guardar, legible: 'Ubicación: Este campo es requerido'. """
        body = res.get('json') if isinstance(res, dict) else None
        if not isinstance(body, dict):
            return str(res)
        parts = [f"{v.get('label') or 'Campo'}: {' '.join(str(m) for m in v['msg'])}"
                 for v in body.values() if isinstance(v, dict) and v.get('msg')]
        return '; '.join(parts) or str(body)

    def _comment(self, text, comment_type, photos=None, files=None, event=None, detail=None,
                 author=None, date=None):
        """ Renglón del grupo Comentarios. Un evento lleva su nombre y, si tiene datos, su Detalle
        en JSON; un comentario de usuario lleva Evento = comentario. `author` y `date` se pasan
        cuando se arman varios renglones de una vez, para no buscarlos en cada uno. """
        f = self.fields
        c = {
            f['comment_text']: text,
            f['comment_author']: author if author is not None else self._caller_name(),
            f['comment_user_id']: self._caller_id(),
            f['comment_date']: date or self._now_str(),
            f['comment_type']: comment_type,
        }
        if event:
            c[f['comment_event']] = event
        if detail:
            c[f['comment_detail']] = json.dumps(detail, ensure_ascii=False)
        if photos:
            c[f['comment_photos']] = photos
        if files:
            c[f['comment_files']] = files
        return c

    def _patch(self, record, answers, remove=()):
        """ patch_record reemplaza answers completo (no mergea), así que se manda el
        registro leído con los cambios encima; `remove` son los campos que se quitan.
        patch_multi_record no sirve aquí: rechaza el grupo Comentarios como lista
        ("debe ser un diccionario"). """
        full = dict(record.get('answers') or {})
        full.update(answers)
        for key in remove:
            full.pop(key, None)
        metadata = self.lkf_api.get_metadata(form_id=self.tareas_form)
        metadata.update({
            'properties': {'device_properties': {
                'System': 'Clave10', 'Process': 'Operaciones', 'Action': 'update_tarea'}},
            'answers': full,
        })
        res = self.lkf_api.patch_record(
            data=metadata, record_id=str(record['_id']), jwt_settings_key=self.JWT_CUENTA)
        if not isinstance(res, dict) or res.get('status_code') not in self.OK_CODES:
            rejected = isinstance(res, dict) and res.get('status_code') == 400
            self._fail(f'No se pudo guardar la tarea: {self._form_errors(res)}', 400 if rejected else 500)
        return res

    def _check_version(self, record, updated_at):
        """ Control optimista: toda escritura trae el `updated_at` que quien escribe leyó (el de
        get_tarea). Si la tarea cambió desde entonces se rechaza sin escribir, para que _patch,
        que reescribe el registro completo, no pise un cambio ajeno. """
        if updated_at in (None, ''):
            self._fail('Falta updated_at: vuelve a cargar la tarea.', 400)
        sent = self._ms(updated_at)
        if sent is None:
            self._fail('updated_at no es válido: usa el que regresó get_tarea.', 400)
        if sent != self._ms(record.get('updated_at')):
            self._fail('La tarea cambió, vuelve a cargarla.', 409)

    def _saved(self, record_id, status):
        """ Respuesta de una escritura: el estatus y la nueva versión de la tarea. """
        fresh = self.cr.find_one({'_id': record_id}, {'updated_at': 1}) or {}
        return {'id': str(record_id), 'status': status, 'updated_at': self._iso(fresh.get('updated_at'))}

    def _save(self, record, answers, events, comment='', remove=()):
        """ Guarda los cambios de una acción junto con sus eventos [(evento, texto, detalle)] y el
        comentario de quien la hizo, si dejó uno, en una sola escritura. """
        f = self.fields
        author, now = self._caller_name(), self._now_str()
        rows = [self._comment(text, self.COMMENT_SYSTEM, event=event, detail=detail, author=author, date=now)
                for event, text, detail in events]
        if comment:
            rows.append(self._comment(comment, self.COMMENT_USER, event='comentario', author=author, date=now))
        a = record.get('answers') or {}
        answers = dict(answers)
        answers[f['comments']] = list(a.get(f['comments']) or []) + rows
        self._patch(record, answers, remove=remove)
        return self._saved(record['_id'], answers.get(f['status']) or self._status(a))

    def _not_supervisor(self, rel=None):
        """ Por qué quien llama no puede descartar. Si la cuenta no configuró roles supervisores
        nadie puede, y conviene decirlo. Un supervisor de solo lectura que además es creador o
        responsable de la tarea sí la ve y la cambia, pero no la descarta. """
        if rel and rel.get('viewer'):
            return 'Tu permiso en la ubicación de la tarea es de solo lectura: no puedes descartarla.'
        if not self._supervisor_roles():
            return 'Solo un supervisor puede descartar una tarea. Configura los roles supervisores de Tareas.'
        return 'Solo un supervisor de la ubicación de la tarea puede descartarla.'

    def _guard(self, record_id, action, updated_at):
        """ Lo común a toda acción de estatus, en este orden: la tarea es visible para quien llama
        (404 o 403), quien llama puede hacer la acción (403), la tarea no cambió desde que la leyó
        (400 o 409) y su estatus la admite (409). Devuelve (registro, respuestas, estatus). """
        record, actor, rel = self._get_record(record_id, write=True)
        a = record.get('answers') or {}
        status = self._status(a)
        if action in self.SUPERVISOR_ONLY and not rel['supervisor']:
            self._fail(self._not_supervisor(rel), 403)
        self._check_version(record, updated_at)
        if not self._can(status, rel)[action]:
            labels = self._labels(self.STATUSES)
            if status == self.ACTION_TO.get(action):
                # Pasa cuando otra persona ya la movió y este panel estaba viejo.
                self._fail(f'La tarea ya está {labels[status]}.', 409)
            self._fail(f'No se puede {self.ACTION_LABELS[action]} una tarea {labels.get(status, status)}.', 409)
        return record, a, status

    def create_tarea(self, title='', description='', responsible=None, due_date='', priority='',
                     evidences=None, photos=None, type_='tarea', root_cause='', location='', area='',
                     specialty=''):
        """ Alta de una tarea: nace Asignada, con el evento `creada`. Obligatorios: título,
        responsable (con la key de Tareas), ubicación y prioridad. """
        f = self.fields
        place = self.place_fields
        self._caller_id()
        title = self._valid_text(title, 'El título', required=True)
        emp = self._valid_responsible(responsible)
        type_ = self._valid_choice(type_ or 'tarea', self.TYPES, 'El tipo')
        location, area = self._valid_place(location, area)
        specialty = self._valid_specialty(specialty)
        answers = {
            f['title']: title,
            f['type']: type_,
            f['status']: 'asignada',
            f['paused_seconds']: 0,
            f['origin_type']: 'manual',
            self.areas_obj_id: {place['location']: location, **({place['area']: area} if area else {})},
        }
        answers.update(self._responsible_answer(emp))
        description = self._valid_text(description, 'La descripción')
        if description:
            answers[f['description']] = description
        root_cause = self._valid_text(root_cause, 'La causa raíz')
        if root_cause:
            answers[f['root_cause']] = root_cause
        if specialty:
            answers[self.specialties_cat.get('obj_id')] = {self.specialty_fields['name']: specialty}
        due_date = self._valid_datetime(due_date)
        if due_date:
            answers[f['due_date']] = due_date
        answers[f['priority']] = self._valid_priority(priority)
        evs = self._valid_evidences(evidences)
        if evs:
            answers[f['evidences']] = evs
        pics = self._valid_evidences(photos)
        if pics:
            answers[f['photos']] = pics
        answers[f['comments']] = [self._comment(
            'Tarea creada', self.COMMENT_SYSTEM, event='creada',
            detail={'tipo': type_, 'responsable': {'user_id': emp['user_id'], 'name': emp['name']}})]
        metadata = self.lkf_api.get_metadata(form_id=self.tareas_form)
        metadata.update({
            'properties': {'device_properties': {
                'System': 'Clave10', 'Process': 'Operaciones', 'Action': 'create_tarea'}},
            'answers': answers,
        })
        # Con el JWT del usuario (default): created_by_* = quien da de alta.
        res = self.lkf_api.post_forms_answers(metadata)
        if not isinstance(res, dict) or res.get('status_code') not in self.OK_CODES:
            rejected = isinstance(res, dict) and res.get('status_code') == 400
            self._fail(f'No se pudo crear la tarea: {self._form_errors(res)}', 400 if rejected else 500)
        data = res.get('json') or {}
        record_id = data.get('id') or data.get('_id')
        rec = self.cr.find_one({'_id': ObjectId(record_id)}, {'folio': 1, 'updated_at': 1}) if record_id else {}
        rec = rec or {}
        return {'id': record_id, 'folio': data.get('folio') or rec.get('folio'),
                'updated_at': self._iso(rec.get('updated_at'))}

    def update_tarea(self, id='', title=None, description=None, responsible=None, due_date=None,
                     priority=None, evidences=None, photos=None, type_=None, root_cause=None,
                     location=None, area=None, specialty=None, updated_at=None):
        """ Edita los datos de una tarea abierta. Solo cambia lo que llega (una llave ausente no
        se toca) y solo deja el evento `editada` si algo cambió. El responsable no se cambia aquí:
        es reassign_tarea, que además ajusta el estatus. """
        f = self.fields
        place = self.place_fields
        record, actor, rel = self._get_record(id, write=True)
        a = record.get('answers') or {}
        status = self._status(a)
        if not self._can(status, rel)['edit']:
            self._fail(f'La tarea ya está {self._labels(self.STATUSES).get(status, status)}: no admite cambios.', 409)
        self._check_version(record, updated_at)
        if responsible is not None:
            emp = self._valid_responsible(responsible, check_key=False)
            if emp['user_id'] != self._responsible(a)['user_id']:
                self._fail('El responsable se cambia con Reasignar, no al editar la tarea.')

        answers, remove, changed = {}, [], []

        def put(name, key, value, current):
            """ Anota el cambio de un campo solo si el valor es distinto al guardado. """
            if value == current:
                return
            changed.append(name)
            if value in ('', None):
                remove.append(key)
            else:
                answers[key] = value

        def put_files(name, key, files):
            urls = lambda items: [x.get('file_url') for x in items or [] if isinstance(x, dict)]
            if urls(files) != urls(a.get(key)):
                changed.append(name)
                answers[key] = files

        if title is not None:
            put('title', f['title'], self._valid_text(title, 'El título', required=True), a.get(f['title']) or '')
        if description is not None:
            put('description', f['description'], self._valid_text(description, 'La descripción'),
                a.get(f['description']) or '')
        if root_cause is not None:
            put('root_cause', f['root_cause'], self._valid_text(root_cause, 'La causa raíz'),
                a.get(f['root_cause']) or '')
        if type_ is not None:
            put('type', f['type'], self._valid_choice(type_, self.TYPES, 'El tipo'), a.get(f['type']) or 'tarea')
        if priority is not None:
            put('priority', f['priority'], self._valid_priority(priority), a.get(f['priority']) or '')
        if due_date is not None:
            put('due_date', f['due_date'], self._valid_datetime(due_date), a.get(f['due_date']) or '')
        if evidences is not None:
            put_files('evidences', f['evidences'], self._valid_evidences(evidences))
        if photos is not None:
            put_files('photos', f['photos'], self._valid_evidences(photos))
        if location is not None or area is not None:
            current = self._place(a)
            new_location = current['location'] if location is None else self._valid_text(location, 'La ubicación')
            if area is not None:
                new_area = self._valid_text(area, 'El área')
            else:
                # Al cambiar de ubicación el área anterior ya no corresponde.
                new_area = current['area'] if new_location == current['location'] else ''
            if (new_location or '', new_area or '') != (current['location'] or '', current['area'] or ''):
                new_location, new_area = self._valid_place(new_location, new_area)
                changed += [name for name, new, old in (('location', new_location, current['location']),
                                                        ('area', new_area, current['area']))
                            if new != (old or '')]
                answers[self.areas_obj_id] = {place['location']: new_location,
                                              **({place['area']: new_area} if new_area else {})}
        if specialty is not None:
            new_specialty = self._valid_text(specialty, 'La especialidad')
            if new_specialty != (self._specialty(a) or ''):
                if new_specialty:
                    # Solo al cambiar: una tarea vieja puede traer una especialidad que ya se desactivó.
                    self._valid_specialty(new_specialty)
                put('specialty', self.specialties_cat.get('obj_id'),
                    {self.specialty_fields['name']: new_specialty} if new_specialty else '', self._specialty(a) or '')
        if not changed:
            return {'id': str(record['_id']), 'status': status, 'updated_at': self._iso(record.get('updated_at'))}
        names = ', '.join(self.EDIT_LABELS[n] for n in changed)
        return self._save(record, answers, [('editada', f'Editada: {names}', {'campos': changed})], remove=remove)

    def start_tarea(self, id='', comment='', updated_at=None):
        """ Asignada -> En progreso. Tomada en se llena solo la primera vez. """
        f = self.fields
        record, a, status = self._guard(id, 'start', updated_at)
        comment = self._valid_text(comment, 'El comentario')
        answers = {f['status']: 'en_progreso'}
        if not a.get(f['taken_at']):
            answers[f['taken_at']] = self._now_str()
        return self._save(record, answers, [('iniciada', 'Tarea iniciada', None)], comment)

    def pause_tarea(self, id='', wait_reason='', next_review='', comment='', updated_at=None):
        """ Asignada o En progreso -> En espera. Exige motivo y próxima revisión (hoy o después). """
        f = self.fields
        record, a, status = self._guard(id, 'pause', updated_at)
        reason = self._valid_choice(wait_reason, self.WAIT_REASONS, 'El motivo de espera')
        review = self._valid_review(next_review)
        comment = self._valid_text(comment, 'El comentario')
        answers = {f['status']: 'en_espera', f['paused_since']: self._now_str(),
                   f['wait_reason']: reason, f['next_review']: review}
        text = f'En espera: {self._labels(self.WAIT_REASONS)[reason]}. Próxima revisión: {review}'
        return self._save(record, answers, [('pausada', text, {'motivo': reason, 'proxima_revision': review})],
                          comment)

    def resume_tarea(self, id='', comment='', updated_at=None):
        """ En espera -> En progreso. Suma lo que duró la pausa a Tiempo pausado y limpia Pausada
        desde; el motivo y la próxima revisión se quedan como dato de la última pausa. """
        f = self.fields
        record, a, status = self._guard(id, 'resume', updated_at)
        comment = self._valid_text(comment, 'El comentario')
        seconds = self._seconds_since(a.get(f['paused_since']))
        answers = {f['status']: 'en_progreso',
                   f['paused_seconds']: (self._int(a.get(f['paused_seconds'])) or 0) + seconds}
        text = f'Reanudada tras {self._humanize(seconds)} en espera'
        return self._save(record, answers, [('reanudada', text, {'segundos_pausada': seconds})], comment,
                          remove=[f['paused_since']])

    def complete_tarea(self, id='', comment='', closing_photos=None, updated_at=None):
        """ En progreso -> Completada. El comentario y las fotos de cierre son opcionales. """
        f = self.fields
        record, a, status = self._guard(id, 'complete', updated_at)
        photos = self._valid_evidences(closing_photos)
        comment = self._valid_text(comment, 'El comentario')
        answers = {f['status']: 'completada', f['closed_at']: self._now_str()}
        text = 'Tarea completada'
        if photos:
            answers[f['closing_photos']] = photos
            text += f" con {len(photos)} foto{'' if len(photos) == 1 else 's'} de cierre"
        return self._save(record, answers, [('completada', text, {'fotos': len(photos)})], comment)

    def discard_tarea(self, id='', discard_reason='', justification='', updated_at=None):
        """ Cualquier estatus abierto -> Descartada. Solo el supervisor de la ubicación; exige
        motivo y justificación. """
        f = self.fields
        record, a, status = self._guard(id, 'discard', updated_at)
        reason = self._valid_choice(discard_reason, self.DISCARD_REASONS, 'El motivo de descarte')
        justification = self._valid_text(justification, 'La justificación', required=True)
        answers = {f['status']: 'descartada', f['closed_at']: self._now_str(),
                   f['discard_reason']: reason, f['discard_justification']: justification}
        text = f'Descartada ({self._labels(self.DISCARD_REASONS)[reason]}): {justification}'
        return self._save(record, answers, [('descartada', text, {'motivo': reason})])

    def reassign_tarea(self, id='', responsible=None, comment='', updated_at=None):
        """ Cambia al responsable de una tarea abierta (que debe tener la key de Tareas). Desde
        En progreso regresa a Asignada; desde Asignada y En espera conserva el estatus. """
        f = self.fields
        record, a, status = self._guard(id, 'reassign', updated_at)
        emp = self._valid_responsible(responsible)
        current = self._responsible(a)
        if emp['user_id'] == current['user_id']:
            self._fail(f"La tarea ya está a cargo de {emp['name']}. Elige a otra persona.")
        comment = self._valid_text(comment, 'El comentario')
        new_status = 'asignada' if status == 'en_progreso' else status
        answers = dict(self._responsible_answer(emp), **{f['status']: new_status})
        text = f"Reasignada: {current['name'] or 'sin responsable'} → {emp['name']}"
        detail = {'de': {'user_id': current['user_id'], 'name': current['name']},
                  'a': {'user_id': emp['user_id'], 'name': emp['name']}, 'estatus': new_status}
        return self._save(record, answers, [('reasignada', text, detail)], comment)

    def add_comment(self, id='', text='', photos=None, files=None, updated_at=None):
        """ Comentario de usuario: texto y/o multimedia (fotos; video, audio y
        documentos van en archivos). Vacío del todo se rechaza. Lleva Evento = comentario. """
        f = self.fields
        text = self._valid_text(text, 'El comentario')
        pics = self._valid_evidences(photos)
        docs = self._valid_evidences(files)
        if not (text or pics or docs):
            self._fail('El comentario necesita texto o un archivo.')
        record, actor, rel = self._get_record(id, write=True)
        self._check_version(record, updated_at)
        a = record.get('answers') or {}
        comments = list(a.get(f['comments']) or [])
        comments.append(self._comment(text, self.COMMENT_USER, pics, docs, event='comentario'))
        self._patch(record, {f['comments']: comments})
        return self._saved(record['_id'], self._status(a))

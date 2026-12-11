# -*- coding: utf-8 -*-
"""
Módulo Operaciones: backend de la pantalla Operaciones > Tareas del front clave10
(spec specs/operaciones/001-base-comun-y-tareas.md). Lo llama tareas_sdk.py.

Visibilidad: una tarea solo la ven su creador (created_by_id del registro) y su
responsable (Id de Usuario dentro del bloque Responsable, catálogo empleados).
No hay vista de administrador. El usuario sale del JWT del request.

Identidad de escritura:
- El alta se hace con el JWT del usuario: así LinkaForm deja created_by_* = él.
- Los cambios (edición, estatus, comentarios) se hacen con el JWT de la cuenta
  (APIKEY_JWT_KEY), porque el responsable no necesariamente tiene permiso de
  editar un registro que creó otro. La autorización (creador o responsable) ya la
  hizo este servicio antes de escribir.
"""
import re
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
    }
    # Dentro del bloque Responsable (catálogo empleados).
    employee_fields = {
        'name':     '62c5ff407febce07043024dd',
        'user_id':  '638a9a99616398d2e392a9f5',
        'email':    '638a9a7767c332f5d459fc82',
        'username': '6759e4a7a9a6e13c7b26da33',
    }

    STATUSES = [
        ('pendiente', 'Pendiente'),
        ('en_proceso', 'En proceso'),
        ('completada', 'Completada'),
        ('cancelada', 'Cancelada'),
    ]
    PRIORITIES = [
        ('baja', 'Baja'),
        ('media', 'Media'),
        ('alta', 'Alta'),
        ('critica', 'Crítica'),
    ]
    ORIGIN_TYPES = ('manual', 'ticket', 'orden_servicio', 'accion_correctiva')
    # Única tabla de transiciones válidas de change_status.
    TRANSITIONS = {
        'pendiente':  ['en_proceso', 'cancelada'],
        'en_proceso': ['completada', 'cancelada', 'pendiente'],
        'completada': ['en_proceso'],
        'cancelada':  [],
    }
    OPEN_STATUSES = ('pendiente', 'en_proceso')
    CLOSED_STATUSES = ('completada', 'cancelada')
    COMMENT_USER = 'usuario'
    COMMENT_SYSTEM = 'sistema'
    PAGE_SIZE = 20
    MAX_PAGE_SIZE = 100
    OK_CODES = (200, 201, 202, 204)
    JWT_CUENTA = 'APIKEY_JWT_KEY'
    TZ_DEFAULT = 'America/Mexico_City'
    DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

    # ---- ids de la cuenta ----

    @property
    def tareas_form(self):
        return self.lkm.form_id('tareas', 'id')

    @property
    def empleados_cat(self):
        return self.lkm.catalog_id('empleados') or {}

    @property
    def emp_obj_id(self):
        return self.empleados_cat.get('obj_id')

    # ---- helpers ----

    def _fail(self, msg, status_code=400):
        raise self.LKFException({'msg': msg, 'status_code': status_code})

    @staticmethod
    def _one(value):
        """ Los catalog-detail vienen como lista de un elemento. """
        if isinstance(value, list):
            value = value[0] if value else ''
        return '' if value is None else value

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

    def _today(self):
        return self._now().strftime('%Y-%m-%d')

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

    # ---- responsables (catálogo empleados) ----

    def _employees(self):
        """ Empleados del catálogo con Id de Usuario: solo ellos pueden ser
        responsables, porque la visibilidad se resuelve por usuario. Sin repetir
        usuario, ordenados por nombre. """
        cat_id = self.empleados_cat.get('id')
        if not cat_id:
            return []
        e = self.employee_fields
        data = self.lkf_api.search_catalog(cat_id, {'selector': {}, 'limit': 10000}) or []
        users = {}
        for item in data:
            try:
                uid = int(self._one(item.get(e['user_id'])))
            except (TypeError, ValueError):
                continue
            if uid in users:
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

    def _valid_responsible(self, responsible):
        if responsible in (None, '', [], {}):
            self._fail('El responsable es obligatorio.')
        if isinstance(responsible, dict):
            responsible = responsible.get('user_id')
        emp = self._employee(responsible)
        if not emp:
            self._fail('El responsable no está en el catálogo de empleados con usuario.')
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

    # ---- lectura ----

    def _visible_match(self, user_id):
        return {
            'form_id': self.tareas_form,
            'deleted_at': {'$exists': False},
            '$or': [
                {'created_by_id': user_id},
                {f"answers.{self.emp_obj_id}.{self.employee_fields['user_id']}": user_id},
            ],
        }

    def _is_overdue(self, status, due_date, today=None):
        return bool(due_date) and status in self.OPEN_STATUSES and due_date < (today or self._today())

    def _responsible(self, answers):
        e = self.employee_fields
        block = answers.get(self.emp_obj_id) or {}
        uid = self._one(block.get(e['user_id']))
        return {'user_id': int(uid) if str(uid).isdigit() else None,
                'name': self._one(block.get(e['name']))}

    def _row(self, record, today=None):
        f = self.fields
        a = record.get('answers') or {}
        status = a.get(f['status']) or 'pendiente'
        due = a.get(f['due_date']) or None
        return {
            'id': str(record['_id']),
            'folio': record.get('folio') or '',
            'title': a.get(f['title']) or '',
            'status': status,
            'priority': a.get(f['priority']) or '',
            'responsible': self._responsible(a),
            'created_by': {'user_id': record.get('created_by_id'),
                           'name': record.get('created_by_name') or record.get('created_by_email') or ''},
            'due_date': due,
            'overdue': self._is_overdue(status, due, today),
            'created_at': self._iso(record.get('created_at')),
        }

    @staticmethod
    def _files(value):
        """ Campos images/files: [{file_name, file_url}] -> [{name, url}]. """
        return [{'name': x.get('file_name') or '', 'url': x.get('file_url') or ''}
                for x in (value or []) if isinstance(x, dict) and x.get('file_url')]

    def _comments(self, answers):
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
            })
        return out

    def _detail(self, record):
        f = self.fields
        a = record.get('answers') or {}
        row = self._row(record)
        row.update({
            'description': a.get(f['description']) or '',
            'closed_at': a.get(f['closed_at']) or None,
            # Fotos (campo images) y evidencias (campo files: video, audio, documentos).
            'photos': self._files(a.get(f['photos'])),
            'evidences': self._files(a.get(f['evidences'])),
            'comments': self._comments(a),
            'origin_type': a.get(f['origin_type']) or 'manual',
            'origin_id': a.get(f['origin_id']) or None,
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
    FACET_KEYS = ('status', 'priority', 'responsible', 'creator', 'overdue', 'folio', 'title', 'search')

    @staticmethod
    def _rx(values):
        return {'$regex': '|'.join(re.escape(v) for v in values), '$options': 'i'}

    def _option_values(self, options, values):
        """ Opciones (valor, etiqueta) cuyo valor o etiqueta contiene alguno de los textos. """
        low = [v.lower() for v in values]
        return [k for k, label in options
                if any(t in k.lower() or t in label.lower() for t in low)]

    def _facet_condition(self, key, values, exact, today):
        f = self.fields
        emp = f"answers.{self.emp_obj_id}"
        if key in ('status', 'priority'):
            options = self.STATUSES if key == 'status' else self.PRIORITIES
            wanted = values if exact else self._option_values(options, values)
            return {f"answers.{f[key]}": {'$in': wanted}}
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
            return {f"answers.{f['status']}": {'$in': list(self.OPEN_STATUSES)},
                    f"answers.{f['due_date']}": {'$lt': today, '$nin': [None, '']}}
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

    def _facets_conditions(self, facets, today):
        conditions = []
        for facet in facets or []:
            if not isinstance(facet, dict) or facet.get('key') not in self.FACET_KEYS:
                continue
            values = self._str_list(facet.get('values'))
            if not values:
                continue
            cond = self._facet_condition(facet['key'], values, bool(facet.get('exact')), today)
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
        """ Fecha del panel sobre la Fecha compromiso (texto AAAA-MM-DD). """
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
            rng['$lte'] = dateTo
        if not rng:
            return None
        rng['$nin'] = [None, '']
        return {f"answers.{self.fields['due_date']}": rng}

    def _list_match(self, facets=None, dateFrom='', dateTo='', filterDate='', extra=None, today=None):
        match = self._visible_match(self._caller_id())
        conditions = self._facets_conditions(list(facets or []) + list(extra or []), today or self._today())
        date_cond = self._date_condition(dateFrom, dateTo, filterDate)
        if date_cond:
            conditions.append(date_cond)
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
                    status=None, priority=None, responsible=None, search='', overdue=None):
        today = self._today()
        legacy = self._legacy_facets(status, priority, responsible, search, overdue)
        match = self._list_match(facets, dateFrom, dateTo, filterDate, extra=legacy, today=today)
        page = max(int(page or 1), 1)
        page_size = min(max(int(page_size or self.PAGE_SIZE), 1), self.MAX_PAGE_SIZE)
        total = self.cr.count_documents(match)
        cursor = self.cr.find(match, {'answers': 1, 'folio': 1, 'created_at': 1, 'created_by_id': 1,
                                      'created_by_name': 1, 'created_by_email': 1}) \
            .sort('_id', -1).skip((page - 1) * page_size).limit(page_size)
        return {'rows': [self._row(r, today) for r in cursor], 'total': total,
                'page': page, 'page_size': page_size}

    def get_search_fields(self):
        """ Campos del buscador y del panel de filtros (FacetSearch / FloatingFiltersDrawer).
        Las llaves son las mismas que entiende _facet_condition. """
        opts = lambda pairs: [{'value': v, 'label': l} for v, l in pairs]
        return [
            {'key': 'folio', 'label': 'Folio', 'type': 'text'},
            {'key': 'title', 'label': 'Título', 'type': 'text'},
            {'key': 'responsible', 'label': 'Responsable', 'type': 'enum',
             'options': [{'value': str(e['user_id']), 'label': e['name']} for e in self._employees()]},
            {'key': 'creator', 'label': 'Creador', 'type': 'text'},
            {'key': 'status', 'label': 'Estatus', 'type': 'enum', 'options': opts(self.STATUSES)},
            {'key': 'priority', 'label': 'Prioridad', 'type': 'enum', 'options': opts(self.PRIORITIES)},
            {'key': 'overdue', 'label': 'Vencidas', 'type': 'enum',
             'options': [{'value': 'true', 'label': 'Vencidas'}]},
        ]

    def count_tareas(self, facets=None, candidates=None, dateFrom='', dateTo='', filterDate=''):
        """ Conteo por fila del menú del buscador: cuántas tareas quedarían con los
        facets actuales más ese candidato. Mismo orden que `candidates`. """
        today = self._today()
        counts = []
        for cand in candidates or []:
            if not isinstance(cand, dict):
                counts.append(0)
                continue
            extra = [{'key': cand.get('key'), 'values': [cand.get('value')], 'exact': cand.get('exact')}]
            counts.append(self.cr.count_documents(
                self._list_match(facets, dateFrom, dateTo, filterDate, extra=extra, today=today)))
        return counts

    def _get_record(self, record_id):
        """ Registro de la tarea, solo si quien llama es su creador o su responsable. """
        oid = self._oid(record_id)
        record = self.cr.find_one({'_id': oid, 'form_id': self.tareas_form,
                                   'deleted_at': {'$exists': False}})
        if not record:
            self._fail('No se encontró la tarea.', 404)
        uid = self._caller_id()
        if record.get('created_by_id') != uid and self._responsible(record.get('answers') or {})['user_id'] != uid:
            self._fail('No tienes acceso a esta tarea.', 403)
        return record

    def get_tarea(self, id=''):
        return {'tarea': self._detail(self._get_record(id))}

    def get_tarea_options(self):
        return {
            'priorities': [{'value': v, 'label': l} for v, l in self.PRIORITIES],
            'statuses': [{'value': v, 'label': l} for v, l in self.STATUSES],
            'transitions': self.TRANSITIONS,
            'users': [{'user_id': u['user_id'], 'name': u['name'], 'email': u['email']}
                      for u in self._employees()],
        }

    # ---- escritura ----

    def _valid_text(self, value, label, required=False):
        value = (value or '').strip() if isinstance(value, str) else ('' if value is None else str(value).strip())
        if required and not value:
            self._fail(f'{label} es obligatorio.')
        return value

    def _valid_priority(self, priority):
        """ Obligatoria: el form Tareas la pide como requerida. """
        priority = (priority or '').strip()
        if not priority:
            self._fail('La prioridad es obligatoria.')
        if priority not in dict(self.PRIORITIES):
            self._fail(f'La prioridad "{priority}" no es válida.')
        return priority

    def _valid_date(self, value):
        value = (value or '').strip() if isinstance(value, str) else ''
        if value and not self.DATE_RE.match(value):
            self._fail('La fecha compromiso debe tener formato AAAA-MM-DD.')
        return value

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

    def _comment(self, text, comment_type, photos=None, files=None):
        f = self.fields
        c = {
            f['comment_text']: text,
            f['comment_author']: self._caller_name(),
            f['comment_user_id']: self._caller_id(),
            f['comment_date']: self._now().strftime('%Y-%m-%d %H:%M:%S'),
            f['comment_type']: comment_type,
        }
        if photos:
            c[f['comment_photos']] = photos
        if files:
            c[f['comment_files']] = files
        return c

    def _patch(self, record, answers):
        """ patch_record reemplaza answers completo (no mergea), así que se manda el
        registro leído con los cambios encima. patch_multi_record no sirve aquí:
        rechaza el grupo Comentarios como lista ("debe ser un diccionario"). """
        full = dict(record.get('answers') or {})
        full.update(answers)
        metadata = self.lkf_api.get_metadata(form_id=self.tareas_form)
        metadata.update({
            'properties': {'device_properties': {
                'System': 'Clave10', 'Process': 'Operaciones', 'Action': 'update_tarea'}},
            'answers': full,
        })
        res = self.lkf_api.patch_record(
            data=metadata, record_id=str(record['_id']), jwt_settings_key=self.JWT_CUENTA)
        if not isinstance(res, dict) or res.get('status_code') not in self.OK_CODES:
            self._fail(f'No se pudo guardar la tarea: {res}', 500)
        return res

    def create_tarea(self, title='', description='', responsible=None, due_date='',
                     priority='', evidences=None, photos=None):
        f = self.fields
        self._caller_id()
        title = self._valid_text(title, 'El título', required=True)
        emp = self._valid_responsible(responsible)
        answers = {
            f['title']: title,
            f['status']: 'pendiente',
            f['origin_type']: 'manual',
        }
        answers.update(self._responsible_answer(emp))
        description = self._valid_text(description, 'La descripción')
        if description:
            answers[f['description']] = description
        due_date = self._valid_date(due_date)
        if due_date:
            answers[f['due_date']] = due_date
        answers[f['priority']] = self._valid_priority(priority)
        evs = self._valid_evidences(evidences)
        if evs:
            answers[f['evidences']] = evs
        pics = self._valid_evidences(photos)
        if pics:
            answers[f['photos']] = pics
        metadata = self.lkf_api.get_metadata(form_id=self.tareas_form)
        metadata.update({
            'properties': {'device_properties': {
                'System': 'Clave10', 'Process': 'Operaciones', 'Action': 'create_tarea'}},
            'answers': answers,
        })
        # Con el JWT del usuario (default): created_by_* = quien da de alta.
        res = self.lkf_api.post_forms_answers(metadata)
        if not isinstance(res, dict) or res.get('status_code') not in self.OK_CODES:
            self._fail(f'No se pudo crear la tarea: {res.get("json") if isinstance(res, dict) else res}', 500)
        data = res.get('json') or {}
        record_id = data.get('id') or data.get('_id')
        folio = data.get('folio')
        if record_id and not folio:
            rec = self.cr.find_one({'_id': ObjectId(record_id)}, {'folio': 1}) or {}
            folio = rec.get('folio')
        return {'id': record_id, 'folio': folio}

    def update_tarea(self, id='', title=None, description=None, responsible=None,
                     due_date=None, priority=None, evidences=None, photos=None):
        f = self.fields
        record = self._get_record(id)
        a = record.get('answers') or {}
        status = a.get(f['status']) or 'pendiente'
        answers = {}
        if title is not None:
            answers[f['title']] = self._valid_text(title, 'El título', required=True)
        if description is not None:
            answers[f['description']] = self._valid_text(description, 'La descripción')
        if due_date is not None:
            answers[f['due_date']] = self._valid_date(due_date)
        if priority is not None:
            answers[f['priority']] = self._valid_priority(priority)
        if evidences is not None:
            answers[f['evidences']] = self._valid_evidences(evidences)
        if photos is not None:
            answers[f['photos']] = self._valid_evidences(photos)
        if responsible is not None:
            emp = self._valid_responsible(responsible)
            current = self._responsible(a)
            if emp['user_id'] != current['user_id']:
                if status not in self.OPEN_STATUSES:
                    self._fail('Solo se puede reasignar una tarea Pendiente o En proceso.', 409)
                answers.update(self._responsible_answer(emp))
                comments = list(a.get(f['comments']) or [])
                comments.append(self._comment(
                    f"Responsable: {current['name'] or 'sin responsable'} → {emp['name']}",
                    self.COMMENT_SYSTEM))
                answers[f['comments']] = comments
        if answers:
            self._patch(record, answers)
        return {'id': str(record['_id'])}

    def change_status(self, id='', status=''):
        f = self.fields
        record = self._get_record(id)
        a = record.get('answers') or {}
        current = a.get(f['status']) or 'pendiente'
        status = (status or '').strip()
        if status not in self.TRANSITIONS:
            self._fail(f'El estatus "{status}" no es válido.')
        labels = self._labels(self.STATUSES)
        if status == current:
            # Pasa cuando otra persona ya la movió y este panel estaba viejo.
            self._fail(f'La tarea ya está {labels[current]}.', 409)
        if status not in self.TRANSITIONS[current]:
            self._fail(f'No se puede pasar de {labels[current]} a {labels[status]}.', 409)
        comments = list(a.get(f['comments']) or [])
        comments.append(self._comment(f'Estatus: {labels[current]} → {labels[status]}', self.COMMENT_SYSTEM))
        answers = {f['status']: status, f['comments']: comments}
        if status in self.CLOSED_STATUSES:
            answers[f['closed_at']] = self._today()
        else:
            # Reabrir (completada -> en_proceso) limpia la fecha de cierre.
            answers[f['closed_at']] = ''
        self._patch(record, answers)
        return {'id': str(record['_id']), 'status': status}

    def add_comment(self, id='', text='', photos=None, files=None):
        """ Comentario de usuario: texto y/o multimedia (fotos; video, audio y
        documentos van en archivos). Vacío del todo se rechaza. """
        f = self.fields
        text = self._valid_text(text, 'El comentario')
        pics = self._valid_evidences(photos)
        docs = self._valid_evidences(files)
        if not (text or pics or docs):
            self._fail('El comentario necesita texto o un archivo.')
        record = self._get_record(id)
        comments = list((record.get('answers') or {}).get(f['comments']) or [])
        comments.append(self._comment(text, self.COMMENT_USER, pics, docs))
        self._patch(record, {f['comments']: comments})
        return {'id': str(record['_id'])}

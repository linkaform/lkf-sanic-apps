# -*- coding: utf-8 -*-
"""Sincronización entre cuentas de Contratistas (cliente <-> contratista).

Diseño de la junta del 2026-12-03: el mismo registro vive en la cuenta del
cliente y en la del contratista con el MISMO ObjectID.

Cada cuenta escribe SOLO en su BD. Para cambiar algo en la otra cuenta se le
pide: se corre su script `sync_sdk.py` con el usuario de relación que esa
cuenta creó para nosotros (forma Conexiones). Allá Sanic recibe el JWT de ese
usuario, busca su Conexión Aceptada, valida que el registro sea de esa
relación y escribe con la API key de su propia cuenta (`sync_yo`).

Probado contra la API (pruebas del paso 0 y del 12-04):
- POST a form_answer con "id" crea el registro con ese ObjectID; repetirlo
  responde 400 code 8 y ahí se actualiza con PATCH (upsert).
- Un usuario sin el script compartido recibe 401 del runner; compartido con
  `can_read_item`, lo corre y el script recibe su JWT (user_id, parent_id).
- Sanic lee Mongo directo: los permisos por registro de LinkaForm no aplican,
  así que el aislamiento lo hace este módulo (`sync_recibir`).

Conexión por relación, en cada cuenta: rol_local (Cliente / Contratista),
cuenta_remota, usuario_entrante_id (quien nos llama), usuario_saliente +
api_key_saliente cifrada (con quien llamamos). Cifrado: Fernet con una llave
sacada de la APIKEY de esta cuenta (cada cuenta cifra lo suyo; no hay llave
compartida que configurar). Si la APIKEY de la cuenta cambia, sus conexiones
se tienen que volver a conectar.

Pruebas locales: LKF_SYNC_RUN_URLS = {"<cuenta>": "<url scripts/run del
miniback de esa cuenta>"} manda la llamada por nombre de script en vez de
script_id.
"""
import base64
import contextvars
import hashlib
import json
import os
import threading
import time

import requests
from bson import ObjectId
from linkaform_api import lkf_models, utils

from .candado_procesos import CandadoProcesos
from .contratistas_sync_cola import ColaSyncMixin

AMBITOS_DOC = ["Empresa", "Persona", "Equipo"]
ROLES = ["Cliente", "Contratista"]
ESTADOS_CONEXION = ["Invitada", "Aceptada", "Suspendida", "Solicitud pendiente", "Cancelada"]
SCRIPT_SYNC = "sync_sdk.py"


def label(opciones, valor):
    from .contratistas_contratos import label as _label
    return _label(opciones, valor)


def _opt(texto):
    from .contratistas_contratos import opt
    return opt(texto)


PROPS = {
    "device_properties": {
        "System": "Script",
        "Module": "Accesos",
        "Process": "Contratistas · sincronización",
        "File": "accesos/contratistas_sync.py",
    }
}

ID_NO_UNICO = 8

# Los sync de documentos corren en un hilo para no tener al usuario esperando a
# la otra cuenta (cada llamada por el runner tarda 10-20 s y Sanic corta a los
# 60 s). Un candado los pone en fila: el estado que llega es el último que se leyó.
_SYNC_FILA = CandadoProcesos("sync_fila")

# Datos de identidad y conexión que nunca se heredan de la config global.
_PROPIOS = (
    "USERNAME", "APIKEY", "API_KEY", "PASS", "JWT_KEY", "APIKEY_JWT_KEY",
    "USER_ID", "ACCOUNT_ID", "USER", "MONGODB_USER", "MONGODB_PASSWORD",
    "MONGO_URI", "MONGO_CR",
)


def detalle_error(j, texto=""):
    """Mensaje legible de la respuesta de error de la otra cuenta: el de su
    LKFException (`error.exception.msg`) si viene, si no lo que traiga."""
    err = (j or {}).get("error") or (j or {}).get("exception")
    exc = err.get("exception", err) if isinstance(err, dict) else None
    msg = exc.get("msg") if isinstance(exc, dict) else None
    if msg:
        return " ".join(str(m) for m in (msg if isinstance(msg, list) else [msg]))
    return str(err or texto[:300])


# Límites de lo que manda la otra cuenta (mismo tope que comment_documento).
MAX_COMENTARIO = 2000
MAX_COMENTARIOS = 500


def _juntar_comentarios(f, mios, llegan, cliente_id=None):
    """Hilo de comentarios de las dos cuentas, sin repetir y en orden. De lo que
    llega solo se toman autor, fecha y texto, recortados. `cliente_id`: quién los
    manda, para no reenviárselos a otro cliente."""
    def limpio(c):
        topes = (("comentario_autor", 200), ("comentario_fecha", 40), ("comentario_texto", MAX_COMENTARIO))
        return {f[k]: str(c.get(f[k]) or "")[:n] for k, n in topes}

    def clave(c):
        return (c.get(f["comentario_autor"]), c.get(f["comentario_fecha"]), c.get(f["comentario_texto"]))

    out = [c for c in (mios or []) if isinstance(c, dict)]
    vistos = {clave(c) for c in out}
    # Lo de la otra cuenta nunca desplaza lo propio: solo entra hasta el tope.
    for c in (limpio(c) for c in (llegan or []) if isinstance(c, dict)):
        if len(out) >= MAX_COMENTARIOS:
            break
        if clave(c) not in vistos:
            vistos.add(clave(c))
            out.append({**c, f["comentario_cliente_id"]: cliente_id} if cliente_id else c)
    return out


def _huellas_comentarios(f, comentarios):
    """Huella corta de cada comentario, para comparar el hilo de las dos cuentas
    sin mandar los textos. Recorta igual que _juntar_comentarios."""
    topes = (("comentario_autor", 200), ("comentario_fecha", 40), ("comentario_texto", MAX_COMENTARIO))
    return [hashlib.sha256("|".join(str(c.get(f[k]) or "")[:n].strip() for k, n in topes).encode()).hexdigest()[:16]
            for c in comentarios or [] if isinstance(c, dict)]


class SyncError(Exception):
    """`status`: código HTTP con el que respondió la otra cuenta (None si no
    hubo respuesta HTTP). `red`: no hubo respuesta (error de red o timeout)."""

    def __init__(self, msg, res=None, status=None, red=False):
        super().__init__(msg)
        self.res = res
        self.status = status
        self.red = red


# Esperas antes de cada reintento de una sync en fondo (hasta 3 reintentos):
# 2.5 min de espera más lo que tarde cada intento (hasta 180 s si es timeout).
# Lo que ni así llega lo cuadra la corrida diaria (diaria_reenvio_documentos).
ESPERAS_REINTENTO = (5, 30, 120)


# LinkaForm, cuando alguien más está escribiendo ese registro (dos clientes que
# deciden a la vez): se libera en segundos.
OCUPADO = "Another request is using the form answer record"


def _reintentable(e):
    """Solo se reintenta lo pasajero: la otra cuenta no respondió o respondió con
    5xx, o el registro estaba ocupado. Un 4xx (la otra cuenta lo rechazó) o un error
    de aquí no cambia por volver a intentarlo."""
    return (isinstance(e, SyncError) and (e.red or (e.status or 0) >= 500)) or OCUPADO in str(e)


def _detalle(res):
    """Para el mensaje: solo dice cuando el registro estaba ocupado (_reintentable)."""
    return f": {OCUPADO}" if OCUPADO in str(res) else ""


def _es_rechazo(e):
    """La otra cuenta contestó que no (4xx de su Sanic): insistir no lo cambia. El
    runner de LinkaForm responde 400 cada vez que el script truena, también si allá
    Sanic está apagado; el status de Sanic viene en el cuerpo (raise_for_error)."""
    if not isinstance(e, SyncError) or not isinstance(e.res, dict):
        return False
    err = e.res.get("error") or e.res.get("exception")
    exc = err.get("exception", err) if isinstance(err, dict) else None
    status = exc.get("status_code") if isinstance(exc, dict) else None
    return str(status).isdigit() and 400 <= int(status) < 500 and int(status) not in (408, 429)


def _sin_servicio(e):
    """La otra cuenta no está (red, timeout o gateway): el cuadre diario se corta.
    Un 500 puede ser el rechazo de un solo documento y no corta."""
    return isinstance(e, SyncError) and (e.red or e.status in (502, 503, 504))


# Pausa entre documentos del cuadre: suelta la fila el tiempo suficiente para que
# entre la sync de un usuario que la esperaba (el candado no respeta turno).
PAUSA_CUADRE = 0.2

# Documentos por llamada cuando el cliente acepta lotes: entre 1 y 2 s cada uno,
# lejos de los 60 s en que Sanic corta la petición.
LOTE_DOCUMENTOS = 10

# El JWT de LinkaForm dura 60 días y nadie lo renueva: se vuelve a entrar antes.
VIDA_SESION = 12 * 3600


# ------------------------------------------------------------------ cifrado

def _fernet(secreto, uso):
    from cryptography.fernet import Fernet

    if not secreto:
        raise SyncError("Falta el secreto para cifrar las credenciales de la conexión.")
    llave = hashlib.sha256(f"clave10-sync:{uso}:{secreto}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(llave))


def sync_cifrar(texto, secreto, uso):
    return _fernet(secreto, uso).encrypt(str(texto).encode()).decode()


def sync_descifrar(texto, secreto, uso, error="Las credenciales de la conexión no se pudieron descifrar."):
    from cryptography.fernet import InvalidToken

    try:
        return _fernet(secreto, uso).decrypt(str(texto).encode()).decode()
    except (InvalidToken, ValueError, TypeError):
        raise SyncError(error)


# ---------------------------------------------------------- escribir en mi BD

class _Settings:
    """settings con config propio; lo demás (MONGODB_URI, etc.) del original."""

    def __init__(self, base, config):
        self._base = base
        self.config = config

    def __getattr__(self, name):
        return getattr(self._base, name)


class SyncRemoto:
    """SDK con una identidad fija (usuario + API key), no la del JWT de la
    request: la config global (JWTAwareConfig) resuelve JWT_KEY contra el JWT en
    curso y escribiría como el usuario que llamó. Se usa para que la cuenta
    escriba en su propia BD lo que le pidió la otra (`sync_yo`)."""

    def __init__(self, base_settings, username, api_key):
        config = {k: v for k, v in dict(base_settings.config).items() if k not in _PROPIOS}
        config.update({
            "USERNAME": username,
            "APIKEY": api_key,
            "API_KEY": api_key,
            "IS_USING_APIKEY": True,
            "JWT_KEY": False,
        })
        self.settings = _Settings(base_settings, config)
        self.api = utils.Cache(self.settings)
        user = self.api.get_jwt(api_key=api_key, get_user=True)
        if not isinstance(user, dict) or not user.get("jwt"):
            raise SyncError(f"No se pudo entrar a la cuenta con {username}", user)
        account_id = user["user"]["parent_info"]["id"]
        config.update({
            "JWT_KEY": user["jwt"],
            "APIKEY_JWT_KEY": user["jwt"],
            "USER_ID": user["user"]["id"],
            "ACCOUNT_ID": account_id,
            "USER": user["user"],
            "MONGODB_USER": f"account_{account_id}",
        })
        self.account_id = account_id
        self.lkm = lkf_models.LKFModules(self.settings, lkf_api=self.api)

    def _metadata(self, form_id, answers, accion):
        md = self.api.get_metadata(form_id=form_id)
        props = {"device_properties": {**PROPS["device_properties"], "Action": accion}}
        md.update({"properties": props, "answers": answers})
        return md

    def upsert(self, form_id, record_id, answers, accion="sync"):
        """Crea el registro con ese ObjectID o, si ya existe, lo reemplaza
        (patch_record no mergea: `answers` va completo)."""
        record_id = str(record_id)
        md = self._metadata(form_id, answers, accion)
        md["id"] = record_id
        res = self.api.post_forms_answers(md)
        if res.get("status_code") in (200, 201, 202):
            return "creado"
        if (res.get("json") or {}).get("code") != ID_NO_UNICO:
            raise SyncError(f"No se pudo crear {record_id} en la cuenta {self.account_id}{_detalle(res)}", res)
        res = self.api.patch_record(data=self._metadata(form_id, answers, accion), record_id=record_id)
        if res.get("status_code") not in (200, 201, 202):
            raise SyncError(f"No se pudo actualizar {record_id} en la cuenta {self.account_id}{_detalle(res)}", res)
        return "actualizado"

    def reemplazar(self, form_id, record_id, answers, accion="sync"):
        """PATCH de un registro que ya existe aquí (`answers` va completo)."""
        res = self.api.patch_record(data=self._metadata(form_id, answers, accion), record_id=str(record_id))
        if res.get("status_code") not in (200, 201, 202):
            raise SyncError(f"No se pudo actualizar {record_id} en la cuenta {self.account_id}{_detalle(res)}", res)

    def borrar(self, record_ids):
        ids = [str(i) for i in record_ids]
        if ids:
            self.api.patch_record_list({"deleted_objects": [f"/api/infosync/form_answer/{i}/" for i in ids]})


# ------------------------------------------------------ pedirle a la otra cuenta

class LlamadaRemota:
    """Corre una operación de `sync_sdk.py` en la otra cuenta con el usuario
    saliente de la Conexión."""

    def __init__(self, base_settings, cuenta, username, api_key):
        c = base_settings.config
        self.cuenta = str(cuenta)
        self.username = username
        self.api_key = api_key
        self.base = f"{c.get('PROTOCOL') or 'https'}://{c.get('HOST') or 'app.linkaform.com'}/api"
        self._jwt = None
        self._jwt_vence = float("inf")
        self._user_id = None
        self._script_id = None

    def _login(self):
        if not self._jwt or time.monotonic() > self._jwt_vence:
            r = self._http(requests.post, f"{self.base}/infosync/user_admin/login/",
                           json={"username": self.username, "api_key": self.api_key}, timeout=60)
            try:
                j = r.json() if r.content else {}
            except ValueError:
                j = {}
            if r.status_code != 200 or not j.get("jwt"):
                raise SyncError(f"La cuenta {self.cuenta} no dejó entrar al usuario {self.username} "
                                f"(HTTP {r.status_code}, code {j.get('code')})", status=r.status_code)
            self._jwt = j["jwt"]
            self._jwt_vence = time.monotonic() + VIDA_SESION
            self._user_id = ((j.get("user") or {}).get("id"))
        return self._jwt

    def _id_del_script(self):
        """script_id de sync_sdk.py en la otra cuenta (el runner de prod corre por
        id). Solo aparece si allá nos lo compartieron."""
        if not self._script_id:
            jwt = self._login()
            r = self._http(requests.get, f"{self.base}/infosync/user_admin/{self._user_id}/scripts/?limit=0",
                           headers={"Authorization": f"Bearer {jwt}"}, timeout=60)
            if r.status_code >= 500:
                raise SyncError(f"La cuenta {self.cuenta} no respondió la lista de scripts (HTTP {r.status_code})",
                                status=r.status_code)
            for o in (r.json() if r.status_code == 200 else {}).get("objects", []):
                if o.get("name") == SCRIPT_SYNC:
                    self._script_id = o.get("id")
            if not self._script_id:
                raise SyncError(f"La cuenta {self.cuenta} no tiene {SCRIPT_SYNC} compartido con {self.username}",
                                status=r.status_code)
        return self._script_id

    def _http(self, metodo, url, **kw):
        """requests.get/post; si la otra cuenta no responde (red o timeout) sale
        como SyncError(red=True) para que la sync en fondo lo reintente."""
        try:
            return metodo(url, **kw)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise SyncError(f"La cuenta {self.cuenta} no respondió: {e}", red=True)

    def llamar(self, op, payload):
        con_sesion_previa = bool(self._jwt)
        try:
            return self._llamar(op, payload)
        except SyncError as e:
            if e.status != 401 or not con_sesion_previa:
                raise
            self._jwt = None  # la sesión guardada ya no sirve: se entra otra vez
            return self._llamar(op, payload)

    def _llamar(self, op, payload):
        jwt = self._login()
        locales = json.loads(os.environ.get("LKF_SYNC_RUN_URLS") or "{}")
        if locales.get(self.cuenta):
            url, body = locales[self.cuenta], {"script_name": SCRIPT_SYNC}
        else:
            url, body = f"{self.base}/infosync/scripts/run/", {"script_id": self._id_del_script()}
        body.update({"option": op, **payload})
        r = self._http(requests.post, url, json=body, headers={"Authorization": f"Bearer {jwt}"}, timeout=180)
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code >= 400 or not j.get("success", True) or j.get("error"):
            raise SyncError(f"La cuenta {self.cuenta} rechazó {op}: {detalle_error(j, r.text)[:400]}", j,
                            status=r.status_code)
        data = ((j.get("response") or {}).get("data")) if "response" in j else j.get("data")
        if isinstance(data, dict) and data.get("error"):  # opción que el script no conoce
            raise SyncError(f"La cuenta {self.cuenta} rechazó {op}: {str(data['error'])[:300]}", j)
        return data


# ---------------------------------------------------------------------- mixin

class SyncContratosMixin(ColaSyncMixin):
    """Se mezcla en Accesos junto con ContratosMixin (usa sus helpers _ctr_*)."""

    # ------------------------------------------------------------ conexiones

    def sync_mi_cuenta(self):
        u = self.user or {}
        return str(self.settings.config.get("ACCOUNT_ID") or u.get("parent_id") or "")

    def sync_conexion(self, relacion_id, rol=None, estados=("Aceptada",)):
        """Conexión Aceptada de la relación (answers + _id), o None. `rol` = el
        rol de ESTA cuenta en la relación."""
        if not (relacion_id and getattr(self, "CONEXIONES_FORM", None)):
            return None
        fx = self.ctr_f["conexiones_entre_cuentas"]
        match = {f"answers.{fx['relacion_id']}": str(relacion_id),
                 f"answers.{fx['estado']}": {"$in": [_opt(e) for e in estados]}}
        if rol:
            match[f"answers.{fx['rol_local']}"] = _opt(rol)
        return self._ctr_find(self.CONEXIONES_FORM, match, one=True)

    def sync_es_espejo(self, contrato_answers):
        """True si el contrato llegó de la cuenta del cliente (ésta es la del
        contratista): ahí manda el cliente. Con la conexión suspendida lo sigue
        siendo: se conserva lo último que mandó."""
        fc = self.ctr_f["contratos_de_servicio"]
        return bool(self.sync_conexion((contrato_answers or {}).get(fc["relacion_id"]), "Contratista",
                                       ("Aceptada", "Suspendida")))

    def sync_llamar(self, conexion, op, payload):
        fx = self.ctr_f["conexiones_entre_cuentas"]
        a = conexion.get("answers") or {}
        cache = self.__dict__.setdefault("_sync_llamadas", {})
        key = str(conexion["_id"])
        if key not in cache:
            cache[key] = LlamadaRemota(self.settings, a.get(fx["cuenta_remota"]), a.get(fx["usuario_saliente"]),
                                       self.sync_leer_api_key(a.get(fx["api_key_saliente"])))
        return cache[key].llamar(op, {"relacion_id": a.get(fx["relacion_id"]), **payload})

    def sync_guardar_api_key(self, api_key):
        """Cifra con la APIKEY de esta cuenta lo que se guarda en la Conexión."""
        return sync_cifrar(api_key, self.settings.config.get("APIKEY"), "guardado")

    def sync_leer_api_key(self, cifrada):
        return sync_descifrar(cifrada, self.settings.config.get("APIKEY"), "guardado",
                              "La API key de la conexión no se pudo descifrar (¿cambió la APIKEY de la cuenta?). "
                              "Hay que volver a conectar.")

    def sync_yo_remoto(self):
        """SDK de ESTA cuenta con su API key (no con el JWT de quien llamó)."""
        if time.monotonic() > self.__dict__.get("_sync_yo_vence", float("inf")):
            self.__dict__.pop("_sync_yo_remoto", None)
            self.__dict__.pop("_sync_yo", None)
        remoto = self.__dict__.get("_sync_yo_remoto")
        if remoto is None:
            c = self.settings.config
            remoto = self.__dict__["_sync_yo_remoto"] = SyncRemoto(self.settings, c.get("USERNAME"), c.get("APIKEY"))
            self.__dict__["_sync_yo_vence"] = time.monotonic() + VIDA_SESION
        return remoto

    def sync_yo(self):
        """Este servicio escribiendo como la cuenta: para correr aquí la lógica de
        contratos y documentos que pidió la otra cuenta."""
        remoto = self.sync_yo_remoto()  # primero: si su sesión venció, quita también este servicio
        yo = self.__dict__.get("_sync_yo")
        if yo is None:
            yo = self.__dict__["_sync_yo"] = type(self)(remoto.settings)
        return yo

    # --------------------------------------------------- lado que pide (salida)

    def sync_contrato_a_contratista(self, contrato_id):
        """Manda el contrato (con su relación y la empresa del cliente) a la
        cuenta del contratista, donde nace Pendiente. Regresa la cuenta o None."""
        fc = self.ctr_f["contratos_de_servicio"]
        contrato = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        a = contrato.get("answers") or {}
        con = self.sync_conexion(a.get(fc["relacion_id"]), "Cliente")
        if not con:
            return None
        relacion = self._ctr_get(self.RELACIONES_FORM, a.get(fc["relacion_id"]))
        cliente = self._ctr_get(self.EMPRESAS_FORM, a.get(fc["cliente_id"]))
        reg = lambda r: {"id": str(r["_id"]), "answers": r.get("answers") or {}}  # noqa: E731
        self.sync_llamar(con, "contrato", {"contrato": reg(contrato), "relacion": reg(relacion),
                                           "empresa_cliente": reg(cliente)})
        self.sync_cumplimiento_a_contratista(contrato_id)
        return (con.get("answers") or {}).get(self.ctr_f["conexiones_entre_cuentas"]["cuenta_remota"])

    # Lo que el cliente manda del contrato además de las filas.
    _SYNC_CAMPOS_CONTRATO = ("estatus", "cumplimiento_pct", "cumplimiento_contrato_pct",
                             "cumplimiento_empleados_pct", "cumplimiento_periodicos_pct")

    def sync_cumplimiento_seguro(self, contrato_id):
        """sync_cumplimiento_a_contratista sin tumbar al motor si la otra cuenta falla."""
        try:
            return self.sync_cumplimiento_a_contratista(contrato_id)
        except Exception as e:  # noqa: BLE001
            print(f"[sync] cumplimiento de {contrato_id} no se pudo mandar: {e}")
            return {"error": str(e)[:300], **({} if _es_rechazo(e) else {"pasajero": True})}

    def sync_cumplimiento_a_contratista(self, contrato_id):
        """Manda las filas de cumplimiento del contrato, su estatus y sus %."""
        fc = self.ctr_f["contratos_de_servicio"]
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        contrato = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        if not contrato:
            return None
        a = contrato.get("answers") or {}
        con = self.sync_conexion(a.get(fc["relacion_id"]), "Cliente")
        if not con:
            return None
        filas = [{"id": str(r["_id"]), "answers": r.get("answers") or {}}
                 for r in self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{fcu['contrato_id']}": str(contrato_id)})]
        campos = {k: a.get(fc[k]) for k in self._SYNC_CAMPOS_CONTRATO}
        return self.sync_llamar(con, "cumplimiento", {"contrato_id": str(contrato_id), "filas": filas,
                                                      "campos": campos})

    def aceptar_contrato(self, contrato_id):
        """El contratista acepta un contrato Pendiente. El estatus nuevo lo decide
        la cuenta del cliente (tiene los requerimientos): primero allá; si falla,
        aquí sigue Pendiente y se puede reintentar."""
        from .contratistas_contratos import ESTATUS_MANUAL_TODOS

        rec = self._ctr_contrato_visible(contrato_id)
        f = self.ctr_f["contratos_de_servicio"]
        a = rec.get("answers") or {}
        if label(ESTATUS_MANUAL_TODOS, a.get(f["estatus_manual"])) != "Pendiente":
            self._ctr_error("El contrato no está pendiente de aceptar.", 409)
        if self.ctr_empresa_activa_id() != str(a.get(f["contratista_id"]) or ""):
            self._ctr_error("Solo el contratista puede aceptar el contrato.", 403)
        con = self.sync_conexion(a.get(f["relacion_id"]), "Contratista")
        if not con:
            self._ctr_error("Este contrato no tiene una conexión aceptada con la cuenta del cliente.", 409)
        try:
            del_cliente = self.sync_llamar(con, "aceptar_contrato", {"contrato_id": str(contrato_id)}) or {}
        except SyncError as e:
            self._ctr_error(f"No se pudo aceptar en la cuenta del cliente: {e}", 502)

        extra = [("Estatus", "Contrato aceptado por el contratista",
                  {"estatus_manual": "Pendiente"}, {"estatus_manual": None})]
        out = self._ctr_guardar_cambio(rec, {f["estatus_manual"]: None}, "aceptar_contrato", eventos_extra=extra)
        estatus = del_cliente.get("estatus")
        if estatus and out.get("estatus") != estatus:
            a = {**(self._ctr_get(self.CONTRATOS_FORM, contrato_id).get("answers") or {}), f["estatus"]: _opt(estatus)}
            self._ctr_patch(self.CONTRATOS_FORM, contrato_id, a, "aceptar_contrato")
            out = self.ctr_contrato_out(self._ctr_get(self.CONTRATOS_FORM, contrato_id))
        return out

    # Personal del contrato (contratista -> cliente). En un contrato con
    # conexión, quién lo cubre lo decide el contratista: manda sus renglones de
    # empleados y una copia mínima de cada empleado (mismo ObjectID) para que el
    # motor del cliente le pida sus documentos. Los activos van solo como
    # renglón del contrato, con su foto: el cliente no guarda su registro.

    _SYNC_CAMPOS_EMPLEADO = ("worker_name", "curp", "rfc", "nss", "picture", "estatus_dentro_empresa")

    def sync_personal_a_cliente(self, contrato_id):
        """Manda los empleados del contrato a la cuenta del cliente. None si el
        contrato no llegó de un cliente conectado."""
        fc = self.ctr_f["contratos_de_servicio"]
        contrato = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        if not contrato:
            return None
        a = contrato.get("answers") or {}
        con = self.sync_conexion(a.get(fc["relacion_id"]), "Contratista")
        if not con:
            return None
        # Lo que ya subí y este cliente ahora pide; se manda en su propio paso, al terminar este.
        nuevos = self._sync_seguro(self.sync_compartir_relacion, str(a.get(fc["relacion_id"]) or ""))
        nuevos = nuevos if isinstance(nuevos, list) else []
        emp = self.Employee
        ef = emp.employee_fields
        renglones = a.get(fc["empleados"]) or []
        personas = []
        for eid in dict.fromkeys(str(r.get(fc["empleado_id"]) or "") for r in renglones):
            e = self._ctr_get(emp.EMPLEADOS, eid) if eid else None
            if e:
                ea = e.get("answers") or {}
                personas.append({"id": eid, "answers": {ef[k]: ea.get(ef[k]) for k in self._SYNC_CAMPOS_EMPLEADO
                                                        if ea.get(ef[k]) not in (None, "", [])}})
        fd = self.ctr_f["documentos_de_cumplimiento"]
        activos = [str(g.get(fc["activo_id"])) for g in a.get(fc["activos"]) or [] if g.get(fc["activo_id"])]
        docs, dueno_activo = {}, {}
        if (personas or activos) and self.DOCUMENTOS_FORM:
            for d in self._ctr_find(self.DOCUMENTOS_FORM, {
                    f"answers.{fd['dueno_empresa_id']}": str(a.get(fc["contratista_id"]) or ""),
                    f"answers.{fd['compartido_con']}.{fd['compartido_con_id']}": str(a.get(fc["cliente_id"]) or ""),
                    "$or": [{f"answers.{fd['dueno_empleado_id']}": {"$in": [x["id"] for x in personas]}},
                            {f"answers.{fd['dueno_equipo_id']}": {"$in": activos}}]}):
                da = d.get("answers") or {}
                docs[str(d["_id"])] = len(da.get(fd["versiones"]) or [])
                dueno_activo[str(d["_id"])] = str(da.get(fd["dueno_equipo_id"]) or "")
        res = self.sync_llamar(con, "personal", {"contrato_id": str(contrato_id), "empleados": renglones,
                                                 "personas": personas, "activos": a.get(fc["activos"]) or [],
                                                 "documentos": list(docs)})
        # Los documentos que subió antes de ligarlos no pudieron llegar: se manda lo
        # que allá falta. Reenviar todos tenía la fila ocupada minutos en cada cambio.
        resp = res if isinstance(res, dict) else {}
        alla, aceptados = resp.get("documentos"), resp.get("activos")
        faltan = []
        for documento_id, versiones in docs.items():
            activo = dueno_activo[documento_id]
            if documento_id in nuevos or isinstance(aceptados, list) and activo in activos and activo not in aceptados:
                continue  # el contrato ya no pide ese tipo de activo: allá rechazan sus documentos
            # Un cliente con una versión anterior no contesta qué tiene: van todos.
            if not isinstance(alla, dict) or self._sync_le_falta(versiones, alla.get(documento_id)):
                faltan.append(documento_id)
        if resp.get("lote"):
            self._sync_documentos_en_lote(con, faltan)
        else:
            for documento_id in faltan:
                self._sync_seguro(self.sync_documento, documento_id, solo=con)
        return res

    def _sync_documentos_en_lote(self, con, ids, borrar=()):
        """Manda varios documentos por llamada a un cliente que acepta lotes, que
        recalcula una sola vez. Regresa cuántos entraron; el que allá rechazan no
        detiene a los demás. Si la otra cuenta no responde, lanza SyncError."""
        partes = [(i, False) for i in ids] + [(i, True) for i in borrar]
        bien = 0
        para = self._eqv_answers_para(self._sync_relacion_de(con)) if ids else None
        for n in range(0, len(partes), LOTE_DOCUMENTOS):
            lote = []
            for documento_id, quitar in partes[n:n + LOTE_DOCUMENTOS]:
                rec = None if quitar else self._ctr_get(self.DOCUMENTOS_FORM, documento_id)
                if quitar or rec:
                    lote.append({"documento_id": documento_id, "borrar": quitar,
                                 "answers": para(rec.get("answers")) if rec else {}})
            if not lote:
                continue
            res = (self.sync_llamar(con, "documento", {"lote": lote}) or {}).get("lote") or {}
            for documento_id, r in res.items():
                if r.get("error"):
                    print(f"[sync] {documento_id} no entró en la otra cuenta: {r['error']}", flush=True)
                else:
                    bien += 1
        return bien

    def _sync_relacion_de(self, con):
        return str((con.get("answers") or {}).get(self.ctr_f["conexiones_entre_cuentas"]["relacion_id"]) or "")

    def sync_mandar_documentos(self, por_relacion):
        """Contratista: manda en segundo plano esos documentos ({relacion_id: [ids]}) a su cliente."""
        self._sync_en_fondo(*[(self.sync_documentos_relacion, (rid, ",".join(ids[n:n + LOTE_DOCUMENTOS])), {})
                              for rid, ids in por_relacion.items() for n in range(0, len(ids), LOTE_DOCUMENTOS)])

    def sync_documentos_relacion(self, relacion_id, ids):
        """Contratista: manda esos documentos (ids separados por coma) a ese cliente."""
        con = self.sync_conexion(relacion_id, "Contratista")
        ids = [i for i in str(ids).split(",") if i]
        if not con or not ids:
            return None
        if (self.sync_llamar(con, "ping", {}) or {}).get("lote"):
            return self._sync_documentos_en_lote(con, ids)
        for documento_id in ids:
            try:
                self.sync_documento(documento_id, solo=con)
            except SyncError as e:  # el que allá rechazan no detiene a los demás
                if not _es_rechazo(e):
                    raise
                print(f"[sync] {documento_id} no entró en la otra cuenta: {e}", flush=True)
        return len(ids)

    def sync_compartir_relacion(self, relacion_id):
        """Contratista: deja mis documentos como los pide hoy ese cliente y se los manda.
        Si falla a la mitad, lo ya cambiado se manda y el resto se toma al repetirlo."""
        yo, ids = self.sync_yo(), []
        try:
            for documento_id in yo._eqv_aplicar(relacion_id):
                ids.append(documento_id)
        finally:
            if ids and self.sync_conexion(relacion_id, "Contratista"):
                self.sync_mandar_documentos({relacion_id: ids})
            elif ids:  # el cliente está en esta misma cuenta
                fr = self.ctr_f["relaciones_entre_empresas"]
                ra = (self._ctr_get(self.RELACIONES_FORM, relacion_id) or {}).get("answers") or {}
                yo._doc_recalcular(str(ra.get(fr["contratista_id"]) or ""), {str(ra.get(fr["cliente_id"]) or "")})
        return ids

    @staticmethod
    def _sync_le_falta(versiones, suyas):
        """¿Al cliente le falta mi documento? `suyas`: sus versiones, None si no lo
        tiene, "borrado" si allá lo borraron (no se vuelve a mandar)."""
        return suyas is None or (suyas != "borrado" and versiones > int(suyas))

    def ligar_contrato_empleado(self, empleado_id, contrato_id, perfiles):
        out = super().ligar_contrato_empleado(empleado_id, contrato_id, perfiles)
        self._sync_en_fondo((self.sync_personal_a_cliente, (str(contrato_id),), {}))
        return out

    def editar_perfiles_contrato_empleado(self, empleado_id, contrato_id, perfiles):
        out = super().editar_perfiles_contrato_empleado(empleado_id, contrato_id, perfiles)
        self._sync_en_fondo((self.sync_personal_a_cliente, (str(contrato_id),), {}))
        return out

    def remover_contrato_empleado(self, empleado_id, contrato_id):
        out = super().remover_contrato_empleado(empleado_id, contrato_id)
        self._sync_en_fondo((self.sync_personal_a_cliente, (str(contrato_id),), {}))
        return out

    def ligar_activos_contrato(self, contrato_id, equipo_id, activo_ids):
        out = super().ligar_activos_contrato(contrato_id, equipo_id, activo_ids)
        self._sync_en_fondo((self.sync_personal_a_cliente, (str(contrato_id),), {}))
        return out

    def _cact_refrescar(self, activo_id):
        contratos = super()._cact_refrescar(activo_id)
        if contratos:
            self._sync_en_fondo(*[(self.sync_personal_a_cliente, (c,), {}) for c in contratos])
        return contratos

    # Documentos. El dueño (contratista) manda el documento a cada cliente con
    # quien lo comparte; el cliente regresa solo su decisión. Los de persona y
    # equipo llegan solo si allá está su dueño en el contrato (empleado o activo
    # que el contratista mandó con sync_personal_a_cliente, o tipo de activo).

    def _sync_conexiones_doc(self, a):
        """[(conexión, cliente_id)] de los clientes a donde va un documento mío."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        duena = str(a.get(f["dueno_empresa_id"]) or "")
        propia = self.ctr_empresa_propia()
        if not propia or duena != str(propia["_id"]):
            return []
        out = []
        for x in a.get(f["compartido_con"]) or []:
            cliente_id = str(x.get(f["compartido_con_id"]) or "")
            rel = self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['cliente_id']}": cliente_id,
                                                        f"answers.{fr['contratista_id']}": duena}, one=True)
            con = self.sync_conexion(str(rel["_id"]), "Contratista") if rel else None
            if con:
                out.append((con, cliente_id))
        return out

    def sync_documento(self, documento_id, borrado=None, solo=None):
        """Dueño: deja el documento igual en las cuentas de sus clientes (o lo
        borra allá si `borrado` trae sus answers). `solo`: manda nada más a esa
        conexión, y ahí `borrado` puede ir vacío."""
        if borrado is not None:
            a = borrado
        else:
            rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id)
            if not rec:
                return []
            a = rec.get("answers") or {}
        hechos, fallo = [], None
        for con, cliente_id in self._sync_conexiones_doc(a) if solo is None else [(solo, "")]:
            try:
                answers = {} if borrado is not None else self._eqv_answers_para(self._sync_relacion_de(con))(a)
                payload = {"documento_id": str(documento_id), "answers": answers, "borrar": borrado is not None}
                hechos.append({"cliente": cliente_id, "res": self.sync_llamar(con, "documento", payload)})
            except SyncError as e:  # los demás clientes no esperan al que no responde
                fallo = e if fallo is None or _es_rechazo(fallo) else fallo
        if fallo:
            raise fallo
        return hechos

    def sync_decision_documento(self, documento_id, con=None):
        """Cliente: regresa su decisión sobre un documento del contratista. `con`:
        su conexión, si ya se conoce."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id)
        if not rec:
            return None
        a = rec.get("answers") or {}
        propia = self.ctr_empresa_propia()
        if not propia:
            return None
        mia = str(propia["_id"])
        if not con:
            rel = self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['cliente_id']}": mia,
                                                        f"answers.{fr['contratista_id']}": str(a.get(f["dueno_empresa_id"]) or "")},
                                 one=True)
            con = self.sync_conexion(str(rel["_id"]), "Cliente") if rel else None
        if not con:
            return None
        aprobacion = next((x for x in a.get(f["aprobaciones"]) or []
                           if str(x.get(f["aprobacion_cliente_id"]) or "") == mia), None)
        if not aprobacion:
            return None
        from .contratistas_documentos import DECISIONES
        if label(DECISIONES, aprobacion.get(f["aprobacion_decision"])) == "Pendiente":
            # La nota que dejó la IA al no decidir es solo para el revisor del cliente.
            aprobacion = {k: v for k, v in aprobacion.items()
                          if k not in (f["aprobacion_revisor"], f["aprobacion_motivo"], f["aprobacion_fecha"])}
        return self.sync_llamar(con, "decision_documento", {
            "documento_id": str(documento_id), "aprobacion": aprobacion,
            "version": len(a.get(f["versiones"]) or []),
            "requerimiento": str(a.get(f["requerimiento_id"]) or ""),
            # El cliente explica su decisión en el hilo (comment_documento).
            "comentarios": a.get(f["comentarios"]) or []})

    def sync_cuadrar_documentos(self, con):
        """Cliente: le dice al contratista qué documentos suyos tiene, para que
        mande lo que no llegó, y le regresa las decisiones y comentarios que a él
        le faltan. Lo corre el proceso diario: el contratista no tiene cron."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        fx = self.ctr_f["conexiones_entre_cuentas"]
        relacion_id = (con.get("answers") or {}).get(fx["relacion_id"])
        ra = (self._ctr_get(self.RELACIONES_FORM, relacion_id) or {}).get("answers") or {}
        cliente_id, dueno_id = str(ra.get(fr["cliente_id"]) or ""), str(ra.get(fr["contratista_id"]) or "")
        self._sync_olvidar_sesion(con)
        if not cliente_id or not dueno_id:
            raise SyncError(f"La relación {relacion_id} no existe o no tiene sus dos empresas.")
        tengo = {}
        for rec in self._ctr_find(self.DOCUMENTOS_FORM, {f"answers.{f['dueno_empresa_id']}": dueno_id}):
            a = rec.get("answers") or {}
            decision, fecha = self._sync_decision_de(a, cliente_id)
            tengo[str(rec["_id"])] = {"id": str(rec["_id"]), "versiones": len(a.get(f["versiones"]) or []),
                                      "decision": decision, "fecha": fecha,
                                      "requerimiento": str(a.get(f["requerimiento_id"]) or ""),
                                      "comentarios": _huellas_comentarios(f, a.get(f["comentarios"]))}
        # Borrados aquí (LinkaForm les vacía las respuestas: no se sabe de quién eran).
        # El contratista no los vuelve a mandar.
        borrados = [str(r["_id"]) for r in self.cr.find(
            {"form_id": self.DOCUMENTOS_FORM, "deleted_at": {"$exists": True}}, {"_id": 1})]
        res = self.sync_llamar(con, "cuadrar_documentos", {"documentos": list(tengo.values()), "borrados": borrados,
                                                           "lote": True})
        res = res if isinstance(res, dict) else {}
        lista = lambda k: [str(x) for x in res[k]] if isinstance(res.get(k), list) else []  # noqa: E731
        regresadas, errores = 0, []
        for documento_id in lista("decisiones"):
            if documento_id not in tengo:
                continue
            time.sleep(PAUSA_CUADRE)
            try:
                with _SYNC_FILA:
                    regresadas += bool(self.sync_decision_documento(documento_id, con))
            except Exception as e:  # noqa: BLE001
                errores.append({"documento": documento_id, "error": str(e)[:300]})
                if _sin_servicio(e):  # no responde: mañana se vuelve a intentar
                    break
        return {**{k: int(res.get(k) or 0) for k in ("enviando", "borrando", "sin_contrato")},
                "sin_tocar": lista("sin_tocar")[:50], "decisiones": regresadas, "errores": errores}

    def _sync_olvidar_sesion(self, con):
        """La sesión con la otra cuenta vive en memoria y nadie la renueva: el
        cuadre diario entra de nuevo, para no fallar si ya venció."""
        self.__dict__.get("_sync_llamadas", {}).pop(str(con["_id"]), None)

    def _sync_decision_de(self, a, cliente_id):
        """(decisión, fecha) de ese cliente en el documento."""
        from .contratistas_documentos import DECISIONES

        f = self.ctr_f["documentos_de_cumplimiento"]
        x = next((x for x in a.get(f["aprobaciones"]) or []
                  if str(x.get(f["aprobacion_cliente_id"]) or "") == cliente_id), {})
        return label(DECISIONES, x.get(f["aprobacion_decision"])) or "Pendiente", str(x.get(f["aprobacion_fecha"]) or "")

    def _sync_mandar_faltantes(self, con, enviar, borrar, lote=False):
        """Contratista: manda a esa conexión lo que le falta. Sin reintentos y con la
        fila tomada por documento (o por lote, si el cliente los acepta), para no
        frenar lo que suben los usuarios."""
        bien = 0
        self._sync_olvidar_sesion(con)
        if lote:
            todos = [(i, False) for i in enviar] + [(i, True) for i in borrar]
            for n in range(0, len(todos), LOTE_DOCUMENTOS):
                parte = todos[n:n + LOTE_DOCUMENTOS]
                time.sleep(PAUSA_CUADRE)
                try:
                    with _SYNC_FILA:
                        bien += self._sync_documentos_en_lote(con, [i for i, b in parte if not b],
                                                              [i for i, b in parte if b])
                except Exception as e:  # noqa: BLE001
                    print(f"[sync] cuadre: un lote no se pudo mandar: {e}", flush=True)
                    if _sin_servicio(e):
                        break
            print(f"[sync] cuadre: {bien} de {len(todos)} documento(s) mandados", flush=True)
            return
        for documento_id, kw in [(i, {}) for i in enviar] + [(i, {"borrado": {}}) for i in borrar]:
            time.sleep(PAUSA_CUADRE)
            try:
                with _SYNC_FILA:
                    self.sync_documento(documento_id, solo=con, **kw)
                bien += 1
            except Exception as e:  # noqa: BLE001
                print(f"[sync] cuadre: {documento_id} no se pudo mandar: {e}", flush=True)
                if _sin_servicio(e):  # no responde: mañana se vuelve a intentar
                    break
        print(f"[sync] cuadre: {bien} de {len(enviar) + len(borrar)} documento(s) mandados", flush=True)

    def _sync_seguro(self, fn, *args, reintentos=False, al_reintentar=None, **kw):
        """Corre fn sin dejar que un error de la otra cuenta tumbe al que llama.
        Con `reintentos` (solo desde _sync_en_fondo, que ya va en su hilo) los
        errores pasajeros se reintentan con ESPERAS_REINTENTO; en línea es un
        solo intento para no bloquear el request."""
        esperas = ESPERAS_REINTENTO if reintentos else ()
        total = len(esperas) + 1
        for n in range(1, total + 1):
            try:
                return fn(*args, **kw)
            except Exception as e:  # noqa: BLE001
                if n < total and _reintentable(e):
                    print(f"[sync] {fn.__name__}{args} falló, reintento {n}/{len(esperas)} "
                          f"en {esperas[n - 1]} s: {e}")
                    time.sleep(esperas[n - 1])
                    try:
                        if al_reintentar:
                            al_reintentar()
                    except Exception as x:  # noqa: BLE001 — el envío sigue
                        print(f"[sync] {fn.__name__}{args} no se pudo volver a apartar: {x}")
                    continue
                fin = " (sin más reintentos)" if n > 1 else ""
                print(f"[sync] {fn.__name__}{args} no se pudo mandar{fin}: {e}")
                return {"error": str(e)[:300], **({} if _es_rechazo(e) else {"pasajero": True})}

    def _sync_en_fondo(self, *pasos):
        """Corre los pasos (fn, args, kw) en un hilo, en orden y uno a la vez
        entre requests. Si la otra cuenta no responde o responde 5xx, cada paso
        se reintenta (ESPERAS_REINTENTO) con la fila tomada, para no perder el
        orden: mientras, las demás syncs del proceso esperan (2.5 min más lo
        que tarden los intentos). Si aun así falla, o Sanic se reinicia, queda en
        la cola guardada y lo manda sync_retomar."""
        pasos = [(self._cola_anotar(fn, args, kw), fn, args, kw) for fn, args, kw in pasos]

        def correr():
            try:
                _SYNC_FILA.acquire()
            except Exception as e:  # noqa: BLE001 — sin la fila no se manda aquí: lo toma sync_retomar
                print(f"[sync] no se pudo tomar la fila: {e}", flush=True)
                for clave in filter(None, (p[0] for p in pasos)):
                    self._cola_sin_fila(clave, e)
                return
            try:
                for clave, fn, args, kw in pasos:
                    if not clave:
                        self._sync_seguro(fn, *args, reintentos=True, **kw)
                        continue
                    try:
                        self._cola_correr(clave, reintentos=True)
                    except Exception as e:  # noqa: BLE001
                        print(f"[sync] {clave} falló en la cola: {e}", flush=True)
            finally:
                _SYNC_FILA.release()

        threading.Thread(target=correr, daemon=True).start()

    def upload_documento(self, documento):
        out = super().upload_documento(documento)
        self._sync_en_fondo((self.sync_documento, (str(out.get("id")),), {}))
        self._sync_seguro(self._ia_si_es_mi_contratista, str(out.get("id")))
        return out

    def _ia_si_es_mi_contratista(self, documento_id):
        """Un contratista que trabaja dentro de la cuenta del cliente subió o compartió
        un documento con él: no llega por la sync, así que la revisión con IA se
        lanza aquí. Con el umbral apagado, o sin compartirlo con la cuenta, nada."""
        if not self.get_umbral_ia()["umbral"]:
            return
        f = self.ctr_f["documentos_de_cumplimiento"]
        propia = str((self.ctr_empresa_propia() or {}).get("_id") or "")
        a = (self._ctr_get(self.DOCUMENTOS_FORM, documento_id) or {}).get("answers") or {}
        if not propia or str(a.get(f["dueno_empresa_id"]) or "") in ("", propia) \
                or propia not in {str(c.get(f["compartido_con_id"])) for c in a.get(f["compartido_con"]) or []}:
            return
        # Con revisor ya la leyó (y la dejó Pendiente): compartirlo con otro cliente no la repite.
        if any(str(x.get(f["aprobacion_cliente_id"]) or "") == propia and x.get(f["aprobacion_revisor"])
               for x in a.get(f["aprobaciones"]) or []):
            return
        # copy_context: el hilo necesita el JWT de la petición para guardar.
        ctx = contextvars.copy_context()
        threading.Thread(target=ctx.run, args=(self._sync_seguro, self.aprobar_documento_ia_y_avisar, documento_id),
                         daemon=True).start()

    def aprobar_documento_ia_y_avisar(self, documento_id):
        # Lee sin la fila y guarda dentro de ella. Si decidió, _doc_decidido avisa y recalcula;
        # Pendiente se queda en el cliente.
        self.aprobar_documento_ia(documento_id, candado=_SYNC_FILA)

    def _doc_decidido(self, documento_id, dueno_id, cliente_id):
        """Con otra cuenta: primero sale la decisión y luego, también en segundo plano, el
        recálculo, que manda cada contrato y con muchos se pasaba de los 60 s."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        relaciones = self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['contratista_id']}": dueno_id,
                                                           f"answers.{fr['cliente_id']}": cliente_id})
        if not any(self.sync_conexion(str(r["_id"]), "Cliente") for r in relaciones):
            return super()._doc_decidido(documento_id, dueno_id, cliente_id)
        self._sync_en_fondo((self.sync_decision_documento, (documento_id,), {}),
                            (self.sync_recalcular, (dueno_id, cliente_id), {}))

    def comment_documento(self, documento_id, texto):
        out = super().comment_documento(documento_id, texto)
        # Dueño: manda el documento a sus clientes. Cliente: regresa su
        # decisión con el hilo. Solo una de las dos aplica (la otra no hace nada).
        self._sync_en_fondo((self.sync_documento, (str(documento_id),), {}),
                            (self.sync_decision_documento, (str(documento_id),), {}))
        return out

    def update_compartido_documento(self, documento_id, compartido_con):
        out = super().update_compartido_documento(documento_id, compartido_con)
        self._sync_en_fondo((self.sync_documento, (str(documento_id),), {}))
        self._sync_seguro(self._ia_si_es_mi_contratista, str(out.get("id")))
        return out

    def delete_documento(self, documento_id):
        rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id) if self.DOCUMENTOS_FORM else None
        out = super().delete_documento(documento_id)
        if rec:
            self._sync_en_fondo((self.sync_documento, (str(documento_id),), {"borrado": rec.get("answers") or {}}))
        return out

    # -------------------------------------------------- lado que recibe (entrada)

    def sync_recibir(self, op, payload):
        """Punto de entrada de /sync/<op>. Quien llama tiene que ser el usuario
        entrante de una Conexión Aceptada de la relación que dice."""
        fx = self.ctr_f["conexiones_entre_cuentas"]
        payload = payload or {}
        user_id = str((self.user or {}).get("user_id") or "")
        relacion_id = str(payload.get("relacion_id") or "")
        con = None
        estados = ["Aceptada"]
        if user_id and relacion_id and getattr(self, "CONEXIONES_FORM", None):
            con = self._ctr_find(self.CONEXIONES_FORM, {
                f"answers.{fx['usuario_entrante_id']}": user_id,
                f"answers.{fx['relacion_id']}": relacion_id,
                f"answers.{fx['estado']}": {"$in": [_opt(e) for e in estados]},
            }, one=True)
        if not con:
            self._ctr_error("Sin conexión aceptada para este usuario y relación.", 403)
        rol = label(ROLES, (con.get("answers") or {}).get(fx["rol_local"]))
        if op == "conexion_estado":
            return self._sync_in_conexion_estado(self.sync_yo(), relacion_id, payload, con)
        handlers = {
            "ping": (None, self._sync_in_ping),
            "contrato": ("Contratista", self._sync_in_contrato),
            "cumplimiento": ("Contratista", self._sync_in_cumplimiento),
            "decision_documento": ("Contratista", self._sync_in_decision_documento),
            "cuadrar_documentos": ("Contratista", self._sync_in_cuadrar_documentos),
            "aceptar_contrato": ("Cliente", self._sync_in_aceptar_contrato),
            "personal": ("Cliente", self._sync_in_personal),
            "documento": ("Cliente", self._sync_in_documento),
            "pedir_contratos": ("Cliente", self._sync_in_pedir_contratos),
        }
        if op not in handlers:
            self._ctr_error(f"Operación de sincronización desconocida: {op}", 404)
        rol_requerido, fn = handlers[op]
        if rol_requerido and rol != rol_requerido:
            self._ctr_error(f"{op} solo se recibe en la cuenta del {rol_requerido.lower()}.", 403)
        return fn(self.sync_yo(), relacion_id, payload)

    def _sync_puede_escribir(self, yo, form_id, record_id):
        """Un ObjectID que ya existe en otra forma no se pisa."""
        try:
            oid = ObjectId(str(record_id))
        except Exception:  # noqa: BLE001
            self._ctr_error(f"Id inválido: {record_id}", 400)
        rec = yo.cr.find_one({"_id": oid}, {"form_id": 1, "deleted_at": 1})
        if rec and rec.get("form_id") != form_id:
            self._ctr_error(f"El registro {record_id} es de otra forma.", 403)
        return rec

    def _sync_in_ping(self, yo, relacion_id, p):
        # qr_llave: con ella el cliente comprueba el QR de mis empleados (contratistas_qr.py).
        return {"cuenta": yo.sync_mi_cuenta(), "relacion_id": relacion_id, "qr_llave": yo.qr_llave_publica(),
                "lote": True}

    def _sync_in_contrato(self, yo, relacion_id, p):
        fc = self.ctr_f["contratos_de_servicio"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        fe = self.ctr_f["empresas"]
        c, r, e = (p.get(k) or {} for k in ("contrato", "relacion", "empresa_cliente"))
        ca, ra, ea = (dict(x.get("answers") or {}) for x in (c, r, e))
        if str(r.get("id")) != relacion_id or str(ca.get(fc["relacion_id"]) or "") != relacion_id:
            self._ctr_error("El contrato no es de la relación de esta conexión.", 403)
        if str(ra.get(fr["cliente_id"]) or "") != str(e.get("id")) or str(ca.get(fc["cliente_id"]) or "") != str(e.get("id")):
            self._ctr_error("La empresa cliente no coincide con la relación.", 403)
        propia = yo.ctr_empresa_propia()
        if not propia:
            self._ctr_error("Esta cuenta no tiene empresa propia registrada.", 409)
        if str(e.get("id")) == str(propia["_id"]):
            self._ctr_error("La empresa cliente no puede ser la empresa propia.", 403)
        contratista_id = str(propia["_id"])
        contratista = (propia.get("answers") or {}).get(fe["razon_social"]) or ca.get(fc["contratista"])
        emp_previa = self._sync_puede_escribir(yo, yo.EMPRESAS_FORM, e["id"])
        rel_previa = self._sync_puede_escribir(yo, yo.RELACIONES_FORM, relacion_id)
        previo = self._sync_puede_escribir(yo, yo.CONTRATOS_FORM, c.get("id"))
        if any(x and x.get("deleted_at") for x in (emp_previa, rel_previa, previo)):
            self._ctr_error("La empresa, la relación o el contrato ya fue borrado en esta cuenta.", 409)
        prev = ((yo._ctr_get(yo.RELACIONES_FORM, relacion_id) or {}).get("answers") or {}) if rel_previa else {}
        if prev and str(prev.get(fr["cliente_id"]) or "") != str(e.get("id")):
            self._ctr_error("La relación ya existe con otro cliente.", 403)
        # Una empresa que ya existe aquí solo se actualiza si es el cliente de
        # esta misma relación: si no, la otra cuenta podría pisar cualquiera.
        if emp_previa and not prev:
            self._ctr_error("La empresa cliente ya existe en esta cuenta fuera de esta relación.", 403)
        existente = yo._ctr_get(yo.CONTRATOS_FORM, c["id"]) if previo else None
        if existente and str((existente.get("answers") or {}).get(fc["relacion_id"]) or "") != relacion_id:
            self._ctr_error("El contrato ya existe en otra relación.", 403)

        remoto = yo.sync_yo_remoto()
        ea[fe["es_propia"]] = _opt("No")
        remoto.upsert(yo.EMPRESAS_FORM, e["id"], ea, "sync_empresa_cliente")
        ra[fr["contratista_id"]], ra[fr["contratista"]] = contratista_id, contratista
        ra[fr["equivalencias"]] = prev.get(fr["equivalencias"]) or []  # las define esta cuenta
        remoto.upsert(yo.RELACIONES_FORM, relacion_id, ra, "sync_relacion")
        ca[fc["contratista_id"]], ca[fc["contratista"]] = contratista_id, contratista
        ca[fc["relacion"]] = f"{ca.get(fc['cliente'])} → {contratista}"
        if existente:
            ea_prev = existente.get("answers") or {}
            ca[fc["estatus_manual"]] = ea_prev.get(fc["estatus_manual"])
            ca[fc["estatus"]] = ea_prev.get(fc["estatus"])
            # Los activos los liga esta cuenta: manda lo de aquí.
            ca[fc["activos"]] = ea_prev.get(fc["activos"]) or []
        else:
            ca[fc["estatus_manual"]] = _opt("Pendiente")
            ca[fc["estatus"]] = _opt("Pendiente")
        accion = remoto.upsert(yo.CONTRATOS_FORM, c["id"], ca, "sync_contrato")
        return {"contrato": str(c["id"]), "accion": accion}

    def _sync_in_cumplimiento(self, yo, relacion_id, p):
        fc = self.ctr_f["contratos_de_servicio"]
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        contrato_id = str(p.get("contrato_id") or "")
        contrato = yo._ctr_get(yo.CONTRATOS_FORM, contrato_id)
        if not contrato:
            return {"contrato": contrato_id, "sin_contrato": True}
        aa = contrato.get("answers") or {}
        if str(aa.get(fc["relacion_id"]) or "") != relacion_id:
            self._ctr_error("El contrato no es de la relación de esta conexión.", 403)
        empresa_id, empresa = aa.get(fc["contratista_id"]), aa.get(fc["contratista"])
        filtro = {f"answers.{fcu['contrato_id']}": contrato_id}
        actuales = {str(r["_id"]): r for r in yo._ctr_find(yo.CUMPLIMIENTO_FORM, filtro)}
        remoto = yo.sync_yo_remoto()
        llegan, escritas = set(), 0
        for fila in p.get("filas") or []:
            rid, x = str(fila.get("id") or ""), dict(fila.get("answers") or {})
            if str(x.get(fcu["contrato_id"]) or "") != contrato_id:
                self._ctr_error(f"La fila {rid} no es de este contrato.", 403)
            if rid not in actuales:
                if self._sync_puede_escribir(yo, yo.CUMPLIMIENTO_FORM, rid):
                    self._ctr_error(f"La fila {rid} ya existe en otro contrato.", 403)
            x[fcu["sujeto_empresa_id"]], x[fcu["sujeto_empresa"]] = empresa_id, empresa
            llegan.add(rid)
            actual = (actuales.get(rid) or {}).get("answers") or {}
            if rid not in actuales or any(actual.get(k) != v for k, v in x.items()):
                remoto.upsert(yo.CUMPLIMIENTO_FORM, rid, x, "sync_cumplimiento")
                escritas += 1
        sobran = [i for i in actuales if i not in llegan]
        remoto.borrar(sobran)
        if llegan - set(actuales):
            self._sync_en_fondo((self.sync_compartir_relacion, (relacion_id,), {}))
        campos = p.get("campos") or {}
        nuevos = {fc[k]: campos.get(k) for k in self._SYNC_CAMPOS_CONTRATO if k in campos}
        if any(aa.get(k) != v for k, v in nuevos.items()):
            from .contratistas_cumplimiento import con_pct
            yo._ctr_patch(yo.CONTRATOS_FORM, contrato_id, con_pct(aa, nuevos), "sync_cumplimiento")
        return {"contrato": contrato_id, "filas": len(llegan), "escritas": escritas, "borradas": len(sobran)}

    def _sync_in_aceptar_contrato(self, yo, relacion_id, p):
        from .contratistas_contratos import ESTATUS_MANUAL_TODOS

        f = self.ctr_f["contratos_de_servicio"]
        contrato_id = str(p.get("contrato_id") or "")
        rec = yo._ctr_get(yo.CONTRATOS_FORM, contrato_id)
        if not rec:
            self._ctr_error("El contrato ya no existe en la cuenta del cliente.", 404)
        a = rec.get("answers") or {}
        if str(a.get(f["relacion_id"]) or "") != relacion_id:
            self._ctr_error("El contrato no es de la relación de esta conexión.", 403)
        if label(ESTATUS_MANUAL_TODOS, a.get(f["estatus_manual"])) != "Pendiente":
            self._ctr_error("El contrato no está pendiente de aceptar.", 409)
        extra = [("Estatus", "Contrato aceptado por el contratista",
                  {"estatus_manual": "Pendiente"}, {"estatus_manual": None})]
        out = yo._ctr_guardar_cambio(rec, {f["estatus_manual"]: None}, "aceptar_contrato", eventos_extra=extra)
        return {"contrato": contrato_id, "estatus": out.get("estatus")}

    def _sync_in_personal(self, yo, relacion_id, p):
        """Cliente: el contratista dice quién cubre el contrato. Se guardan sus
        empleados (copia mínima, mismo ObjectID, de la empresa contratista) y los
        renglones del contrato; el motor recalcula y regresa las filas."""
        fc = self.ctr_f["contratos_de_servicio"]
        fe = self.ctr_f["empleados"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        contrato_id = str(p.get("contrato_id") or "")
        rec = yo._ctr_get(yo.CONTRATOS_FORM, contrato_id)
        if not rec:
            self._ctr_error("El contrato ya no existe en la cuenta del cliente.", 404)
        a = rec.get("answers") or {}
        if str(a.get(fc["relacion_id"]) or "") != relacion_id:
            self._ctr_error("El contrato no es de la relación de esta conexión.", 403)
        ra = (yo._ctr_get(yo.RELACIONES_FORM, relacion_id) or {}).get("answers") or {}
        empresa_id, empresa = str(ra.get(fr["contratista_id"]) or ""), ra.get(fr["contratista"]) or ""
        if not empresa_id:
            self._ctr_error("La relación de esta conexión no tiene contratista.", 409)

        emp = yo.Employee
        ef = emp.employee_fields
        permitidos = {ef[k] for k in self._SYNC_CAMPOS_EMPLEADO}
        personas = {}
        for x in p.get("personas") or []:
            eid = str(x.get("id") or "")
            datos = {k: v for k, v in (x.get("answers") or {}).items() if k in permitidos}
            if not eid or not datos.get(ef["worker_name"]):
                self._ctr_error(f"Empleado sin id o sin nombre: {eid}", 400)
            personas[eid] = datos
        # Los renglones se rehacen aquí: del otro lado solo cuentan empleado,
        # perfil (de los que pide este contrato), fecha de alta y ubicación (de
        # las del contrato).
        perfiles = {str(g.get(fc["perfil_id"]) or ""): g.get(fc["perfil"]) or "" for g in a.get(fc["perfiles"]) or []}
        ubicaciones = {str(g.get(fc["ubicacion_id"]) or ""): g.get(fc["ubicacion"]) or ""
                       for g in a.get(fc["ubicaciones"]) or []}
        previos = {(str(r.get(fc["empleado_id"]) or ""), str(r.get(fc["empleado_perfil_id"]) or "")): r
                   for r in a.get(fc["empleados"]) or []}
        hoy = yo._ctr_hoy().isoformat()
        renglones = []
        for r in p.get("empleados") or []:
            eid, pid = str(r.get(fc["empleado_id"]) or ""), str(r.get(fc["empleado_perfil_id"]) or "")
            if eid not in personas:
                self._ctr_error(f"El renglón del empleado {eid} no trae sus datos.", 400)
            if pid not in perfiles:
                self._ctr_error(f"El contrato no pide el perfil {pid}.", 400)
            alta = str(r.get(fc["empleado_fecha_alta"]) or "")[:10]
            if not alta or alta > hoy:
                alta = str((previos.get((eid, pid)) or {}).get(fc["empleado_fecha_alta"]) or hoy)
            uid = str(r.get(fc["empleado_ubicacion_id"]) or "")
            renglones.append({fc["empleado_id"]: eid, fc["empleado"]: personas[eid][ef["worker_name"]],
                              fc["empleado_perfil_id"]: pid, fc["empleado_perfil"]: perfiles[pid],
                              fc["empleado_fecha_alta"]: alta,
                              fc["empleado_ubicacion_id"]: uid if uid in ubicaciones else None,
                              fc["empleado_ubicacion"]: ubicaciones.get(uid)})

        remoto = yo.sync_yo_remoto()
        # Solo se escriben los empleados que cubren este contrato.
        for eid in dict.fromkeys(r[fc["empleado_id"]] for r in renglones):
            datos = personas[eid]
            previo = self._sync_puede_escribir(yo, emp.EMPLEADOS, eid)
            existente = yo._ctr_get(emp.EMPLEADOS, eid) if previo else None
            if previo and not existente:
                self._ctr_error(f"El empleado {eid} ya fue borrado en esta cuenta.", 409)
            ea = (existente or {}).get("answers") or {}
            if existente and str(ea.get(fe["empresa_id"]) or "") != empresa_id:
                self._ctr_error(f"El empleado {eid} es de otra empresa.", 403)
            nuevo = {**ea, **datos, fe["empresa_id"]: empresa_id, fe["empresa"]: empresa}
            if not existente or any(ea.get(k) != v for k, v in nuevo.items()):
                remoto.upsert(emp.EMPLEADOS, eid, {k: v for k, v in nuevo.items() if v not in (None, "", [])},
                              "sync_empleado")
        cambios = {fc["empleados"]: renglones}
        # Un contratista con una versión anterior no manda `activos`: no se tocan.
        if p.get("activos") is not None:
            cambios[fc["activos"]] = self._sync_activos_in(yo, a, p["activos"], hoy)
        if any((a.get(k) or []) != v for k, v in cambios.items()):
            try:
                yo._ctr_guardar_cambio(rec, cambios, "sync_personal")
            except Exception as e:  # noqa: BLE001
                # Si el contrato sí se guardó, lo que falló fue el cálculo del cumplimiento.
                # Al repetir la llamada ya no hay cambios y nadie lo volvería a calcular.
                queda = (yo._ctr_get(yo.CONTRATOS_FORM, contrato_id) or {}).get("answers") or {}
                if any((queda.get(k) or []) != v for k, v in cambios.items()):
                    raise
                print(f"[sync] personal de {contrato_id} guardado; se recalcula aparte: {e}", flush=True)
                self._sync_en_fondo((self.sync_recalcular, (empresa_id, str(ra.get(fr["cliente_id"]) or "")), {}))
        out = {"contrato": contrato_id, "empleados": len({r[fc["empleado_id"]] for r in renglones}),
               "renglones": len(renglones), "lote": True}
        if fc["activos"] in cambios:
            out["activos"] = [g[fc["activo_id"]] for g in cambios[fc["activos"]]]
        if isinstance(p.get("documentos"), list):
            out["documentos"] = self._sync_documentos_que_tengo(yo, empresa_id, p["documentos"])
        return out

    def sync_recalcular(self, dueno_id, cliente_id):
        """Cliente: recalcula los contratos con ese contratista, escribiendo como la
        cuenta (corre en la cola, sin el usuario de una petición). Cada contrato es un
        paso aparte: entre uno y otro pueden salir las decisiones de otros documentos."""
        fr, fc = self.ctr_f["relaciones_entre_empresas"], self.ctr_f["contratos_de_servicio"]
        for rel in self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['contratista_id']}": dueno_id,
                                                         f"answers.{fr['cliente_id']}": cliente_id}):
            relacion_id = str(rel["_id"])
            contratos = self._ctr_find(self.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": relacion_id})
            for c in contratos:
                self._sync_en_fondo((self.sync_recalcular_contrato, (str(c["_id"]),), {}))
            if not contratos:
                self._sync_en_fondo((self.sync_recalcular_relacion, (relacion_id,), {}))

    def sync_recalcular_contrato(self, contrato_id):
        """Al terminar pide el % de la relación, que cuenta las filas de sus contratos. Si
        el contratista no respondió, el paso falla y la cola lo repite."""
        res = self.sync_yo().recalcular_contrato(contrato_id) or {}
        a = (self._ctr_get(self.CONTRATOS_FORM, contrato_id) or {}).get("answers") or {}
        relacion_id = a.get(self.ctr_f["contratos_de_servicio"]["relacion_id"])
        if relacion_id:
            self._sync_en_fondo((self.sync_recalcular_relacion, (str(relacion_id),), {}))
        mandado = res.get("sync")
        if isinstance(mandado, dict) and mandado.get("pasajero"):
            raise RuntimeError(f"No se pudo mandar el cumplimiento: {mandado.get('error')}")

    def sync_recalcular_relacion(self, relacion_id):
        self.sync_yo().recalcular_relacion(relacion_id)

    def _sync_documentos_que_tengo(self, yo, dueno_id, ids):
        """Cliente: {id: versiones, o "borrado"} de los documentos de ese contratista
        por los que pregunta. El que no sale, no lo tengo."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        out = {}
        for rec in yo.cr.find({"_id": {"$in": [ObjectId(str(i)) for i in ids if ObjectId.is_valid(str(i))]},
                               "form_id": yo.DOCUMENTOS_FORM},
                              {"deleted_at": 1, f"answers.{f['dueno_empresa_id']}": 1, f"answers.{f['versiones']}": 1}):
            a = rec.get("answers") or {}
            if "deleted_at" in rec:
                out[str(rec["_id"])] = "borrado"
            elif str(a.get(f["dueno_empresa_id"]) or "") == dueno_id:
                out[str(rec["_id"])] = len(a.get(f["versiones"]) or [])
        return out

    _SYNC_CAMPOS_ACTIVO = ("activo", "activo_marca", "activo_modelo", "activo_serie", "activo_foto_url")

    def _sync_activos_in(self, yo, a, activos, hoy):
        """Renglones de activos rehechos con los tipos que pide este contrato: de la
        otra cuenta solo cuentan los datos que se muestran y la fecha de alta."""
        fc = self.ctr_f["contratos_de_servicio"]
        tipos = {str(g.get(fc["equipo_id"]) or ""): g.get(fc["equipo"]) or "" for g in a.get(fc["equipos"]) or []}
        previos = {str(g.get(fc["activo_id"]) or ""): g for g in a.get(fc["activos"]) or []}
        out, vistos = [], set()
        for g in activos:
            aid, tid = str(g.get(fc["activo_id"]) or ""), str(g.get(fc["activo_equipo_id"]) or "")
            # Uno inválido se omite: aquí también llega el personal, y un activo no
            # puede dejar a la gente sin acceso (p. ej. el cliente quitó ese tipo).
            if not aid or aid in vistos or tid not in tipos:
                print(f"[sync] activo {aid or 'sin id'} omitido en el contrato {a.get(fc['folio'])}: tipo {tid}")
                continue
            vistos.add(aid)
            alta = str(g.get(fc["activo_fecha_alta"]) or "")[:10]
            if not alta or alta > hoy:
                alta = str((previos.get(aid) or {}).get(fc["activo_fecha_alta"]) or hoy)
            datos = {fc[k]: str(g[fc[k]])[:1000] for k in self._SYNC_CAMPOS_ACTIVO if g.get(fc[k])}
            datos.setdefault(fc["activo"], "Activo sin nombre")
            if not str(datos.get(fc["activo_foto_url"]) or "https://").startswith("https://"):
                datos.pop(fc["activo_foto_url"])
            out.append({fc["activo_id"]: aid, fc["activo_equipo_id"]: tid, fc["activo_equipo"]: tipos[tid],
                        fc["activo_fecha_alta"]: alta, **datos})
        return out

    def _sync_in_documento(self, yo, relacion_id, p):
        """Cliente: guarda (o borra) un documento del contratista, o varios en `lote`:
        ahí el que falla no detiene a los demás y se recalcula una vez, en segundo plano."""
        if not isinstance(p.get("lote"), list):
            out, dueno_id, cliente_id = self._sync_guardar_documento(yo, relacion_id, p)
            if out["accion"] != "no_existia":
                # En segundo plano: con muchos contratos, quien lo manda no espera la respuesta.
                self._sync_en_fondo((self.sync_recalcular, (dueno_id, cliente_id), {}))
            self._sync_revisar_con_ia(yo, [out["documento"]] if out.get("revision_ia") else [])
            return out
        res, recalcular, con_ia = {}, None, []
        for x in p["lote"][:LOTE_DOCUMENTOS * 5]:
            x = x if isinstance(x, dict) else {}
            documento_id = str(x.get("documento_id") or "")
            try:
                out, dueno_id, cliente_id = self._sync_guardar_documento(yo, relacion_id, x)
            except Exception as e:  # noqa: BLE001
                res[documento_id] = {"error": str(e)[:300]}
                continue
            if out["accion"] != "no_existia":
                recalcular = (dueno_id, cliente_id)
            res[documento_id] = out
            if out.get("revision_ia"):
                con_ia.append(documento_id)
        self._sync_revisar_con_ia(yo, con_ia)
        if recalcular:
            self._sync_en_fondo((self.sync_recalcular, recalcular, {}))
        return {"lote": res}

    def _sync_revisar_con_ia(self, yo, documentos):
        """2612-1867: el cliente relee cada archivo con su IA en un hilo aparte (no
        frena la sync ni toma la fila mientras lee), uno tras otro. Si decide, la
        decisión regresa al contratista."""
        def leer():
            for documento_id in documentos:
                yo._sync_seguro(yo.aprobar_documento_ia_y_avisar, documento_id)

        if documentos:
            threading.Thread(target=leer, daemon=True).start()

    def _sync_guardar_documento(self, yo, relacion_id, p):
        """(resultado, dueño, cliente), sin recalcular."""
        from .contratistas_documentos import DECISIONES, ESTATUS_DOC, fecha_subida

        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        documento_id = str(p.get("documento_id") or "")
        rel = yo._ctr_get(yo.RELACIONES_FORM, relacion_id)
        if not rel:
            self._ctr_error("La relación de esta conexión no existe.", 409)
        ra = rel.get("answers") or {}
        dueno_id, dueno = str(ra.get(fr["contratista_id"]) or ""), ra.get(fr["contratista"]) or ""
        cliente_id, cliente = str(ra.get(fr["cliente_id"]) or ""), ra.get(fr["cliente"]) or ""
        previo = self._sync_puede_escribir(yo, yo.DOCUMENTOS_FORM, documento_id)
        existente = yo._ctr_get(yo.DOCUMENTOS_FORM, documento_id) if previo else None
        ea = (existente or {}).get("answers") or {}
        if existente and str(ea.get(f["dueno_empresa_id"]) or "") != dueno_id:
            self._ctr_error("El documento es de otra empresa.", 403)
        if previo and not existente:
            self._ctr_error("El documento ya fue borrado en esta cuenta.", 409)

        if p.get("borrar"):
            if not existente:
                return {"documento": documento_id, "accion": "no_existia"}, dueno_id, cliente_id
            decididas = [x for x in ea.get(f["aprobaciones"]) or []
                         if label(DECISIONES, x.get(f["aprobacion_decision"])) in ("Aprobado", "Rechazado")
                         or x.get(f["aprobacion_previa_version"])]
            if decididas:
                self._ctr_error("El cliente ya revisó este documento: no se puede borrar.", 409)
            yo.sync_yo_remoto().borrar([documento_id])
            return {"documento": documento_id, "accion": "borrado"}, dueno_id, cliente_id

        x = dict(p.get("answers") or {})
        compartido = {str(c.get(f["compartido_con_id"]) or "") for c in x.get(f["compartido_con"]) or []}
        if cliente_id not in compartido:
            self._ctr_error("El documento no está compartido con este cliente.", 403)
        tipo = label(AMBITOS_DOC, x.get(f["dueno_tipo"]))
        if tipo in ("Persona", "Equipo"):
            # Su dueño tiene que estar en un contrato de esta relación: el
            # empleado (llegó con sync_personal_a_cliente, mismo ObjectID), el
            # activo ligado (llegó igual) o el tipo de activo del contrato.
            fc = self.ctr_f["contratos_de_servicio"]
            if tipo == "Persona":
                grupo, campo, dueno_doc = fc["empleados"], fc["empleado_id"], f["dueno_empleado_id"]
            else:
                grupo, campo, dueno_doc = fc["equipos"], fc["equipo_id"], f["dueno_equipo_id"]
            sujeto = str(x.get(dueno_doc) or "")
            en_grupo = [{f"answers.{grupo}.{campo}": sujeto}]
            if tipo == "Equipo":
                en_grupo.append({f"answers.{fc['activos']}.{fc['activo_id']}": sujeto})
            if not sujeto or not yo._ctr_find(yo.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": relacion_id,
                                                                  "$or": en_grupo}, one=True):
                self._ctr_error(f"El {tipo.lower()} del documento no está en ningún contrato con este cliente.", 409)
        elif tipo not in (None, "Empresa"):
            self._ctr_error(f"Ámbito de documento no válido: {tipo}", 400)
        x[f["dueno_empresa_id"]], x[f["dueno_empresa"]] = dueno_id, dueno
        # Aquí no se ve con qué otros clientes lo compartió.
        x[f["compartido_con"]] = [c for c in x.get(f["compartido_con"]) or []
                                  if str(c.get(f["compartido_con_id"]) or "") == cliente_id]
        # Las aprobaciones nunca vienen de fuera: aquí solo cuenta la de este
        # cliente, y una versión nueva la regresa a Pendiente.
        mia = next((a for a in ea.get(f["aprobaciones"]) or []
                    if str(a.get(f["aprobacion_cliente_id"]) or "") == cliente_id), None)
        version_nueva = len(x.get(f["versiones"]) or []) > len(ea.get(f["versiones"]) or [])
        otro_destino = bool(ea) and yo._doc_cambio_destino(ea, x)
        if not x.get(f["vigencia_fin"]):
            # Allá no conocen la vigencia de este requerimiento: se calcula al recibirlo. Si es el mismo
            # documento se queda la de aquí; si no, cada comentario lo regresaría a Pendiente.
            con_la_mia = {**x, f["vigencia_fin"]: ea[f["vigencia_fin"]]} if ea.get(f["vigencia_fin"]) else x
            if ea and not version_nueva and not otro_destino and not yo._doc_cambio_contenido(ea, con_la_mia):
                x = con_la_mia
            else:
                yo._doc_poner_vencimiento(x)
        # Un rechazo solo se quita con una versión nueva.
        rechazado = bool(mia) and label(DECISIONES, mia.get(f["aprobacion_decision"])) == "Rechazado"
        # Una aprobación vale para el archivo y la vigencia que se revisaron...
        alterado = bool(ea) and not version_nueva and not rechazado and yo._doc_cambio_contenido(ea, x)
        # ...y para el requerimiento, el dueño y el periodo (otro_destino).
        pendiente = not mia or version_nueva or alterado or otro_destino
        if pendiente:
            # Lo que aquí ya se había aprobado sigue contando mientras se revisa la nueva.
            previa = yo._doc_previa(mia, ea) if mia and (version_nueva or alterado) and not otro_destino else {}
            mia = {f["aprobacion_cliente_id"]: cliente_id, f["aprobacion_cliente"]: cliente,
                   f["aprobacion_decision"]: _opt("Pendiente"), **previa}
        x[f["aprobaciones"]] = [mia]
        # El estatus de cada versión es el de aquí: el de allá puede ser la decisión de otro cliente.
        aqui, ahora = ea.get(f["versiones"]) or [], yo._doc_ahora()
        propios = tuple(f[k] for k in ("version_estatus", "version_motivo_rechazo", "version_decidio", "version_decidio_fecha"))

        def fecha_de(n, v):
            # Decide cuál documento cuenta: la que ya se tenía no cambia. La de una versión nueva
            # se cree si no es futura: llegan en lotes y sin ella no se sabría cuál se subió después.
            llega = fecha_subida(v.get(f["version_fecha"]), ahora)
            if n < len(aqui):
                llega = fecha_subida(aqui[n].get(f["version_fecha"]), ahora) or llega
                return {f["version_fecha"]: llega} if llega else {}
            return {f["version_fecha"]: llega or ahora}

        def ya_vista(n, v):
            if n >= len(aqui) or (alterado and n == len(x[f["versiones"]]) - 1):
                return False
            if label(ESTATUS_DOC, aqui[n].get(f["version_estatus"])) == "Rechazado":
                return True  # cambiar el archivo no borra el motivo del rechazo
            return yo._doc_url(v.get(f["version_archivo"])) == yo._doc_url(aqui[n].get(f["version_archivo"]))

        x[f["versiones"]] = [{**{k: y for k, y in v.items() if k not in (*propios, f["version_fecha"])},
                              **({k: aqui[n][k] for k in propios if aqui[n].get(k)} if ya_vista(n, v)
                                 else {f["version_estatus"]: _opt("Por revisar")}),
                              **fecha_de(n, v)}
                             for n, v in enumerate(x.get(f["versiones"]) or [])]
        # Comentarios: se juntan los de las dos cuentas (sin repetir).
        x[f["comentarios"]] = _juntar_comentarios(f, ea.get(f["comentarios"]), x.get(f["comentarios"]))
        x[f["estatus"]] = _opt(yo._doc_estatus(x))
        accion = yo.sync_yo_remoto().upsert(yo.DOCUMENTOS_FORM, documento_id, x, "sync_documento")
        # Lo alterado lo revisa una persona.
        revision_ia = bool(pendiente and not alterado and yo.get_umbral_ia()["umbral"])
        return {"documento": documento_id, "accion": accion, "revision_ia": revision_ia}, dueno_id, cliente_id

    def _sync_in_decision_documento(self, yo, relacion_id, p):
        from .contratistas_documentos import DECISIONES

        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        documento_id = str(p.get("documento_id") or "")
        rec = yo._ctr_get(yo.DOCUMENTOS_FORM, documento_id)
        if not rec:
            self._ctr_error("El documento no existe en la cuenta del contratista.", 404)
        a = dict(rec.get("answers") or {})
        propia = yo.ctr_empresa_propia()
        if not propia or str(a.get(f["dueno_empresa_id"]) or "") != str(propia["_id"]):
            self._ctr_error("El documento no es de esta empresa.", 403)
        rel = yo._ctr_get(yo.RELACIONES_FORM, relacion_id)
        cliente_id = str(((rel or {}).get("answers") or {}).get(fr["cliente_id"]) or "")
        compartido = {str(c.get(f["compartido_con_id"]) or ""): c.get(f["compartido_con_nombre"]) or ""
                      for c in a.get(f["compartido_con"]) or []}
        if not cliente_id or cliente_id not in compartido:
            self._ctr_error("El documento no está compartido con este cliente.", 403)
        versiones = list(a.get(f["versiones"]) or [])
        if int(p.get("version") or 0) != len(versiones):
            self._ctr_error("La decisión es de una versión anterior del documento.", 409)
        # Vacío también cuenta (allá lo tiene sin requerimiento); None es una versión anterior.
        if p.get("requerimiento") is not None and p["requerimiento"] != yo._eqv_req_de(a, cliente_id):
            self._ctr_error("La decisión es de otro requerimiento: el contratista ya lo cambió.", 409)
        llega = p.get("aprobacion") or {}
        campos = ("aprobacion_decision", "aprobacion_revisor", "aprobacion_fecha", "aprobacion_motivo")
        nueva = {f["aprobacion_cliente_id"]: cliente_id, f["aprobacion_cliente"]: compartido[cliente_id],
                 **{f[k]: llega.get(f[k]) for k in campos if llega.get(f[k]) is not None}}
        if f["aprobacion_motivo"] in nueva:
            nueva[f["aprobacion_motivo"]] = str(nueva[f["aprobacion_motivo"]])[:MAX_COMENTARIO]
        if label(DECISIONES, llega.get(f["aprobacion_decision"])) != "Aprobado":
            nueva.update(yo._doc_previa(next((x for x in a.get(f["aprobaciones"]) or []
                                              if str(x.get(f["aprobacion_cliente_id"]) or "") == cliente_id), {})))
        a[f["aprobaciones"]] = [x for x in a.get(f["aprobaciones"]) or []
                                if str(x.get(f["aprobacion_cliente_id"]) or "") != cliente_id] + [nueva]
        a[f["comentarios"]] = _juntar_comentarios(f, a.get(f["comentarios"]), p.get("comentarios"), cliente_id)
        estatus = yo._doc_estatus(a)
        a[f["estatus"]] = _opt(estatus)
        if versiones:
            ultima = dict(versiones[-1])
            ultima[f["version_estatus"]] = _opt(estatus)
            # Igual que review_documento en la cuenta del cliente: el motivo del
            # rechazo queda en la versión, que es lo que ve el contratista.
            motivo = str(llega.get(f["aprobacion_motivo"]) or "").strip()[:MAX_COMENTARIO]
            if label(DECISIONES, llega.get(f["aprobacion_decision"])) == "Rechazado" and motivo:
                ultima[f["version_motivo_rechazo"]] = motivo
            else:
                ultima.pop(f["version_motivo_rechazo"], None)
            versiones[-1] = ultima
            a[f["versiones"]] = versiones
        yo._ctr_patch(yo.DOCUMENTOS_FORM, documento_id, a, "sync_decision_documento")
        # El estatus del documento junta a todos los clientes: a este solo se le dice el suyo.
        return {"documento": documento_id, "estatus": yo._doc_estatus(yo._doc_vista_cliente(a, cliente_id))}

    def _sync_in_cuadrar_documentos(self, yo, relacion_id, p):
        """El cliente dice qué documentos míos tiene. Se manda en segundo plano lo
        que le falta y se le contesta qué decisiones o comentarios me faltan a mí."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        ra = (yo._ctr_get(yo.RELACIONES_FORM, relacion_id) or {}).get("answers") or {}
        cliente_id, dueno_id = str(ra.get(fr["cliente_id"]) or ""), str(ra.get(fr["contratista_id"]) or "")
        propia = yo.ctr_empresa_propia()
        if not ra:  # conectada, pero aún no llega ningún contrato con su relación
            return {"enviando": 0, "borrando": 0, "decisiones": [], "sin_contrato": 0, "sin_tocar": []}
        if not cliente_id or not propia or str(propia["_id"]) != dueno_id:
            self._ctr_error("La relación de esta conexión no es de esta empresa.", 409)
        alla = {str(d.get("id") or ""): d for d in p.get("documentos") or [] if isinstance(d, dict)}
        mios = {str(r["_id"]): r.get("answers") or {} for r in yo._ctr_find(yo.DOCUMENTOS_FORM, {
            f"answers.{f['dueno_empresa_id']}": dueno_id,
            f"answers.{f['compartido_con']}.{f['compartido_con_id']}": cliente_id})}
        borrados_alla = {str(i) for i in p.get("borrados") or []}
        en_contrato = yo._sync_sujetos_en_contrato(relacion_id)
        enviar, decisiones, sin_contrato, sin_tocar = [], [], 0, []
        for documento_id, a in mios.items():
            d = alla.get(documento_id)
            versiones, suyas = len(a.get(f["versiones"]) or []), int((d or {}).get("versiones") or 0)
            aqui = _huellas_comentarios(f, yo._doc_comentarios_para(a, cliente_id))
            suyos = (d or {}).get("comentarios") or []
            # Un hilo lleno ya no recibe comentarios: no se insiste cada día.
            le_faltan = len(suyos) < MAX_COMENTARIOS and set(aqui) - set(suyos)
            me_faltan = len(aqui) < MAX_COMENTARIOS and set(suyos) - set(aqui)
            if (d is None and documento_id in borrados_alla) or versiones < suyas:
                sin_tocar.append(documento_id)  # allá lo borraron o tienen más versiones: no se pisa
                continue
            otro_req = (d or {}).get("requerimiento") is not None and d["requerimiento"] != yo._eqv_req_de(a, cliente_id)
            # La decisión de una versión anterior o de otro requerimiento no se acepta:
            # primero le llega lo nuevo.
            if d is not None and versiones == suyas and not otro_req:
                suya = (d.get("decision"), str(d.get("fecha") or ""))
                if me_faltan or (suya[0] in ("Aprobado", "Rechazado")
                                 and suya != yo._sync_decision_de(a, cliente_id)):
                    # Lo mío sale hasta la siguiente corrida: si se manda antes de recibir
                    # su decisión, le pisaría el motivo del rechazo en la versión.
                    decisiones.append(documento_id)
                    continue
            if d is None or versiones > suyas or otro_req or le_faltan:
                if en_contrato(a):
                    enviar.append(documento_id)
                else:
                    sin_contrato += 1
        # Lo que tiene y yo ya no comparto: solo se le pide borrar lo que borré.
        sobran = [i for i in alla if i not in mios]
        borrados = {str(r["_id"]) for r in yo.cr.find(
            {"_id": {"$in": [ObjectId(i) for i in sobran if ObjectId.is_valid(i)]}, "form_id": yo.DOCUMENTOS_FORM,
             "deleted_at": {"$exists": True}}, {"_id": 1})} if sobran else set()
        # Si el cliente ya lo revisó no se borra (_sync_in_documento lo rechaza).
        borrar = [i for i in sobran if i in borrados and alla[i].get("decision") not in ("Aprobado", "Rechazado")]
        if enviar or borrar:
            threading.Thread(target=yo._sync_mandar_faltantes, daemon=True,
                             args=(yo.sync_conexion(relacion_id, "Contratista"), enviar, borrar,
                                   p.get("lote") is True)).start()
        return {"enviando": len(enviar), "borrando": len(borrar), "decisiones": decisiones,
                "sin_contrato": sin_contrato, "sin_tocar": sin_tocar + [i for i in sobran if i not in borrar]}

    def _sync_sujetos_en_contrato(self, relacion_id):
        """fn(answers) -> True si el cliente acepta ese documento: es de la empresa, o
        su empleado o equipo está en un contrato de la relación (la misma regla de
        _sync_in_documento)."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fc = self.ctr_f["contratos_de_servicio"]
        ids = {"Persona": set(), "Equipo": set()}
        for c in self._ctr_find(self.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": relacion_id}):
            a = c.get("answers") or {}
            ids["Persona"] |= {str(x.get(fc["empleado_id"]) or "") for x in a.get(fc["empleados"]) or []}
            tipos = {str(x.get(fc["equipo_id"]) or "") for x in a.get(fc["equipos"]) or []}
            # El cliente omite los activos de un tipo que su contrato ya no pide.
            ids["Equipo"] |= tipos | {str(x.get(fc["activo_id"]) or "") for x in a.get(fc["activos"]) or []
                                      if str(x.get(fc["activo_equipo_id"]) or "") in tipos}

        def aceptado(a):
            tipo = label(AMBITOS_DOC, a.get(f["dueno_tipo"]))
            if tipo not in ids:
                return tipo in (None, "Empresa")
            sujeto = str(a.get(f["dueno_empleado_id" if tipo == "Persona" else "dueno_equipo_id"]) or "")
            return bool(sujeto) and sujeto in ids[tipo]
        return aceptado

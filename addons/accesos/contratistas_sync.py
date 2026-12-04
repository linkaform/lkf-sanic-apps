# -*- coding: utf-8 -*-
"""Sincronización entre cuentas de Contratistas (cliente <-> contratista).

Diseño de la junta del 2026-12-03: el mismo registro vive en la cuenta del
cliente y en la del contratista con el MISMO ObjectID, y se escribe directo
por ese id en la otra cuenta con su API key (no conexiones de LinkaForm).

Comprobado contra la API (pruebas del paso 0):
- POST a form_answer con "id" crea el registro con ese ObjectID ("_id" se
  ignora). Repetir el id responde 400 code 8 "El id del registro no es
  único"; ahí se actualiza con PATCH. Así repetir una escritura no duplica.
- Leer un registro por id pide el JWT del login; con el header ApiKey
  responde 440.

`SyncRemoto` arma su propia configuración del SDK: la global
(linkaform_api.settings.config, JWTAwareConfig) resuelve JWT_KEY contra el
JWT de la request en curso, y escribiría en la otra cuenta con la identidad
del usuario que llamó.
"""
from linkaform_api import lkf_models, utils

AMBITOS_DOC = ["Empresa", "Persona", "Equipo"]


def label(opciones, valor):
    from .contratistas_contratos import label as _label
    return _label(opciones, valor)

PROPS = {
    "device_properties": {
        "System": "Script",
        "Module": "Accesos",
        "Process": "Contratistas · sincronización",
        "File": "accesos/contratistas_sync.py",
    }
}

ID_NO_UNICO = 8

# Datos de identidad y conexión que nunca se heredan de la cuenta local.
_PROPIOS = (
    "USERNAME", "APIKEY", "API_KEY", "PASS", "JWT_KEY", "APIKEY_JWT_KEY",
    "USER_ID", "ACCOUNT_ID", "USER", "MONGODB_USER", "MONGODB_PASSWORD",
    "MONGO_URI", "MONGO_CR",
)


class SyncError(Exception):
    def __init__(self, msg, res=None):
        super().__init__(msg)
        self.res = res


class _Settings:
    """settings con config propio; lo demás (MONGODB_URI, etc.) del original."""

    def __init__(self, base, config):
        self._base = base
        self.config = config

    def __getattr__(self, name):
        return getattr(self._base, name)


class SyncRemoto:
    """Lee y escribe registros en otra cuenta de LinkaForm con su API key."""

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
            raise SyncError(f"No se pudo entrar a la cuenta remota con {username}", user)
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

    def form_id(self, form_name):
        """Id de la forma en la cuenta remota (cambia de cuenta a cuenta)."""
        fid = self.lkm.form_id(form_name, "id")
        if not fid:
            raise SyncError(f"La cuenta {self.account_id} no tiene instalada la forma {form_name}")
        return fid

    def _metadata(self, form_id, answers, accion):
        md = self.api.get_metadata(form_id=form_id)
        props = {"device_properties": {**PROPS["device_properties"], "Action": accion}}
        md.update({"properties": props, "answers": answers})
        return md

    def upsert(self, form_id, record_id, answers, accion="sync"):
        """Crea el registro con ese ObjectID o, si ya existe, lo reemplaza.

        patch_record no mergea: `answers` debe ir completo.
        Regresa "creado" o "actualizado".
        """
        record_id = str(record_id)
        md = self._metadata(form_id, answers, accion)
        md["id"] = record_id
        res = self.api.post_forms_answers(md)
        if res.get("status_code") in (200, 201, 202):
            return "creado"
        if (res.get("json") or {}).get("code") != ID_NO_UNICO:
            raise SyncError(f"No se pudo crear {record_id} en la cuenta {self.account_id}", res)
        res = self.api.patch_record(data=self._metadata(form_id, answers, accion), record_id=record_id)
        if res.get("status_code") not in (200, 201, 202):
            raise SyncError(f"No se pudo actualizar {record_id} en la cuenta {self.account_id}", res)
        return "actualizado"

    def get(self, record_id):
        """Registro por ObjectID, o None si no existe en la cuenta remota."""
        url = self.api.api_url.form["set_form_answer"]["url"] + f"{record_id}/"
        res = self.api.network.dispatch(url=url, method="GET", use_jwt=True)
        if res.get("status_code") == 404:
            return None
        if res.get("status_code") != 200:
            raise SyncError(f"No se pudo leer {record_id} de la cuenta {self.account_id}", res)
        return res.get("json")


# --------------------------------------------------------------- contratos
#
# Paso 2 (contrato entre cuentas). La empresa contratista de la cuenta del
# cliente lleva en `cuenta_id` el número de cuenta de Clave10 del contratista.
# Al crear el contrato se copian a esa cuenta, con el MISMO ObjectID, la
# empresa del cliente, la relación y el contrato, este en Pendiente. Las
# referencias a la empresa contratista se cambian por la empresa propia de la
# cuenta del contratista (allá es otro registro). Servicios, perfiles,
# ubicaciones y empleados viajan con su id de la cuenta del cliente: solo
# sirven por el nombre hasta que se sincronicen (paso 3).

# TEMPORAL: mientras no exista la forma Conexiones, la API key de la otra
# cuenta sale de accounts.ini (solo en local).
ACCOUNTS_INI = (
    "/srv/lkf-sanic-app/secrets/accounts.ini",
    "/srv/addons/secrets/accounts.ini",
)


def _credenciales(cuenta_id):
    import configparser
    import os

    rutas = [os.environ["LKF_SYNC_ACCOUNTS_INI"]] if os.environ.get("LKF_SYNC_ACCOUNTS_INI") else ACCOUNTS_INI
    for ruta in rutas:
        if not os.path.exists(ruta):
            continue
        cat = configparser.ConfigParser(interpolation=None)
        cat.read(ruta)
        for sec in cat.sections():
            if cat.get(sec, "account_id", fallback="") == str(cuenta_id):
                return cat.get(sec, "username"), cat.get(sec, "apikey")
    raise SyncError(f"No hay credenciales para la cuenta {cuenta_id}")


def _opt(label):
    from .contratistas_contratos import opt
    return opt(label)


class SyncContratosMixin:
    """Se mezcla en Accesos junto con ContratosMixin (usa sus helpers _ctr_*)."""

    def sync_mi_cuenta(self):
        """Cuenta a la que está ligado este servicio. Primero la config: dentro de
        una request, self.user es el usuario del JWT aunque el servicio sea el de
        la otra cuenta (sync_servicio)."""
        u = self.user or {}
        return str(self.settings.config.get("ACCOUNT_ID") or u.get("parent_id") or "")

    def sync_remoto(self, cuenta_id):
        cache = self.__dict__.setdefault("_sync_remotos", {})
        cuenta_id = str(cuenta_id)
        if cuenta_id not in cache:
            username, api_key = _credenciales(cuenta_id)
            remoto = SyncRemoto(self.settings, username, api_key)
            if str(remoto.account_id) != cuenta_id:
                raise SyncError(f"Las credenciales de la cuenta {cuenta_id} son de la {remoto.account_id}")
            cache[cuenta_id] = remoto
        return cache[cuenta_id]

    def sync_servicio(self, cuenta_id):
        """Este mismo servicio, pero sobre la cuenta `cuenta_id`: para correr ahí
        la lógica de contratos (estatus, historial, cumplimiento) con sus datos."""
        cache = self.__dict__.setdefault("_sync_servicios", {})
        cuenta_id = str(cuenta_id)
        if cuenta_id not in cache:
            cache[cuenta_id] = type(self)(self.sync_remoto(cuenta_id).settings)
        return cache[cuenta_id]

    def sync_es_espejo(self, contrato_answers):
        """True si el contrato llegó de la cuenta del cliente (esta es la del
        contratista): ahí manda el cliente."""
        fc = self.ctr_f["contratos_de_servicio"]
        return bool(self.sync_cuenta_de_empresa((contrato_answers or {}).get(fc["cliente_id"])))

    def sync_cuenta_de_empresa(self, empresa_id):
        """Cuenta de Clave10 de una empresa, o None si no usa Clave10 o es esta cuenta."""
        rec = self._ctr_get(self.EMPRESAS_FORM, empresa_id) if empresa_id else None
        cuenta = str(((rec or {}).get("answers") or {}).get(self.ctr_f["empresas"]["cuenta_id"]) or "").strip()
        return cuenta if cuenta and cuenta != self.sync_mi_cuenta() else None

    def _sync_empresa_propia_remota(self, remoto):
        f = self.ctr_f["empresas"]
        cr = remoto.lkm.get_db_cr(collection="form_answer")
        rec = cr.find_one({
            "form_id": remoto.form_id("empresas"),
            "deleted_at": {"$exists": False},
            f"answers.{f['es_propia']}": _opt("Sí"),
        }, {"answers": 1})
        if not rec:
            raise SyncError(f"La cuenta {remoto.account_id} no tiene empresa propia registrada")
        return rec

    def sync_contrato_a_contratista(self, contrato_id):
        """Copia el contrato (Pendiente), su relación y la empresa del cliente a la
        cuenta del contratista. Regresa la cuenta destino o None si no aplica."""
        fc, fr, fe = (self.ctr_f[k] for k in ("contratos_de_servicio", "relaciones_entre_empresas", "empresas"))
        contrato = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        a = dict(contrato.get("answers") or {})
        cuenta = self.sync_cuenta_de_empresa(a.get(fc["contratista_id"]))
        if not cuenta:
            return None
        remoto = self.sync_remoto(cuenta)
        propia_remota = self._sync_empresa_propia_remota(remoto)
        contratista_id = str(propia_remota["_id"])
        contratista = (propia_remota.get("answers") or {}).get(fe["razon_social"]) or a.get(fc["contratista"])

        cliente = self._ctr_get(self.EMPRESAS_FORM, a.get(fc["cliente_id"]))
        ce = dict(cliente.get("answers") or {})
        ce[fe["es_propia"]] = _opt("No")
        ce[fe["cuenta_id"]] = self.sync_mi_cuenta()
        remoto.upsert(remoto.form_id("empresas"), cliente["_id"], ce, "sync_empresa_cliente")

        relacion = self._ctr_get(self.RELACIONES_FORM, a.get(fc["relacion_id"]))
        ra = dict(relacion.get("answers") or {})
        ra[fr["contratista_id"]], ra[fr["contratista"]] = contratista_id, contratista
        remoto.upsert(remoto.form_id("relaciones_entre_empresas"), relacion["_id"], ra, "sync_relacion")

        a[fc["contratista_id"]], a[fc["contratista"]] = contratista_id, contratista
        a[fc["relacion"]] = f"{a.get(fc['cliente'])} → {contratista}"
        a[fc["estatus_manual"]] = _opt("Pendiente")
        a[fc["estatus"]] = _opt("Pendiente")
        remoto.upsert(remoto.form_id("contratos_de_servicio"), contrato["_id"], a, "sync_contrato")
        # Al crear, el motor corrió antes de que existiera allá: se mandan ahora.
        self.sync_cumplimiento_a_contratista(contrato["_id"])
        return cuenta

    # ------------------------------------------------------------ documentos
    #
    # Paso 3b. El documento es del contratista y vive en su cuenta; se copia, con
    # el MISMO ObjectID, a la cuenta de cada cliente con quien se comparte para que
    # su motor lo vea (fila "Por revisar") y lo revise. La decisión del cliente
    # (aprobaciones) regresa igual. Lo único que cambia de cuenta a cuenta es la
    # empresa dueña: en la del cliente es la empresa contratista que él dio de alta.
    # Solo documentos de empresa: empleados y equipos son otros registros en cada
    # cuenta.

    def _sync_doc_destinos(self, a):
        """[(cuenta, dueño_id_allá, dueño_nombre_allá, cliente_id)] a donde va el
        documento. cliente_id = a quién recalcularle allá (None: allá es espejo)."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        if label(AMBITOS_DOC, a.get(f["dueno_tipo"])) not in (None, "Empresa"):
            return []
        duena = str(a.get(f["dueno_empresa_id"]) or "")
        cuenta_duena = self.sync_cuenta_de_empresa(duena)
        if cuenta_duena:
            # Soy el cliente: regresa a la cuenta del contratista, a su empresa propia.
            propia = self._sync_empresa_propia_remota(self.sync_remoto(cuenta_duena))
            nombre = (propia.get("answers") or {}).get(self.ctr_f["empresas"]["razon_social"]) or ""
            return [(cuenta_duena, str(propia["_id"]), nombre, None)]
        destinos = []
        for x in a.get(f["compartido_con"]) or []:
            cliente_id = str(x.get(f["compartido_con_id"]) or "")
            cuenta = self.sync_cuenta_de_empresa(cliente_id)
            if not cuenta:
                continue
            # La relación tiene el mismo id en las dos cuentas; allá dice quién soy.
            rel = self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['cliente_id']}": cliente_id,
                                                        f"answers.{fr['contratista_id']}": duena}, one=True)
            otro = self.sync_servicio(cuenta)
            rel_alla = otro._ctr_get(otro.RELACIONES_FORM, str(rel["_id"])) if rel else None
            if not rel_alla:
                continue
            ra = rel_alla.get("answers") or {}
            destinos.append((cuenta, str(ra.get(fr["contratista_id"]) or ""), ra.get(fr["contratista"]) or "", cliente_id))
        return destinos

    def sync_documento(self, documento_id, borrado=None):
        """Deja el documento igual en las otras cuentas (o lo borra allá si
        `borrado` trae sus answers) y recalcula al cliente."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        if borrado is not None:
            a = borrado
        else:
            rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id)
            if not rec:
                return []
            a = rec.get("answers") or {}
        hechos = []
        for cuenta, dueno_id, dueno, cliente_id in self._sync_doc_destinos(a):
            otro = self.sync_servicio(cuenta)
            if borrado is not None:
                if otro._ctr_get(otro.DOCUMENTOS_FORM, documento_id):
                    otro.lkf_api.patch_record_list({"deleted_objects": [f"/api/infosync/form_answer/{documento_id}/"]})
                accion = "borrado"
            else:
                x = {**a, f["dueno_empresa_id"]: dueno_id, f["dueno_empresa"]: dueno}
                accion = self.sync_remoto(cuenta).upsert(otro.DOCUMENTOS_FORM, documento_id, x, "sync_documento")
            if cliente_id:
                # Su motor pone la fila en Por revisar (o la regresa) y la manda acá.
                otro._doc_recalcular(dueno_id, {cliente_id})
            hechos.append({"cuenta": cuenta, "accion": accion})
        return hechos

    def _sync_documento_seguro(self, documento_id, borrado=None):
        try:
            return self.sync_documento(documento_id, borrado)
        except Exception as e:  # noqa: BLE001
            print(f"[sync] documento {documento_id} no se pudo mandar: {e}")
            return [{"error": str(e)[:300]}]

    def upload_documento(self, documento):
        out = super().upload_documento(documento)
        self._sync_documento_seguro(str(out.get("id")))
        return out

    def review_documento(self, documento_id, decision, motivo=""):
        out = super().review_documento(documento_id, decision, motivo)
        self._sync_documento_seguro(str(documento_id))
        return out

    def comment_documento(self, documento_id, texto):
        out = super().comment_documento(documento_id, texto)
        self._sync_documento_seguro(str(documento_id))
        return out

    def update_compartido_documento(self, documento_id, compartido_con):
        out = super().update_compartido_documento(documento_id, compartido_con)
        self._sync_documento_seguro(str(documento_id))
        return out

    def delete_documento(self, documento_id):
        rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id) if self.DOCUMENTOS_FORM else None
        out = super().delete_documento(documento_id)
        if rec:
            self._sync_documento_seguro(str(documento_id), borrado=rec.get("answers") or {})
        return out

    # Lo que el cliente manda del contrato además de las filas.
    _SYNC_CAMPOS_CONTRATO = ("estatus", "cumplimiento_pct", "cumplimiento_contrato_pct",
                             "cumplimiento_empleados_pct", "cumplimiento_periodicos_pct")

    def sync_cumplimiento_seguro(self, contrato_id):
        """sync_cumplimiento_a_contratista sin tumbar al motor si la otra cuenta falla."""
        try:
            return self.sync_cumplimiento_a_contratista(contrato_id)
        except Exception as e:  # noqa: BLE001
            print(f"[sync] cumplimiento de {contrato_id} no se pudo mandar: {e}")
            return {"error": str(e)[:300]}

    def sync_cumplimiento_a_contratista(self, contrato_id):
        """Paso 3a: deja en la cuenta del contratista las filas de cumplimiento del
        contrato (mismo ObjectID, empresa = su empresa propia), su estatus y sus %.
        Solo escribe lo que cambió. None si el contratista no tiene cuenta o el
        contrato aún no está allá."""
        fc = self.ctr_f["contratos_de_servicio"]
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        contrato = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        if not contrato:
            return None
        a = contrato.get("answers") or {}
        cuenta = self.sync_cuenta_de_empresa(a.get(fc["contratista_id"]))
        if not cuenta:
            return None
        otro = self.sync_servicio(cuenta)
        alla = otro._ctr_get(otro.CONTRATOS_FORM, contrato_id)
        if not alla:
            return None
        aa = alla.get("answers") or {}
        empresa_id, empresa = aa.get(fc["contratista_id"]), aa.get(fc["contratista"])

        filtro = {f"answers.{fcu['contrato_id']}": str(contrato_id)}
        aqui = {str(r["_id"]): r for r in self._ctr_find(self.CUMPLIMIENTO_FORM, filtro)}
        alla_filas = {str(r["_id"]): r for r in otro._ctr_find(otro.CUMPLIMIENTO_FORM, filtro)}
        remoto = self.sync_remoto(cuenta)
        escritas = 0
        for rid, r in aqui.items():
            x = {**(r.get("answers") or {}), fcu["sujeto_empresa_id"]: empresa_id, fcu["sujeto_empresa"]: empresa}
            actual = (alla_filas.get(rid) or {}).get("answers") or {}
            if rid not in alla_filas or any(actual.get(k) != v for k, v in x.items()):
                remoto.upsert(otro.CUMPLIMIENTO_FORM, rid, x, "sync_cumplimiento")
                escritas += 1
        sobran = [i for i in alla_filas if i not in aqui]
        if sobran:
            otro.lkf_api.patch_record_list({"deleted_objects": [f"/api/infosync/form_answer/{i}/" for i in sobran]})

        nuevos = {fc[k]: a.get(fc[k]) for k in self._SYNC_CAMPOS_CONTRATO}
        if any(aa.get(k) != v for k, v in nuevos.items()):
            otro._ctr_patch(otro.CONTRATOS_FORM, str(contrato_id), {**aa, **nuevos}, "sync_cumplimiento")
        return {"cuenta": cuenta, "filas": len(aqui), "escritas": escritas, "borradas": len(sobran)}

    def aceptar_contrato(self, contrato_id):
        """El contratista acepta un contrato Pendiente. El estatus nuevo lo decide
        la cuenta del cliente, que es la que tiene los requerimientos (aquí no se
        ven hasta el paso 3): Activo, o En documentación si falta un limitante."""
        from .contratistas_contratos import ESTATUS_MANUAL_TODOS, label

        rec = self._ctr_contrato_visible(contrato_id)
        f = self.ctr_f["contratos_de_servicio"]
        a = rec.get("answers") or {}
        if label(ESTATUS_MANUAL_TODOS, a.get(f["estatus_manual"])) != "Pendiente":
            self._ctr_error("El contrato no está pendiente de aceptar.", 409)
        if self.ctr_empresa_activa_id() != str(a.get(f["contratista_id"]) or ""):
            self._ctr_error("Solo el contratista puede aceptar el contrato.", 403)
        cuenta_cliente = self.sync_cuenta_de_empresa(a.get(f["cliente_id"]))
        if not cuenta_cliente:
            self._ctr_error("El cliente de este contrato no tiene cuenta de Clave10.", 409)
        cliente = self.sync_servicio(cuenta_cliente)
        del_cliente = cliente._ctr_get(cliente.CONTRATOS_FORM, contrato_id)
        if not del_cliente:
            self._ctr_error("El contrato ya no existe en la cuenta del cliente.", 409)

        extra = [("Estatus", "Contrato aceptado por el contratista",
                  {"estatus_manual": "Pendiente"}, {"estatus_manual": None})]
        # Primero el cliente: si falla, aquí sigue Pendiente y se puede reintentar.
        # Ahí se recalcula el estatus, queda el evento en su historial y corre su
        # motor de cumplimiento.
        del_cliente_out = cliente._ctr_guardar_cambio(
            del_cliente, {f["estatus_manual"]: None}, "aceptar_contrato", eventos_extra=extra)
        out = self._ctr_guardar_cambio(rec, {f["estatus_manual"]: None}, "aceptar_contrato", eventos_extra=extra)

        estatus = del_cliente_out.get("estatus")
        if estatus and out.get("estatus") != estatus:
            a = {**(self._ctr_get(self.CONTRATOS_FORM, contrato_id).get("answers") or {}), f["estatus"]: _opt(estatus)}
            self._ctr_patch(self.CONTRATOS_FORM, contrato_id, a, "aceptar_contrato")
            out = self.ctr_contrato_out(self._ctr_get(self.CONTRATOS_FORM, contrato_id))
        return out

# -*- coding: utf-8 -*-
"""Conexiones entre cuentas de Contratistas: invitación y alta (paso 2).

1. El cliente invita desde una relación (`invitar_conexion`): su Conexión nace
   Invitada con un token de un uso (solo se guarda su hash, vence en 7 días). El
   front arma la liga con el token.
2. El contratista abre la liga con sesión en SU cuenta: `ver_invitacion` (cuenta
   del cliente, pública) dice quién lo invita.
3. Acepta (`aceptar_conexion`, en su cuenta): da de alta su usuario de relación
   y llama `canjear_invitacion` (cuenta del cliente, pública) con el token y las
   credenciales de ese usuario, cifradas.
4. El cliente entra con esas credenciales (así sabe de qué cuenta son), da de
   alta su propio usuario de relación, deja la Conexión Aceptada y responde con
   sus credenciales, cifradas. El contratista guarda su Conexión Aceptada y le
   pide los contratos que ya existían.
   Con las credenciales llega el _id de la empresa propia del contratista: si
   el cliente lo tenía dado de alta con otro, le cambia el _id y repunta sus
   referencias (`cnx_cambiar_id_empresa`), así contratista_id, dueño de
   documentos, etc. son el mismo id en las dos cuentas.

Las API keys viajan solo entre servidores, cifradas con una llave X25519
efímera (ECDH): el cliente publica su llave pública en ver_invitacion (privada
derivada de su APIKEY + el hash del token, así no se guarda), el contratista
manda la suya en el canje. Por el runner solo pasan llaves públicas y texto
cifrado; aunque registre petición y respuesta, no se pueden leer. Guardadas, cada cuenta las cifra con su
propia APIKEY (`sync_guardar_api_key`): no hay llave compartida que configurar. Los usuarios de relación se crean al
aceptar; si algo falla a medias se puede reintentar: el alta reusa el usuario
por nombre (`sync-<cuenta remota>-<folio de la relación>`).
"""
import base64
import hashlib
import json
import os
import secrets
import threading
from datetime import datetime, timedelta

import pytz
import requests
from bson import ObjectId

from .candado_procesos import CandadoProcesos
from .contratistas_invitaciones import inv_texto
from .contratistas_registro import EMAIL_RE
from .contratistas_sync import (
    ESTADOS_CONEXION,
    ROLES,
    SCRIPT_SYNC,
    SyncError,
    _opt,
    detalle_error,
    label,
    sync_cifrar,
    sync_descifrar,
)

SCRIPT_CONEXIONES = "conexiones_sdk.py"
VIGENCIA_TOKEN = timedelta(days=7)


def _hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def _usuario(mi_cuenta, cuenta, folio):
    """Usuario de relación: LinkaForm solo acepta minúsculas, números, @ + . - (< 75).
    El username es único en toda la plataforma y el folio se repite entre cuentas
    (cada cliente empieza en R-0001): por eso lleva las dos cuentas."""
    import re
    return re.sub(r"[^a-z0-9@+.\-]", "-", f"sync-{mi_cuenta}-{cuenta}-{folio}".lower())[:74]


def _x25519_publica(priv):
    from cryptography.hazmat.primitives import serialization

    crudo = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.urlsafe_b64encode(crudo).decode()


def _x25519_secreto(priv, publica_b64):
    """Secreto compartido (hex) con la llave pública de la otra cuenta."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

    pub = X25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(str(publica_b64)))
    return hashlib.sha256(priv.exchange(pub)).hexdigest()


def _ahora():
    return datetime.now(pytz.utc)


class ConexionesMixin:
    """Se mezcla en Accesos junto con SyncContratosMixin e InvitacionesMixin."""

    CNX_VIGENCIA = VIGENCIA_TOKEN
    cnx_hash = staticmethod(_hash)

    def _cnx_estado(self, rec):
        return label(ESTADOS_CONEXION, ((rec or {}).get("answers") or {}).get(self.ctr_f["conexiones_entre_cuentas"]["estado"]))

    def _cnx_error(self, msg, status=400):
        return self.LKFException({"title": "Conexiones", "msg": msg, "status_code": status})

    def _cnx_requiere_forma(self):
        if not getattr(self, "CONEXIONES_FORM", None):
            self._cnx_error("La forma Conexiones entre cuentas no está instalada en esta cuenta.", 409)

    def _cnx_de_relacion(self, relacion_id):
        fx = self.ctr_f["conexiones_entre_cuentas"]
        return self._ctr_find(self.CONEXIONES_FORM, {f"answers.{fx['relacion_id']}": str(relacion_id),
                                                     f"answers.{fx['estado']}": {"$ne": _opt("Cancelada")}}, one=True)

    def cnx_out(self, rec):
        """Lo que ve el front: nunca credenciales ni el hash."""
        fx = self.ctr_f["conexiones_entre_cuentas"]
        a = rec.get("answers") or {}
        return {
            "id": str(rec["_id"]),
            "relacion_id": a.get(fx["relacion_id"]) or "",
            "relacion": a.get(fx["relacion"]) or "",
            "cuenta_remota": a.get(fx["cuenta_remota"]) or "",
            "rol": label(ROLES, a.get(fx["rol_local"])),
            "estado": label(ESTADOS_CONEXION, a.get(fx["estado"])),
            "email_invitado": a.get(fx["email_invitado"]) or "",
            "token_vence": a.get(fx["token_vence"]) or "",
            "vencida": self._cnx_estado(rec) in ("Invitada", "Solicitud pendiente")
            and str(a.get(fx["token_vence"]) or "") < _ahora().strftime("%Y-%m-%d %H:%M:%S"),
            "invitado": a.get(fx["invitado"]) or "",
            "invitada_fecha": a.get(fx["invitada_fecha"]) or "",
            "solicitud": self._cnx_solicitud(a),
        }

    def _cnx_solicitud(self, a):
        """Registro corto del invitado sin cuenta, o None."""
        try:
            return json.loads(a.get(self.ctr_f["conexiones_entre_cuentas"]["solicitud"]) or "null")
        except ValueError:
            return None

    # ------------------------------------------------- usuario de relación

    def _cnx_api(self):
        c = self.settings.config
        return f"{c.get('PROTOCOL') or 'https'}://{c.get('HOST') or 'app.linkaform.com'}/api/infosync"

    def _cnx_jwt_cuenta(self):
        """JWT del dueño de la cuenta (login con la API key de la cuenta)."""
        c = self.settings.config
        r = requests.post(f"{self._cnx_api()}/user_admin/login/",
                          json={"username": c.get("USERNAME"), "api_key": c.get("APIKEY")}, timeout=60)
        j = r.json() if r.content else {}
        if r.status_code != 200 or not j.get("jwt"):
            self._cnx_error(f"La cuenta no pudo iniciar sesión con su API key (HTTP {r.status_code}).", 500)
        return j["jwt"], (j.get("user") or {}).get("id")

    def cnx_alta_usuario(self, username, nombre):
        """Usuario de relación en ESTA cuenta, listo para que la otra lo use:
        activo, con licencia, con API key y con sync_sdk.py compartido. Si ya
        existe (reintento) lo reusa. Regresa (user_id, api_key)."""
        api = self._cnx_api()
        lk = self.sync_yo_remoto().api  # como la cuenta, no como quien llama
        jwt, owner_id = self._cnx_jwt_cuenta()
        h = {"Authorization": f"Bearer {jwt}"}

        def buscar():
            objs = requests.get(f"{api}/user_admin/?limit=0", headers=h, timeout=60).json().get("objects", [])
            return next((o for o in objs if o.get("username") == username), None)

        u = buscar()
        if not u:
            pw = secrets.token_urlsafe(24)  # nadie la usa: entra con API key
            res = lk.create_user({
                "first_name": nombre[:60], "username": username, "email": f"{username}@example.com",
                "password": pw, "password2": pw, "position": "Usuario de relación", "permissions": []})
            u = buscar()
            if not u:
                self._cnx_error(f"No se pudo crear el usuario de relación {username}: "
                                f"{str(res.get('json') or res.get('status_code'))[:200]}", 500)
        if not u.get("is_active"):
            lk.activate_user(username)

        lic = requests.get(f"{api}/licenses/?limit=0", headers=h, timeout=60).json().get("objects", [])
        if not any(str(o.get("user_id") or "") == str(u["id"]) for o in lic):
            libre = next((o for o in lic if not o.get("user_id")), None)
            if not libre:
                self._cnx_error("La cuenta no tiene licencias libres para el usuario de relación.", 409)
            c = self.settings.config
            r = requests.post(f"{api}/licenses/allocate/", json=[{"username": username, "token": libre["token"]}],
                              headers={"Authorization": f"ApiKey {c.get('USERNAME')}:{c.get('APIKEY')}"}, timeout=60)
            if r.status_code != 200:
                self._cnx_error(f"No se pudo asignar licencia a {username} (HTTP {r.status_code}).", 500)

        detalle = requests.get(f"{api}/user_admin/{u['id']}/", headers=h, timeout=60).json()
        if not detalle.get("api_key"):
            requests.post(f"{api}/user_admin/create_lkf_apikey/", json={"user_id": u["id"]}, headers=h, timeout=60)
            detalle = requests.get(f"{api}/user_admin/{u['id']}/", headers=h, timeout=60).json()
        api_key = detalle.get("api_key")
        if not api_key:
            self._cnx_error(f"No se pudo generar la API key de {username}.", 500)

        self._cnx_compartir_sync(lk, api, h, owner_id, u["id"])
        return str(u["id"]), api_key

    def _cnx_compartir_sync(self, lk, api, h, owner_id, user_id):
        """Comparte SOLO sync_sdk.py con el usuario de relación (el runner no le
        deja correr nada que no tenga compartido)."""
        r = requests.get(f"{api}/user_admin/{owner_id}/scripts/?limit=0&flat=true", headers=h, timeout=60)
        script = next((o for o in (r.json() if r.status_code == 200 else {}).get("objects", [])
                       if o.get("name") == SCRIPT_SYNC), None)
        if not script:
            if json.loads(os.environ.get("LKF_SYNC_RUN_URLS") or "{}"):
                return  # local: el miniback corre por nombre y no pide compartir
            self._cnx_error(f"{SCRIPT_SYNC} no está instalado en esta cuenta.", 409)
        res = lk.share_script({"file_shared": f"/api/infosync/get_scripts/{script['id']}/",
                                         "owner": f"/api/infosync/user/{user_id}/", "perm": "can_read_item"})
        if res.get("status_code") not in (200, 201, 202, 400):  # 400 = ya estaba compartido
            self._cnx_error(f"No se pudo compartir {SCRIPT_SYNC} (HTTP {res.get('status_code')}).", 500)

    # -------------------------------------------------- cuenta del cliente

    def invitar_conexion(self, relacion_id, email="", mensaje="", origen=""):
        """Conexión Invitada de la relación (o token nuevo si ya estaba
        invitada). Regresa el token: solo se ve aquí. Con correo, manda la liga."""
        self._cnx_requiere_forma()
        fx, fr = self.ctr_f["conexiones_entre_cuentas"], self.ctr_f["relaciones_entre_empresas"]
        rel = self._rel_visible(str(relacion_id or ""))
        ra = rel.get("answers") or {}
        if self.ctr_empresa_activa_id() != str(ra.get(fr["cliente_id"]) or ""):
            self._cnx_error("Solo el cliente de la relación puede invitar al contratista.", 403)
        previa = self._cnx_de_relacion(rel["_id"])
        if previa and self._cnx_estado(previa) not in ("Invitada", "Solicitud pendiente"):
            self._cnx_error("Esta relación ya tiene una conexión con la cuenta del contratista.", 409)
        email = str(email or "").strip().lower() or ((previa or {}).get("answers") or {}).get(fx["email_invitado"]) or ""
        if email and not EMAIL_RE.match(email):
            self._cnx_error("Escribe un correo válido.")
        token = secrets.token_urlsafe(32)
        a = dict((previa or {}).get("answers") or {})
        a.update({
            fx["relacion_id"]: str(rel["_id"]),
            fx["relacion"]: f"{ra.get(fr['cliente']) or ''} → {ra.get(fr['contratista']) or ''}",
            fx["rol_local"]: _opt("Cliente"), fx["estado"]: a.get(fx["estado"]) or _opt("Invitada"),
            fx["email_invitado"]: email,
            fx["invitado"]: ra.get(fr["contratista"]) or "", fx["mensaje"]: inv_texto(mensaje, 500),
            fx["invitada_fecha"]: _ahora().strftime("%Y-%m-%d %H:%M:%S"),
            fx["token_hash"]: _hash(token),
            fx["token_vence"]: (_ahora() + self.inv_vigencia(a)).strftime("%Y-%m-%d %H:%M:%S"),
        })
        yo = self.sync_yo_remoto()
        conexion_id = str(previa["_id"]) if previa else str(ObjectId())
        yo.upsert(self.CONEXIONES_FORM, conexion_id, a, "invitar_conexion")
        return {"conexion": self.cnx_out(self._ctr_get(self.CONEXIONES_FORM, conexion_id)),
                "cuenta": self.sync_mi_cuenta(), "token": token,
                **self._inv_correo(a, self.sync_mi_cuenta(), conexion_id, token, origen)}

    def _cnx_invitacion(self, conexion_id, token, usada=False):
        """Conexión Invitada (o con su Solicitud de cuenta) cuyo token es este y no ha
        vencido. `usada`: también la ya Aceptada con él, para repetir un canje cuya
        respuesta no llegó (quien la usa revisa que sea la misma cuenta)."""
        self._cnx_requiere_forma()
        fx = self.ctr_f["conexiones_entre_cuentas"]
        rec = self._ctr_get(self.CONEXIONES_FORM, str(conexion_id or ""))
        a = (rec or {}).get("answers") or {}
        if (not rec or not token or self._cnx_estado(rec) not in ("Invitada", "Solicitud pendiente", *(("Aceptada",) if usada else ()))
                or not secrets.compare_digest(str(a.get(fx["token_hash"]) or ""), _hash(token))):
            self._cnx_error("La invitación no es válida o ya se usó.", 404)
        vence = datetime.strptime(a.get(fx["token_vence"]) or "1970-01-01 00:00:00", "%Y-%m-%d %H:%M:%S")
        if pytz.utc.localize(vence) < _ahora():
            self._cnx_error("La invitación venció. Pide una liga nueva.", 410)
        return rec

    def _cnx_privada(self, token_hash):
        """Llave X25519 del cliente para esta invitación: se recalcula, no se guarda."""
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        semilla = f"clave10-cnx-ecdh:{self.settings.config.get('APIKEY')}:{token_hash}"
        return X25519PrivateKey.from_private_bytes(hashlib.sha256(semilla.encode()).digest())

    def ver_invitacion(self, conexion_id, token):
        """Pública (con token): lo que el contratista necesita para decidir."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        fx = self.ctr_f["conexiones_entre_cuentas"]
        rec = self._cnx_invitacion(conexion_id, token, usada=True)
        a = rec.get("answers") or {}
        rel = self._ctr_get(self.RELACIONES_FORM, a.get(fx["relacion_id"]))
        ra = (rel or {}).get("answers") or {}
        invita = label(ROLES, a.get(fx["rol_local"])) or "Cliente"
        cliente, contratista, empresa = ra.get(fr["cliente"]) or "", ra.get(fr["contratista"]) or "", None
        if not rel:  # invitación por correo: la relación nace al aceptar
            empresa = self.cnx_datos_empresa(self.ctr_empresa_propia() or {"_id": ""})
            cliente, contratista = empresa["razon_social"], a.get(fx["invitado"]) or ""
            if invita == "Contratista":
                cliente, contratista = contratista, cliente
        return {"cuenta": self.sync_mi_cuenta(), "relacion_id": a.get(fx["relacion_id"]) or "",
                "relacion_folio": ra.get(fr["folio"]) or "", "cliente": cliente, "contratista": contratista,
                "invita": invita, "invitado": {"razon_social": a.get(fx["invitado"]) or "", "email": a.get(fx["email_invitado"]) or ""},
                "solicitud": self._cnx_estado(rec) == "Solicitud pendiente",
                "aceptada": self._cnx_estado(rec) == "Aceptada",
                **({"empresa": empresa} if invita == "Contratista" else {}),
                "llave": _x25519_publica(self._cnx_privada(a.get(fx["token_hash"])))}

    def _cnx_otra_relacion_conectada(self, rel, cuenta):
        """Folio de otra relación del mismo cliente ya conectada (Aceptada o
        Suspendida) con `cuenta`, o None.

        Una cuenta de contratista tiene una sola empresa propia: dos relaciones
        del mismo cliente con esa cuenta quedan allá como el mismo par
        cliente/contratista, y el sync no sabe por cuál mandar contratos y
        documentos (hallazgo 1 del ensayo del 2026-12-08). Aquí la cuenta puede
        estar como otra empresa (la que ya tiene `cuenta_id`) o como la misma
        empresa en otra relación."""
        fx, fr, fe = (self.ctr_f[k] for k in ("conexiones_entre_cuentas", "relaciones_entre_empresas", "empresas"))
        ra = rel.get("answers") or {}
        empresas = {str(ra.get(fr["contratista_id"]) or "")}
        empresas |= {str(e["_id"]) for e in self._ctr_find(self.EMPRESAS_FORM, {f"answers.{fe['cuenta_id']}": cuenta})}
        empresas.discard("")
        otras = self._ctr_find(self.RELACIONES_FORM, {
            f"answers.{fr['cliente_id']}": str(ra.get(fr["cliente_id"]) or ""),
            f"answers.{fr['contratista_id']}": {"$in": sorted(empresas)},
        })
        for o in otras:
            if str(o["_id"]) == str(rel["_id"]):
                continue
            ca = (self._cnx_de_relacion(o["_id"]) or {}).get("answers") or {}
            if (str(ca.get(fx["cuenta_remota"]) or "") == cuenta
                    and label(ESTADOS_CONEXION, ca.get(fx["estado"])) in ("Aceptada", "Suspendida")):
                return (o.get("answers") or {}).get(fr["folio"]) or str(o["_id"])
        return None

    def canjear_invitacion(self, conexion_id, token, credenciales, llave):
        """Pública (con token). Una a la vez por conexión: dos canjes traslapados
        dejarían credenciales distintas en cada cuenta."""
        self._cnx_invitacion(conexion_id, token, usada=True)  # sin liga válida no se toma el candado
        with self.cnx_candado(conexion_id):
            return self._cnx_canjear(conexion_id, token, credenciales, llave)

    @staticmethod
    def cnx_candado(conexion_id):
        return CandadoProcesos(f"canje_{ObjectId(str(conexion_id))}")

    def _cnx_canjear(self, conexion_id, token, credenciales, llave):
        """El contratista manda su usuario de relación; se
        entra con él para saber de qué cuenta es. Regresa el nuestro.
        Se puede repetir con el mismo token desde la misma cuenta: si la respuesta
        se perdió, aquí ya quedó Aceptada y allá no."""
        fx, fr, fe = (self.ctr_f[k] for k in ("conexiones_entre_cuentas", "relaciones_entre_empresas", "empresas"))
        rec = self._cnx_invitacion(conexion_id, token, usada=True)
        try:
            secreto = _x25519_secreto(self._cnx_privada((rec.get("answers") or {}).get(fx["token_hash"])), llave)
            cred = json.loads(sync_descifrar(credenciales, secreto, "canje"))
        except (SyncError, ValueError, TypeError):
            self._cnx_error("Las credenciales de la invitación no son válidas.", 400)
        r = requests.post(f"{self._cnx_api()}/user_admin/login/",
                          json={"username": cred.get("username"), "api_key": cred.get("api_key")}, timeout=60)
        j = r.json() if r.content else {}
        cuenta = str(((j.get("user") or {}).get("parent_info") or {}).get("id") or "")
        if r.status_code != 200 or not cuenta:
            self._cnx_error("No se pudo entrar con el usuario de relación del contratista.", 400)
        if cuenta == self.sync_mi_cuenta():
            self._cnx_error("No se puede conectar una cuenta consigo misma.", 400)

        a = dict(rec.get("answers") or {})
        if self._cnx_estado(rec) == "Aceptada" and (str(a.get(fx["cuenta_remota"]) or "") != cuenta
                                                    or a.get(fx["usuario_saliente"]) != cred.get("username")):
            self._cnx_error("La invitación no es válida o ya se usó.", 404)
        if label(ROLES, a.get(fx["rol_local"])) != "Cliente":
            self._cnx_error("Esta invitación la acepta un cliente, no un contratista.", 409)
        rel = self._ctr_get(self.RELACIONES_FORM, a.get(fx["relacion_id"]))
        if not rel:  # invitación por correo: la empresa y la relación nacen ahora
            datos = {**(cred.get("empresa") if isinstance(cred.get("empresa"), dict) else {}), "id": cred.get("empresa_id")}
            a[fx["relacion_id"]] = self.cnx_relacion_con_contratista(a.get(fx["relacion_id"]), datos, cuenta)
            self.cnx_liberar_relacion(a[fx["relacion_id"]], rec["_id"])
            rel = self._ctr_get(self.RELACIONES_FORM, a[fx["relacion_id"]])
        ra = (rel or {}).get("answers") or {}
        a[fx["relacion"]] = f"{ra.get(fr['cliente']) or ''} → {ra.get(fr['contratista']) or ''}"
        emp = self._ctr_get(self.EMPRESAS_FORM, ra.get(fr["contratista_id"]))
        previa = str(((emp or {}).get("answers") or {}).get(fe["cuenta_id"]) or "")
        if previa and previa != cuenta:
            self._cnx_error(f"Este contratista ya está registrado con la cuenta {previa}; "
                            f"la invitación no se puede aceptar desde la cuenta {cuenta}.", 409)
        otra = self._cnx_otra_relacion_conectada(rel, cuenta)
        if otra:
            self._cnx_error(f"La cuenta {cuenta} ya está conectada con {ra.get(fr['cliente']) or 'este cliente'} "
                            f"por la relación {otra}. Usa esa relación para sus contratos.", 409)
        # El contratista ya existía aquí con un _id nuestro: toma el de su
        # empresa propia, así contratista_id es igual en las dos cuentas.
        # Antes del alta de usuarios: si falla, la invitación sigue vigente.
        empresa_remota = str(cred.get("empresa_id") or "")
        if emp and empresa_remota and empresa_remota != str(emp["_id"]):
            self.cnx_cambiar_id_empresa(emp["_id"], empresa_remota, cuenta)
            emp = self._ctr_get(self.EMPRESAS_FORM, empresa_remota)
            previa = cuenta
        username = _usuario(self.sync_mi_cuenta(), cuenta, ra.get(fr['folio']) or str(rel['_id'])[-6:])
        user_id, api_key = self.cnx_alta_usuario(username, f"Sync cuenta {cuenta} · {ra.get(fr['contratista']) or ''}")
        a.update({
            fx["cuenta_remota"]: cuenta, fx["estado"]: _opt("Aceptada"),
            fx["usuario_entrante_id"]: user_id, fx["usuario_entrante"]: username,
            fx["usuario_saliente"]: cred["username"], fx["api_key_saliente"]: self.sync_guardar_api_key(cred["api_key"]),
        })  # el token se queda hasta que vence: solo sirve para repetir desde esa misma cuenta
        yo = self.sync_yo_remoto()
        yo.upsert(self.CONEXIONES_FORM, str(rec["_id"]), a, "canjear_invitacion")
        if emp and not previa:
            yo.upsert(self.EMPRESAS_FORM, str(emp["_id"]), {**emp["answers"], fe["cuenta_id"]: cuenta}, "canjear_invitacion")
        return {"cuenta": self.sync_mi_cuenta(), "relacion_id": str(rel["_id"]), "relacion": a.get(fx["relacion"]),
                "credenciales": sync_cifrar(json.dumps({"username": username, "api_key": api_key}), secreto, "canje")}

    # ------------------------------------------ mismo _id de empresa en las dos

    def _cnx_refs_empresa(self):
        """[(form_id, [(grupo o None, campo)])]: lo que apunta a una empresa por _id."""
        F = self.ctr_f
        fr, fc, fd = F["relaciones_entre_empresas"], F["contratos_de_servicio"], F["documentos_de_cumplimiento"]
        refs = [
            (self.RELACIONES_FORM, [(None, fr["cliente_id"]), (None, fr["contratista_id"])]),
            (self.CONTRATOS_FORM, [(None, fc["cliente_id"]), (None, fc["contratista_id"])]),
            (self.DOCUMENTOS_FORM, [(None, fd["dueno_empresa_id"]), (fd["compartido_con"], fd["compartido_con_id"]),
                                    (fd["aprobaciones"], fd["aprobacion_cliente_id"]), (None, fd["no_compartir_con"]),
                                    (fd["comentarios"], fd["comentario_cliente_id"])]),
            (self.CUMPLIMIENTO_FORM, [(None, F["cumplimiento_de_requerimientos"]["sujeto_empresa_id"])]),
            (getattr(getattr(self, "Employee", None), "EMPLEADOS", None), [(None, F["empleados"]["empresa_id"])]),
            (getattr(self, "ACTIVOS_FORM", None), [(None, F["activos_fijos"]["empresa_id"])]),
            (getattr(self, "MANTENIMIENTOS_FORM", None), [(None, F["mantenimientos_de_activos"]["empresa_id"])]),
            (getattr(self, "SANCIONES_FORM", None), [(None, F["sanciones"]["empresa_id"]),
                                                     (None, F["sanciones"]["registra_id"])]),
        ]
        return [(form, campos) for form, campos in refs if form]

    @staticmethod
    def _cnx_repuntar(answers, campos, viejo, nuevo):
        """answers con `viejo` cambiado por `nuevo` en esos campos; None si no lo traía."""
        a, cambio = dict(answers), False

        def otro(valor):  # algunos campos llevan varios ids separados por coma
            ids = str(valor or "").split(",")
            return ",".join(nuevo if i == viejo else i for i in ids) if viejo in ids else None

        for grupo, campo in campos:
            if grupo is None:
                if otro(a.get(campo)):
                    a[campo], cambio = otro(a[campo]), True
            elif isinstance(a.get(grupo), list):
                filas = []
                for x in a[grupo]:
                    if isinstance(x, dict) and otro(x.get(campo)):
                        x, cambio = {**x, campo: otro(x[campo])}, True
                    filas.append(x)
                a[grupo] = filas
        return a if cambio else None

    def cnx_cambiar_id_empresa(self, viejo, nuevo, cuenta, simular=False):
        """Le pone a la empresa `viejo` el _id `nuevo` (el de su empresa propia
        en la cuenta `cuenta` del contratista) y repunta todo lo que la referencia.

        Orden: alta con el _id nuevo (con `cuenta_id`), repunte, baja del
        viejo. Se puede reintentar: sigue con lo que aún apunta a `viejo`.
        `nuevo` llega de la otra cuenta: si ya existe aquí solo se acepta como
        reintento de este mismo cambio. `simular` solo cuenta lo que cambiaría."""
        viejo, nuevo = str(viejo or ""), str(nuevo or "")
        try:
            oid = ObjectId(nuevo)
        except Exception:  # noqa: BLE001
            self._cnx_error("El id de la empresa del contratista no es válido.", 400)
        if viejo == nuevo:
            return {"viejo": viejo, "nuevo": nuevo, "registros": 0, "por_forma": {}}
        cuenta = str(cuenta or "")
        if not cuenta:
            self._cnx_error("Falta la cuenta del contratista.", 400)
        fe = self.ctr_f["empresas"]
        campo = lambda r, k: str(((r or {}).get("answers") or {}).get(fe[k]) or "")  # noqa: E731
        emp_viejo = self._ctr_get(self.EMPRESAS_FORM, viejo)
        if emp_viejo and (campo(emp_viejo, "es_propia") == _opt("Sí")
                          or campo(emp_viejo, "cuenta_id") not in ("", cuenta)):
            self._cnx_error("Esa empresa no es la de la cuenta del contratista.", 409)
        ocupado = self.cr.find_one({"_id": oid}, {"form_id": 1, "answers": 1, "deleted_at": 1})
        if ocupado:
            # Reintento de este mismo cambio: el alta ya se hizo (empresa viva,
            # no propia, de esta cuenta y con el mismo folio, no vacío) o el
            # viejo ya se borró. Cualquier otro registro con ese _id: 409.
            reintento = (ocupado.get("form_id") == self.EMPRESAS_FORM and not ocupado.get("deleted_at")
                         and campo(ocupado, "es_propia") != _opt("Sí") and campo(ocupado, "cuenta_id") == cuenta
                         and (not emp_viejo or (campo(emp_viejo, "folio")
                                                and campo(ocupado, "folio") == campo(emp_viejo, "folio"))))
            if not reintento:
                self._cnx_error("El id de la empresa del contratista ya lo usa otro registro en esta cuenta.", 409)
        elif not emp_viejo:
            self._cnx_error("La empresa del contratista no existe en esta cuenta.", 404)

        cambios, por_forma = [], {}
        for form, campos in self._cnx_refs_empresa():
            fd = self.ctr_f["documentos_de_cumplimiento"]
            varios = {fd["no_compartir_con"], fd["comentario_cliente_id"]}  # ids separados por coma
            ors = [{f"answers.{c}" if g is None else f"answers.{g}.{c}":
                    {"$regex": f"(^|,){viejo}(,|$)"} if c in varios else viejo} for g, c in campos]
            for r in self._ctr_find(form, {"$or": ors}):
                a = self._cnx_repuntar(r.get("answers") or {}, campos, viejo, nuevo)
                if a is not None:
                    cambios.append((form, str(r["_id"]), a))
                    por_forma[form] = por_forma.get(form, 0) + 1
        resumen = {"viejo": viejo, "nuevo": nuevo, "registros": len(cambios), "por_forma": por_forma}
        if simular:
            return resumen
        yo = self.sync_yo_remoto()
        if emp_viejo and not ocupado:
            yo.upsert(self.EMPRESAS_FORM, nuevo, {**emp_viejo["answers"], fe["cuenta_id"]: cuenta}, "cambiar_id_empresa")
        for form, rid, a in cambios:
            yo.reemplazar(form, rid, a, "cambiar_id_empresa")
        if emp_viejo:
            yo.borrar([viejo])
        return resumen

    def _sync_in_pedir_contratos(self, yo, relacion_id, p):
        """El contratista recién conectado pide los contratos que ya existían."""
        fc = self.ctr_f["contratos_de_servicio"]
        hechos = []
        for c in yo._ctr_find(yo.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": relacion_id}):
            try:
                yo.sync_contrato_a_contratista(str(c["_id"]))
                hechos.append(str(c["_id"]))
            except Exception as e:  # noqa: BLE001
                print(f"[sync] contrato {c['_id']} no se pudo mandar: {e}")
        return {"contratos": hechos}

    # ---------------------------------------------- cuenta del contratista

    def _cnx_llamar_publico(self, cuenta, op, payload):
        """Corre conexiones_sdk.py de la otra cuenta sin sesión (público)."""
        locales = json.loads(os.environ.get("LKF_SYNC_RUN_URLS") or "{}")
        url = locales.get(str(cuenta)) or f"{self._cnx_api()}/scripts/run/"
        body = {"script_name": SCRIPT_CONEXIONES, "account_id": int(cuenta), "option": op, **payload}
        r = requests.post(url, json=body, timeout=180)
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code >= 400 or not j.get("success", True) or j.get("error"):
            self._cnx_error(f"La cuenta {cuenta} rechazó la invitación: {detalle_error(j, r.text)[:400]}", 502)
        return ((j.get("response") or {}).get("data")) if "response" in j else j.get("data")

    def revisar_invitacion(self, cuenta, conexion_id, token):
        """El contratista ve, desde SU cuenta, quién lo invita (antes de aceptar)."""
        cuenta = str(cuenta or "").strip()
        if not cuenta.isdigit() or cuenta == self.sync_mi_cuenta():
            self._cnx_error("La cuenta del cliente no es válida.", 400)
        inv = self._cnx_llamar_publico(cuenta, "ver_invitacion", {"conexion_id": conexion_id, "token": token}) or {}
        previa = self._cnx_de_relacion(inv.get("relacion_id")) if getattr(self, "CONEXIONES_FORM", None) else None
        fx = self.ctr_f["conexiones_entre_cuentas"]
        # Termina la conexión quien invitó como contratista: ahí manda lo de su cuenta.
        ya = bool(inv.get("aceptada")) if inv.get("invita") == "Contratista" else self._cnx_estado(previa) == "Aceptada"
        return {**{k: v for k, v in inv.items() if k != "llave"}, "ya_conectada": ya}

    def aceptar_conexion(self, cuenta, conexion_id, token):
        """El contratista acepta la invitación desde SU cuenta."""
        self._cnx_requiere_forma()
        fx = self.ctr_f["conexiones_entre_cuentas"]
        cuenta = str(cuenta or "").strip()
        if not cuenta.isdigit() or cuenta == self.sync_mi_cuenta():
            self._cnx_error("La cuenta del cliente no es válida.", 400)
        propia = self.ctr_empresa_propia()
        if not propia or self.ctr_empresa_activa_id() != str(propia["_id"]):
            self._cnx_error("Solo un usuario de la empresa de esta cuenta puede aceptar la conexión.", 403)
        return self._cnx_aceptar(cuenta, conexion_id, token)

    def _cnx_aceptar(self, cuenta, conexion_id, token, mia_rec=None):
        """`mia_rec`: la invitación que esta cuenta mandó a su cliente (espejo)."""
        fx = self.ctr_f["conexiones_entre_cuentas"]
        propia = self.ctr_empresa_propia()
        inv = self._cnx_llamar_publico(cuenta, "ver_invitacion", {"conexion_id": conexion_id, "token": token}) or {}
        if inv.get("invita") == "Contratista":
            if mia_rec:
                self._cnx_error("La invitación del cliente no es válida.", 409)
            return self.cnx_aceptar_como_cliente(inv, cuenta, conexion_id, token)
        relacion_id = str(inv.get("relacion_id") or "")
        if not relacion_id or not inv.get("llave"):
            self._cnx_error("La invitación no trae la relación o la llave de la cuenta del cliente.", 502)
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        mia = X25519PrivateKey.generate()
        try:
            secreto = _x25519_secreto(mia, inv["llave"])
        except (ValueError, TypeError):
            self._cnx_error("La llave de la cuenta del cliente no es válida.", 502)
        previa = self._cnx_de_relacion(relacion_id)
        if previa and label(ESTADOS_CONEXION, (previa.get("answers") or {}).get(fx["estado"])) == "Aceptada":
            self._cnx_error("Ya estás conectado con esta cuenta.", 409)

        # De la conexión, no de la relación: su folio aparece hasta que el canje la crea, y
        # al reintentar daría de alta otro usuario (y otra licencia).
        username = _usuario(self.sync_mi_cuenta(), cuenta, str(conexion_id)[-6:])
        user_id, api_key = self.cnx_alta_usuario(username, f"Sync cuenta {cuenta} · {inv.get('cliente') or ''}")
        # empresa_id: el cliente le pone ese _id a su registro de esta empresa.
        mias = {"username": username, "api_key": api_key, "empresa_id": str(propia["_id"]),
                "empresa": self.cnx_datos_empresa(propia)}
        res = self._cnx_llamar_publico(cuenta, "canjear_invitacion", {
            "conexion_id": conexion_id, "token": token, "llave": _x25519_publica(mia),
            "credenciales": sync_cifrar(json.dumps(mias), secreto, "canje")}) or {}
        try:
            cred = json.loads(sync_descifrar(res.get("credenciales"), secreto, "canje"))
        except (SyncError, ValueError, TypeError):
            self._cnx_error("La cuenta del cliente respondió sin credenciales válidas.", 502)

        # El cliente ya tenía una relación con esta empresa: la conexión es de esa.
        relacion_id = str(res.get("relacion_id") or relacion_id)
        previa = mia_rec or self._cnx_de_relacion(relacion_id)
        a = dict((previa or {}).get("answers") or {})
        a.update({
            fx["invitado"]: a.get(fx["invitado"]) or inv.get("cliente") or "",
            fx["relacion_id"]: relacion_id, fx["relacion"]: res.get("relacion") or "",
            fx["cuenta_remota"]: cuenta, fx["rol_local"]: _opt("Contratista"), fx["estado"]: _opt("Aceptada"),
            fx["usuario_entrante_id"]: user_id, fx["usuario_entrante"]: username,
            fx["usuario_saliente"]: cred["username"], fx["api_key_saliente"]: self.sync_guardar_api_key(cred["api_key"]),
        })
        mio_id = str(previa["_id"]) if previa else str(ObjectId())
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, mio_id, a, "aceptar_conexion")
        con = self._ctr_get(self.CONEXIONES_FORM, mio_id)
        # Los contratos que ya existían tardan (~12 s c/u): llegan en segundo plano.
        threading.Thread(target=self._cnx_pedir_contratos, args=(con,), daemon=True).start()
        return {"conexion": self.cnx_out(con)}

    def _cnx_pedir_contratos(self, con):
        try:
            r = self.sync_llamar(con, "pedir_contratos", {}) or {}
            print(f"[sync] pedir_contratos: {len(r.get('contratos') or [])} contrato(s)")
        except Exception as e:  # noqa: BLE001
            print(f"[sync] pedir_contratos falló: {e}")

    # ------------------------------------------------------ ambas cuentas

    def list_conexiones(self, relacion_id=None):
        self._cnx_requiere_forma()
        fx = self.ctr_f["conexiones_entre_cuentas"]
        mi_empresa = self.ctr_empresa_activa_id()
        match = {f"answers.{fx['estado']}": {"$ne": _opt("Cancelada")}}
        if relacion_id:
            match[f"answers.{fx['relacion_id']}"] = str(relacion_id)
        out = []
        for rec in self._ctr_find(self.CONEXIONES_FORM, match):
            rid = (rec.get("answers") or {}).get(fx["relacion_id"])
            try:
                self._rel_visible(rid, mi_empresa)
            except Exception:  # noqa: BLE001 — relación ajena o que todavía no llega
                continue
            out.append(self.cnx_out(rec))
        return out

    def estado_conexion(self, conexion_id, estado):
        """Suspender o reanudar. Se avisa a la otra cuenta (best effort)."""
        self._cnx_requiere_forma()
        fx = self.ctr_f["conexiones_entre_cuentas"]
        if estado not in ("Aceptada", "Suspendida"):
            self._cnx_error("El estado solo puede ser Aceptada o Suspendida.")
        rec = self._ctr_get(self.CONEXIONES_FORM, str(conexion_id or ""))
        if not rec:
            self._cnx_error("La conexión no existe.", 404)
        a = dict(rec.get("answers") or {})
        if self._cnx_estado(rec) not in ("Aceptada", "Suspendida"):
            self._cnx_error("La conexión todavía no se acepta.", 409)
        self._rel_visible(a.get(fx["relacion_id"]))
        a[fx["estado"]] = _opt(estado)
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, str(rec["_id"]), a, "estado_conexion")
        # La otra cuenta solo se entera de una suspensión: reanudar lo decide cada
        # cuenta por su lado (si no, quien fue suspendido podría reanudarse solo).
        aviso = None
        if estado == "Suspendida":
            try:
                self.sync_llamar(rec, "conexion_estado", {"estado": estado})
            except Exception as e:  # noqa: BLE001
                aviso = f"La otra cuenta no se enteró: {str(e)[:200]}"
        else:
            aviso = "Se reanudó de este lado; la otra cuenta también tiene que reanudarla."
        return {"conexion": self.cnx_out(self._ctr_get(self.CONEXIONES_FORM, str(rec["_id"]))), "aviso": aviso}

    def _sync_in_conexion_estado(self, yo, relacion_id, p, con):
        fx = self.ctr_f["conexiones_entre_cuentas"]
        estado = p.get("estado")
        if estado != "Suspendida":
            self._cnx_error("La otra cuenta solo puede suspender la conexión.", 403)
        a = {**(con.get("answers") or {}), fx["estado"]: _opt(estado)}
        yo.sync_yo_remoto().upsert(yo.CONEXIONES_FORM, str(con["_id"]), a, "conexion_estado")
        return {"estado": estado}

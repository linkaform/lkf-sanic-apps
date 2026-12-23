# -*- coding: utf-8 -*-
"""Invitaciones por correo de Contratistas (R-02).

Desde Contratistas o Clientes se invita a una empresa con su razón social y
correo. Todavía no es empresa de la cuenta ni tiene relación: la invitación es
una Conexión Invitada (contratistas_conexiones.py) que reserva el _id de la
relación, y la empresa y la relación nacen cuando acepta, con los datos de su
propia cuenta.

- Con cuenta de Clave10: abre la liga, entra a SU cuenta y acepta. Si invita el
  cliente es el canje de siempre. Si invita el contratista (espejo), el cliente
  crea la relación en su cuenta y le regresa una invitación, que la cuenta del
  contratista acepta sola: el canje siempre corre en la cuenta del cliente.
- Sin cuenta: manda un registro corto (`solicitar_cuenta`) y la conexión queda en
  Solicitud pendiente. LinkaForm no crea cuentas por API: soporte la crea y la
  misma liga conecta (por eso su vigencia se alarga).
- Reenviar genera otra liga y anula la anterior; cancelar la anula. Vence a los
  7 días.
"""
import contextvars
import json
import os
import re
import secrets
import threading
from datetime import datetime, timedelta
from urllib.parse import quote

import pytz
from bson import ObjectId

from .candado_procesos import CandadoProcesos
from .contratistas_contratos import opt
from .contratistas_registro import EMAIL_RE, RFC_FISICA, RFC_MORAL
from .contratistas_sync import ESTADOS_CONEXION, ROLES, label

VIGENCIA_SOLICITUD = timedelta(days=60)
PENDIENTES = ("Invitada", "Solicitud pendiente")
# La liga del correo solo apunta a Clave10 (o al front local).
ORIGEN_RE = re.compile(r"^(https://([a-z0-9-]+\.)*clave10\.com|http://localhost(:\d+)?)$")
FECHA_HORA = "%Y-%m-%d %H:%M:%S"


def inv_texto(v, n):
    """Una línea sin etiquetas: va en un correo."""
    return " ".join(re.sub(r"[<>]", "", str(v or "")).split())[:n]


class InvitacionesMixin:
    """Se mezcla en Accesos junto con ConexionesMixin."""

    def _inv_ahora(self):
        return datetime.now(pytz.utc)

    def inv_vigencia(self, a):
        """Con solicitud de cuenta la liga dura más: soporte tarda en crearla."""
        estado = label(ESTADOS_CONEXION, a.get(self.ctr_f["conexiones_entre_cuentas"]["estado"]))
        return VIGENCIA_SOLICITUD if estado == "Solicitud pendiente" else self.CNX_VIGENCIA

    def _inv_requiere_propia(self):
        """Invitar y responder es de la empresa de la cuenta, no de una empresa registrada en ella."""
        self._cnx_requiere_forma()
        propia = self.ctr_empresa_propia()
        if not propia or self.ctr_empresa_activa_id() != str(propia["_id"]):
            self._cnx_error("Solo un usuario de la empresa de esta cuenta puede enviar invitaciones.", 403)
        return propia

    def _inv_rec(self, conexion_id):
        self._inv_requiere_propia()
        rec = self._ctr_get(self.CONEXIONES_FORM, str(conexion_id or ""))
        if not rec:
            self._cnx_error("La invitación no existe.", 404)
        if self._cnx_estado(rec) not in PENDIENTES:
            self._cnx_error("La invitación ya no está pendiente.", 409)
        return rec

    def _inv_correo(self, a, cuenta, conexion_id, token, origen):
        """Manda la liga. Regresa {correo_enviado, error_correo}: si el correo falla,
        la invitación queda y la liga se puede copiar."""
        fx = self.ctr_f["conexiones_entre_cuentas"]
        email = a.get(fx["email_invitado"])
        origen = str(origen or "").rstrip("/")
        if not email or not ORIGEN_RE.match(origen):
            return {"correo_enviado": False}
        fe = self.ctr_f["empresas"]
        yo = inv_texto(((self.ctr_empresa_propia() or {}).get("answers") or {}).get(fe["razon_social"]), 150)
        como = "cliente" if label(ROLES, a.get(fx["rol_local"])) == "Contratista" else "contratista"
        liga = (f"{origen}/auth/invitacion?c={quote(str(cuenta))}&x={quote(str(conexion_id))}#t={quote(token)}")
        partes = [f"{yo} te invita a conectarte como {como} en Clave 10.", a.get(fx["mensaje"]) or "",
                  f"Para aceptar, abre esta liga: {liga}", f"La liga vence en {self.inv_vigencia(a).days} días y sirve una sola vez.",
                  "Si no esperabas este correo, puedes ignorarlo."]
        try:
            self._ntf_enviar_correo({"email": email, "nombre": a.get(fx["invitado"]) or ""},
                                    f"Invitación para {como} de {yo}", "\n\n".join(p for p in partes if p))
            return {"correo_enviado": True}
        except Exception as e:  # noqa: BLE001
            return {"correo_enviado": False, "error_correo": str(e)[:200]}

    def _inv_guardar(self, conexion_id, a, accion, origen):
        """Token nuevo (anula el anterior), guarda y manda el correo."""
        fx = self.ctr_f["conexiones_entre_cuentas"]
        token, ahora = secrets.token_urlsafe(32), self._inv_ahora()
        a.update({fx["token_hash"]: self.cnx_hash(token), fx["invitada_fecha"]: ahora.strftime(FECHA_HORA),
                  fx["token_vence"]: (ahora + self.inv_vigencia(a)).strftime(FECHA_HORA)})
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, conexion_id, a, accion)
        cuenta = self.sync_mi_cuenta()
        return {"conexion": self.cnx_out({"_id": conexion_id, "answers": a}), "cuenta": cuenta, "token": token,
                **self._inv_correo(a, cuenta, conexion_id, token, origen)}

    # ------------------------------------------------------------- quien invita

    def invitar_empresa(self, direccion, datos, origen=""):
        """direccion "contratistas" (soy el cliente) o "clientes" (soy el contratista)."""
        if direccion not in ("contratistas", "clientes"):
            self._cnx_error("direccion debe ser 'clientes' o 'contratistas'.")
        propia = self._inv_requiere_propia()
        d = datos if isinstance(datos, dict) else {}
        fx, fe = self.ctr_f["conexiones_entre_cuentas"], self.ctr_f["empresas"]
        razon, email = inv_texto(d.get("razon_social"), 200), str(d.get("email") or "").strip().lower()
        tel = re.sub(r"\D", "", str(d.get("telefono") or ""))
        if not razon:
            self._cnx_error("La razón social es obligatoria.")
        if not EMAIL_RE.match(email) or len(email) > 254:
            self._cnx_error("Escribe un correo válido.")
        if tel and len(tel) != 10:
            self._cnx_error("El teléfono debe tener 10 dígitos.")
        rol = "Cliente" if direccion == "contratistas" else "Contratista"
        for r in self._ctr_find(self.CONEXIONES_FORM, {f"answers.{fx['email_invitado']}": email,
                                                       f"answers.{fx['rol_local']}": opt(rol)}):
            if self._cnx_estado(r) in PENDIENTES:
                self._cnx_error("Ya hay una invitación pendiente para ese correo. Reenvíala desde la lista.", 409)
        pa = propia.get("answers") or {}
        yo, mi_rfc = pa.get(fe["razon_social"]) or "", str(pa.get(fe["rfc"]) or "").upper()
        if rol == "Contratista" and not (yo and (RFC_MORAL.match(mi_rfc) or RFC_FISICA.match(mi_rfc))):
            self._cnx_error("Completa la razón social y el RFC de Mi empresa: con ellos te da de alta tu cliente.", 409)
        a = {
            fx["relacion_id"]: str(ObjectId()),  # la relación nace con este _id al aceptar
            fx["relacion"]: f"{yo} → {razon}" if rol == "Cliente" else f"{razon} → {yo}",
            fx["rol_local"]: opt(rol), fx["estado"]: opt("Invitada"), fx["email_invitado"]: email,
            fx["invitado"]: razon, fx["telefono_invitado"]: tel, fx["mensaje"]: inv_texto(d.get("mensaje"), 500),
        }
        return self._inv_guardar(str(ObjectId()), a, "invitar_empresa", origen)

    def reenviar_invitacion(self, conexion_id, origen=""):
        rec = self._inv_rec(conexion_id)
        return self._inv_guardar(str(rec["_id"]), dict(rec.get("answers") or {}), "reenviar_invitacion", origen)

    def cancelar_invitacion(self, conexion_id):
        rec = self._inv_rec(conexion_id)
        fx = self.ctr_f["conexiones_entre_cuentas"]
        a = {**(rec.get("answers") or {}), fx["estado"]: opt("Cancelada"), fx["token_hash"]: "", fx["token_vence"]: ""}
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, str(rec["_id"]), a, "cancelar_invitacion")
        return {"cancelada": str(rec["_id"])}

    def list_invitaciones(self, direccion):
        """Invitaciones pendientes de ese lado. En clientes, también las aceptadas
        cuya relación todavía no llega (llega con el primer contrato)."""
        if direccion not in ("contratistas", "clientes"):
            self._cnx_error("direccion debe ser 'clientes' o 'contratistas'.")
        propia = self.ctr_empresa_propia() if getattr(self, "CONEXIONES_FORM", None) else None
        if not propia or self.ctr_empresa_activa_id() != str(propia["_id"]):
            return []
        fx = self.ctr_f["conexiones_entre_cuentas"]
        rol = "Cliente" if direccion == "contratistas" else "Contratista"
        recs = [r for r in self._ctr_find(self.CONEXIONES_FORM, {f"answers.{fx['rol_local']}": opt(rol)},
                                          sort=[("created_at", -1)])
                if self._cnx_estado(r) in PENDIENTES or (rol == "Contratista" and self._cnx_estado(r) == "Aceptada")]
        out = []
        for r in recs:
            a = r.get("answers") or {}
            existe = bool(self._ctr_get(self.RELACIONES_FORM, a.get(fx["relacion_id"])))
            if existe and self._cnx_estado(r) == "Aceptada":
                continue
            out.append({**self.cnx_out(r), "con_relacion": existe})
        return out

    # ------------------------------------------------------- invitado sin cuenta

    def solicitar_cuenta(self, conexion_id, token, solicitud):
        """Pública (con token): registro corto del invitado que no tiene cuenta."""
        rec = self._cnx_invitacion(conexion_id, token)
        fx = self.ctr_f["conexiones_entre_cuentas"]
        d = solicitud if isinstance(solicitud, dict) else {}
        s = {"razon_social": inv_texto(d.get("razon_social"), 200), "contacto": inv_texto(d.get("contacto"), 150),
             "rfc": re.sub(r"\s", "", str(d.get("rfc") or "")).upper(),
             "email": str(d.get("email") or "").strip().lower(), "telefono": re.sub(r"\D", "", str(d.get("telefono") or ""))}
        errores = []
        if not s["razon_social"]:
            errores.append("La razón social es obligatoria.")
        if not (RFC_MORAL.match(s["rfc"]) or RFC_FISICA.match(s["rfc"])):
            errores.append("El RFC no es válido.")
        if not s["contacto"]:
            errores.append("El nombre de contacto es obligatorio.")
        if not EMAIL_RE.match(s["email"]) or len(s["email"]) > 254:
            errores.append("El correo no es válido.")
        if len(s["telefono"]) != 10:
            errores.append("El teléfono debe tener 10 dígitos.")
        if errores:
            self._cnx_error("\n".join(errores))
        primera, ahora = self._cnx_estado(rec) != "Solicitud pendiente", self._inv_ahora()
        a = dict(rec.get("answers") or {})
        a.update({fx["estado"]: opt("Solicitud pendiente"), fx["solicitud"]: json.dumps(s, ensure_ascii=False),
                  fx["solicitud_fecha"]: ahora.strftime(FECHA_HORA)})
        if primera:  # corregir la solicitud no alarga la liga
            a[fx["token_vence"]] = (ahora + VIGENCIA_SOLICITUD).strftime(FECHA_HORA)
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, str(rec["_id"]), a, "solicitar_cuenta")
        # En producción sale del account_settings.py de la cuenta; en local, del ambiente.
        soporte = self.settings.config.get("CONTRATISTAS_CORREO_SOPORTE") or os.environ.get("CONTRATISTAS_CORREO_SOPORTE")
        if not soporte:
            print(f"solicitar_cuenta {rec['_id']}: falta CONTRATISTAS_CORREO_SOPORTE, nadie recibió el aviso")
        if primera and soporte:
            try:
                self._ntf_enviar_correo({"email": soporte, "nombre": "Soporte"}, "Solicitud de cuenta de Clave 10",
                                        f"{s['razon_social']} (RFC {s['rfc']}) pide una cuenta.\nContacto: {s['contacto']}, "
                                        f"{s['email']}, {s['telefono']}.\nLa invitó la cuenta {self.sync_mi_cuenta()}.")
            except Exception as e:  # noqa: BLE001 (la solicitud ya quedó guardada)
                print(f"solicitar_cuenta: no se avisó a soporte: {str(e)[:200]}")
        return {"solicitud": True}

    # ------------------------------------------- empresa y relación al aceptar

    def cnx_datos_empresa(self, emp):
        fe = self.ctr_f["empresas"]
        a = emp.get("answers") or {}
        return {"id": str(emp["_id"]), **{k: a.get(fe[k]) or "" for k in ("razon_social", "rfc", "tipo_persona")}}

    def cnx_relacion_con_contratista(self, relacion_id, empresa, cuenta):
        """En la cuenta del cliente: la relación con la empresa de la cuenta `cuenta`.
        Reusa la empresa que ya tenga esa cuenta y su relación; si no hay, las crea con
        el _id de su cuenta y el reservado en la invitación. Regresa el _id de la relación.

        El RFC lo dice la otra cuenta, así que no basta para darle una empresa que ya
        existe aquí: se quedaría con los contratos y documentos de otro contratista."""
        fe, fr = self.ctr_f["empresas"], self.ctr_f["relaciones_entre_empresas"]
        e = empresa if isinstance(empresa, dict) else {}
        razon, rfc = inv_texto(e.get("razon_social"), 200), re.sub(r"\s", "", str(e.get("rfc") or "")).upper()
        if not ObjectId.is_valid(str(e.get("id") or "")) or not ObjectId.is_valid(str(relacion_id or "")) or not razon \
                or not (RFC_MORAL.match(rfc) or RFC_FISICA.match(rfc)):
            self._cnx_error("Faltan los datos de la empresa que acepta: revisa su razón social y RFC en Mi empresa.", 409)
        propia = self.ctr_empresa_propia()
        if not propia:
            self._cnx_error("La cuenta no tiene empresa propia registrada.", 409)
        pa = propia.get("answers") or {}
        if str(pa.get(fe["rfc"]) or "").upper() == rfc:
            self._cnx_error("La empresa que acepta tiene el mismo RFC que esta cuenta.", 409)
        yo, cuenta = self.sync_yo_remoto(), str(cuenta)
        emp = self._ctr_find(self.EMPRESAS_FORM, {f"answers.{fe['cuenta_id']}": cuenta,
                                                  f"answers.{fe['es_propia']}": {"$ne": opt("Sí")}}, one=True)
        if emp:
            contratista_id, razon = str(emp["_id"]), (emp.get("answers") or {}).get(fe["razon_social"]) or razon
        elif self._ctr_find(self.EMPRESAS_FORM, {f"answers.{fe['rfc']}": rfc}, one=True):
            self._cnx_error(f"Ya hay un contratista registrado con el RFC {rfc}. "
                            "El cliente tiene que invitarlo desde su detalle en Contratistas.", 409)
        else:
            contratista_id = str(e["id"])
            if self.cr.find_one({"_id": ObjectId(contratista_id)}, {"_id": 1}):
                self._cnx_error("El id de la empresa que acepta ya lo usa otro registro en esta cuenta.", 409)
            yo.upsert(self.EMPRESAS_FORM, contratista_id, {
                fe["folio"]: self._reg_folio("CT"), fe["razon_social"]: razon, fe["rfc"]: rfc,
                fe["tipo_persona"]: opt("Física" if len(rfc) == 13 else "Moral"), fe["es_propia"]: opt("No"),
                fe["estatus"]: opt("Activo"), fe["cuenta_id"]: cuenta}, "aceptar_invitacion")
        cliente_id = str(propia["_id"])
        rel = self._ctr_find(self.RELACIONES_FORM, {
            f"answers.{fr['cliente_id']}": cliente_id, f"answers.{fr['contratista_id']}": contratista_id,
            f"answers.{fr['relacion_padre_id']}": {"$in": [None, ""]}}, one=True)
        if rel:
            a = rel.get("answers") or {}
            if a.get(fr["estatus"]) != opt("Activo"):
                yo.reemplazar(self.RELACIONES_FORM, str(rel["_id"]), {**a, fr["estatus"]: opt("Activo")}, "aceptar_invitacion")
            return str(rel["_id"])
        if self.cr.find_one({"_id": ObjectId(str(relacion_id))}, {"_id": 1}):
            self._cnx_error("El id de la relación ya lo usa otro registro en esta cuenta.", 409)
        asignados = self._rel_asignados_in([i for i, r in self._rel_reqs_empresa().items() if r["limitante"]])
        yo.upsert(self.RELACIONES_FORM, str(relacion_id), {
            fr["folio"]: self._rel_siguiente_folio(), fr["cliente_id"]: cliente_id, fr["cliente"]: pa.get(fe["razon_social"]) or "",
            fr["contratista_id"]: contratista_id, fr["contratista"]: razon, fr["nivel"]: 1, fr["estatus"]: opt("Activo"),
            fr["fecha_alta"]: self._ctr_hoy().isoformat(), fr["num_contratos"]: 0, fr["requerimientos_asignados"]: asignados,
        }, "aceptar_invitacion")
        if asignados:
            # En segundo plano: el canje tiene que contestar antes de los 60 s.
            threading.Thread(target=contextvars.copy_context().run, daemon=True,
                             args=(lambda: self.sync_yo().recalcular_relacion(str(relacion_id)),)).start()
        return str(relacion_id)

    def cnx_liberar_relacion(self, relacion_id, conexion_id):
        """La relación solo puede tener una conexión: anula otra invitación pendiente."""
        otra = self._cnx_de_relacion(relacion_id)
        if not otra or str(otra["_id"]) == str(conexion_id):
            return
        if self._cnx_estado(otra) not in PENDIENTES:
            self._cnx_error("Esa relación ya está conectada.", 409)
        fx = self.ctr_f["conexiones_entre_cuentas"]
        self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, str(otra["_id"]), {
            **(otra.get("answers") or {}), fx["estado"]: opt("Cancelada"), fx["token_hash"]: ""}, "aceptar_invitacion")

    # --------------------------------------------------- espejo: invitar cliente

    def cnx_aceptar_como_cliente(self, inv, cuenta, conexion_id, token):
        """Me invitó un contratista: creo la relación aquí y le regreso una invitación
        que su cuenta acepta sola, en segundo plano."""
        relacion_id = self.cnx_relacion_con_contratista(inv.get("relacion_id"), inv.get("empresa"), cuenta)
        previa = self._cnx_de_relacion(relacion_id)
        mia_id, mi_token = str(previa["_id"]) if previa else str(ObjectId()), secrets.token_urlsafe(32)
        with self.cnx_candado(mia_id):  # que no pise lo que esté guardando un canje en curso
            a = self._cnx_invitacion_de_regreso(relacion_id, inv, cuenta, mi_token)
            self.sync_yo_remoto().upsert(self.CONEXIONES_FORM, mia_id, a, "aceptar_conexion")
        self._cnx_llamar_publico(cuenta, "completar_invitacion", {
            "conexion_id": conexion_id, "token": token, "cuenta_cliente": self.sync_mi_cuenta(),
            "conexion_cliente": mia_id, "token_cliente": mi_token})
        return {"conexion": self.cnx_out({"_id": mia_id, "answers": a}), "en_proceso": True}

    def _cnx_invitacion_de_regreso(self, relacion_id, inv, cuenta, mi_token):
        fx = self.ctr_f["conexiones_entre_cuentas"]
        previa = self._cnx_de_relacion(relacion_id)
        pa = (previa or {}).get("answers") or {}
        # Aceptada aquí y pendiente allá: su cuenta no terminó. Se repite con otro token.
        repetir = self._cnx_estado(previa) == "Aceptada" and str(pa.get(fx["cuenta_remota"]) or "") == str(cuenta)
        if previa and not repetir and self._cnx_estado(previa) not in PENDIENTES:
            self._cnx_error("La conexión con esta cuenta está suspendida.", 409)
        return {**pa, fx["relacion_id"]: relacion_id,
                fx["relacion"]: f"{inv.get('cliente') or ''} → {inv.get('contratista') or ''}",
                fx["rol_local"]: opt("Cliente"), fx["estado"]: opt("Aceptada" if repetir else "Invitada"),
                fx["token_hash"]: self.cnx_hash(mi_token),
                fx["token_vence"]: (self._inv_ahora() + self.CNX_VIGENCIA).strftime(FECHA_HORA)}

    def completar_invitacion(self, conexion_id, token, cuenta_cliente, conexion_cliente, token_cliente):
        """Pública (con token), en la cuenta del contratista que invitó: el cliente
        aceptó y esta cuenta acepta la invitación que él le regresó."""
        rec = self._cnx_invitacion(conexion_id, token)
        fx = self.ctr_f["conexiones_entre_cuentas"]
        cuenta = str(cuenta_cliente or "").strip()
        if label(ROLES, (rec.get("answers") or {}).get(fx["rol_local"])) != "Contratista":
            self._cnx_error("Esta invitación no es para un cliente.", 409)
        if not cuenta.isdigit() or cuenta == self.sync_mi_cuenta():
            self._cnx_error("La cuenta del cliente no es válida.", 400)

        candado = CandadoProcesos(f"invitacion_{rec['_id']}")
        if not candado.acquire(blocking=False):
            self._cnx_error("La conexión ya está en proceso. Espera un minuto.", 409)

        def aceptar():
            try:
                self._cnx_aceptar(cuenta, conexion_cliente, token_cliente, rec)
            except Exception as e:  # noqa: BLE001 (la liga sigue vigente: el cliente puede reintentar)
                print(f"completar_invitacion {rec['_id']}: {str(e)[:400]}")
            finally:
                candado.release()
        threading.Thread(target=contextvars.copy_context().run, args=(aceptar,), daemon=True).start()
        return {"en_proceso": True}

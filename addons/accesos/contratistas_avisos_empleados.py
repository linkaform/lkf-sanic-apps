# -*- coding: utf-8 -*-
"""Avisar a los empleados lo que les falta (MX-04).

La campana de Mi empresa › Cumplimiento › Empleados y Sesiones. Mismos canales que
notificar_incumplimientos: correo (el del empleado; si no tiene, el de su usuario) y la
bandeja de su usuario. Qué le falta lo calcula el back con las mismas reglas que pinta
la pantalla: "documentos" = requerimientos que le aplican y no están aceptados;
"sesiones" = sesiones donde faltó.
"""
import time

from .contratistas_contratos import label
from .contratistas_cumplimiento import ESTADOS, ESTADOS_MANUALES, NO_PENDIENTE

TIPOS_AVISO = ("documentos", "sesiones")
MAX_EMPLEADOS_AVISO = 200


class AvisosEmpleadosMixin:
    """Se mezcla en Accesos junto con NotificacionesMixin, EmpleadosMixin y SesionesMixin."""

    def _avi_documentos(self, ids):
        """{empleado_id: ["INE: Vencido", …]}, un renglón por requerimiento."""
        if not self.CUMPLIMIENTO_FORM:
            return {}
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        filas = self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{f['sujeto_empleado_id']}": {"$in": ids}})
        faltan = {}
        for r in self.cum_filas_que_cuentan(filas):
            a = r.get("answers") or {}
            estado = label(ESTADOS_MANUALES, a.get(f["estado_manual"])) or label(ESTADOS, a.get(f["estado"])) or "En plazo"
            if estado in NO_PENDIENTE:
                continue
            req = (str(a.get(f["requerimiento_id"]) or ""), a.get(f["requerimiento"]) or "Documento")
            estados = faltan.setdefault(str(a.get(f["sujeto_empleado_id"])), {}).setdefault(req, [])
            estado = "Por subir" if estado == "En plazo" else estado
            if estado not in estados:
                estados.append(estado)
        return {eid: sorted(f"{nombre}: {', '.join(e)}" for (_, nombre), e in reqs.items()) for eid, reqs in faltan.items()}

    def _avi_sesiones(self, ids):
        """{empleado_id: ["Trabajo en alturas (2026-12-01)", …]} de las sesiones donde faltó."""
        if not self.SESIONES_FORM:
            return {}
        f = self.ctr_f["sesiones_de_capacitacion"]
        faltas = {}
        for rec in self._ctr_find(self.SESIONES_FORM, {f"answers.{f['participantes']}.{f['participante_id']}": {"$in": ids}}):
            s = self.ses_out(rec)
            for p in s["participantes"]:
                marcas = list(p["asistencia"].values())
                falto = "Faltó" in marcas or ("Asistió" not in marcas and s["estatus"] == "Finalizada")
                if p["empleado"]["id"] in ids and falto:
                    faltas.setdefault(p["empleado"]["id"], []).append(f"{s['nombre']} ({s['fecha_inicio']})")
        return faltas

    def notificar_empleados(self, empleado_ids, tipo="documentos"):
        """Avisa a cada empleado lo que le falta. Regresa `enviados`, los que no tienen
        pendientes (`omitidos`) y a quién no se le pudo avisar (`sin_aviso`)."""
        if tipo not in TIPOS_AVISO:
            self._ntf_error(f"Tipo de aviso no válido: {tipo}.")
        ids = list(dict.fromkeys(str(i) for i in ([empleado_ids] if isinstance(empleado_ids, str) else empleado_ids or [])))
        if not ids:
            self._ntf_error("Elige al menos un empleado.")
        if len(ids) > MAX_EMPLEADOS_AVISO:
            self._ntf_error(f"Se puede avisar hasta a {MAX_EMPLEADOS_AVISO} empleados a la vez.")
        # Validar todos antes de enviar nada: solo los de mi empresa.
        recs = {i: self._emp_editable(i) for i in ids}
        faltan = self._avi_documentos(ids) if tipo == "documentos" else self._avi_sesiones(ids)
        empresa = self._ctr_empresa_ref(self.ctr_empresa_activa_id(), {}).get("razon_social") or "Tu empresa"
        titulo = "Documentos pendientes" if tipo == "documentos" else "Sesiones a las que faltaste"
        out = {"enviados": [], "omitidos": [], "sin_aviso": []}
        for eid, rec in recs.items():
            e = self.emp_out(rec)
            quien = {"id": eid, "nombre": e["nombre"]}
            lineas = faltan.get(eid) or []
            if not lineas or e["estatus"] != "Activo":
                out["omitidos"].append(quien)
                continue
            mensaje = self._avi_mensaje(e["nombre"], empresa, tipo, lineas)
            usuario = e.get("usuario") or {}
            correo = str((rec.get("answers") or {}).get(self.Employee.employee_fields["email"]) or usuario.get("email") or "").strip()
            correo_ok = False
            if "@" in correo:
                try:
                    correo_ok = self._ntf_enviar_correo({"nombre": e["nombre"], "email": correo}, f"{titulo} · {empresa}", mensaje)
                except Exception as x:  # noqa: BLE001
                    print(f"notificar_empleados: no salió el correo del empleado {eid}: {x}")
            portal = self._avi_bandeja(usuario.get("id"), eid, tipo, titulo, empresa, mensaje, lineas)
            out["enviados" if correo_ok or portal else "sin_aviso"].append(
                {**quien, "pendientes": len(lineas), "correo_enviado": correo_ok, "portal": portal})
        return out

    @staticmethod
    def _avi_mensaje(nombre, empresa, tipo, lineas):
        intro, cierre = {
            "documentos": (f"{empresa} te avisa que estos documentos están pendientes:",
                           "Entrégalos o corrígelos para no tener problemas al entrar a los centros de trabajo."),
            "sesiones": (f"{empresa} te avisa que tienes falta en estas sesiones:",
                         "Acércate a tu empresa para reponerlas."),
        }[tipo]
        return "\n".join([f"Hola {nombre},", "", intro, "", *(f"- {x}" for x in lineas), "", cierre])

    def _avi_bandeja(self, user_id, empleado_id, tipo, titulo, empresa, mensaje, lineas):
        if not user_id:
            return False
        try:
            self.get_couch_user_db(f"clave_{user_id}").save({
                "_id": f"aviso_{empleado_id}_{int(time.time() * 1000)}",
                "type": "aviso_cumplimiento", "inbox": True, "status": "synced", "status_user": "new",
                "created_at": int(time.time()), "updated_at": self._doc_ahora(),
                "record": {"titulo": titulo, "cliente": empresa, "motivo": mensaje, "tipo": tipo,
                           "pendientes": lineas, "total": len(lineas)},
            })
            return True
        except Exception as e:  # noqa: BLE001
            print(f"notificar_empleados: no se pudo avisar a clave_{user_id}: {e}")
            return False

# -*- coding: utf-8 -*-
"""Acceso en caseta de empleados de contratista con el QR del empleado.

Decisiones de Paco (2026-12-14, demo United Brands):
- La caseta identifica al empleado con su QR (ME-04: lleva el `_id` del
  registro de Empleados, igual en la cuenta del cliente por el sync).
- Solo bloquean los requerimientos **limitantes** del empleado.
- El cumplimiento se calcula en el momento (`_cum_estado`), no con el
  estado guardado (un documento que vence hoy no se recalcula solo). Solo el
  estado manual que fijó el cliente en la fila guardada gana sobre el calculado.
- Cuentan los contratos donde esta cuenta es el cliente, vigentes por fechas y
  no Cancelados, Pausados ni Pendientes (sin aceptar por el contratista).
- También detiene lo que quedó pendiente de años anteriores (2026-12-22), con
  las mismas filas que conserva el motor (`_cum_con_anteriores`).
- Usuario, licencias y rostro quedan fuera.
- 2612-1864 (Pato, 2026-12-16): si solo faltan documentos, el guardia puede
  autorizar la entrada con un motivo, bajo su responsabilidad. Veto,
  suspensión, empleado desactivado y contrato no vigente siempre bloquean. La
  autorización queda como comentario en la Bitácora de accesos.

Se evalúa en la cuenta donde está la caseta (la del cliente). La entrada y la
salida quedan en la Bitácora de accesos con `codigo_qr` = id del empleado, así
que `do_out` y el último movimiento funcionan igual que con un pase.
"""
from .contratistas_contratos import CLASES_EQUIPO, _fecha, _int, label, opt
from .contratistas_cumplimiento import ESTADOS, ESTADOS_MANUALES, NO_PENDIENTE

TIPO_PASE_EMPLEADO = "Contratista"
# El QR del empleado lleva este prefijo para que la caseta no lo confunda con un pase.
QR_PREFIJO_EMPLEADO = "EMP:"
# Tope del motivo con que el guardia autoriza la entrada (va a la bitácora).
MOTIVO_MAX = 500


def qr_empleado(empleado_id):
    return f"{QR_PREFIJO_EMPLEADO}{empleado_id}"


def id_de_qr(qr):
    """Id del empleado a partir del QR (con o sin prefijo, por si se teclea a mano)."""
    qr = str(qr or "").strip()
    return qr[len(QR_PREFIJO_EMPLEADO):] if qr.upper().startswith(QR_PREFIJO_EMPLEADO) else qr


class AccesoContratistasMixin:
    """Se mezcla en Accesos: usa los helpers de Contratos, Cumplimiento,
    Empleados y Sanciones, y `_do_access` / `do_out` de la caseta."""

    def _acc_error(self, msg, status=400):
        return self.LKFException({"title": "Acceso denegado", "msg": msg, "status_code": status})

    def _acc_empleado(self, empleado_id):
        """Registro del empleado en esta cuenta, o None si el QR no es de un empleado."""
        emp = getattr(self, "Employee", None)
        if not emp or not getattr(emp, "EMPLEADOS", None):
            return None
        return self._ctr_get(emp.EMPLEADOS, empleado_id)

    def _acc_propia_id(self):
        propia = self.ctr_empresa_propia() if getattr(self, "EMPRESAS_FORM", None) else None
        if not propia:
            # Sin empresa propia no se sabe qué contratos son de esta cuenta como cliente.
            self._acc_error("La cuenta no tiene su empresa propia dada de alta en Contratistas.", 409)
        return str(propia["_id"])

    def _acc_contratos(self, empleado_id, propia_id=""):
        """(vigentes, pausados) de los contratos de esta cuenta como cliente que incluyen al empleado."""
        if not self.CONTRATOS_FORM:
            return [], []
        fc = self.ctr_f["contratos_de_servicio"]
        hoy = self._ctr_hoy()
        vigentes, pausados = [], []
        match = {f"answers.{fc['empleados']}.{fc['empleado_id']}": str(empleado_id)}
        if propia_id:
            match[f"answers.{fc['cliente_id']}"] = propia_id
        for c in self._ctr_find(self.CONTRATOS_FORM, match):
            a = c.get("answers") or {}
            manual = a.get(fc["estatus_manual"])
            if manual in (opt("Cancelado"), opt("Pendiente")):
                continue
            ini, fin = _fecha(a.get(fc["inicio"])), _fecha(a.get(fc["fin"]))
            if not ini or not fin or not ini <= hoy <= fin:
                continue
            (pausados if manual == opt("Pausado") else vigentes).append(c)
        return vigentes, pausados

    def _acc_filas_guardadas(self, contrato_id, empleado_id):
        """Filas de cumplimiento guardadas del empleado en el contrato, de cualquier año."""
        if not self.CUMPLIMIENTO_FORM:
            return []
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        return self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{f['contrato_id']}": str(contrato_id),
                                                       f"answers.{f['sujeto_empleado_id']}": str(empleado_id)})

    def _acc_estados_manuales(self, guardadas):
        """Estado manual de las filas guardadas, por (requerimiento, periodo)."""
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        out = {}
        for r in guardadas:
            a = r.get("answers") or {}
            manual = label(ESTADOS_MANUALES, a.get(f["estado_manual"]))
            if manual:
                out[(str(a.get(f["requerimiento_id"]) or ""), a.get(f["periodo_clave"]))] = manual
        return out

    def _acc_limitantes(self, contrato, empleado_id, cache):
        """Requerimientos limitantes del empleado en el contrato que no cumple hoy."""
        fc = self.ctr_f["contratos_de_servicio"]
        cliente_id = str((contrato.get("answers") or {}).get(fc["cliente_id"]) or "")
        guardadas = self._acc_filas_guardadas(str(contrato["_id"]), empleado_id)
        manuales = self._acc_estados_manuales(guardadas)
        pendientes, vistos = [], set()
        for fila in self._cum_con_anteriores(lambda anio: self._cum_filas_contrato(contrato, cache, anio), guardadas):
            suj = fila["sujeto"]
            if not fila["limitante"] or suj["tipo"] != "Persona" or suj["empleado"]["id"] != str(empleado_id):
                continue
            req, periodo = fila["requerimiento"], fila["periodo"]
            # Un "unico" sale en cada año que se genera: cuenta una vez.
            if (req["id"], periodo["clave"]) in vistos:
                continue
            vistos.add((req["id"], periodo["clave"]))
            estado = manuales.get((req["id"], periodo["clave"]))
            doc = None
            if not estado:
                estado, doc = self._cum_estado(fila, cliente_id, cache)
            if estado in NO_PENDIENTE:
                continue
            # "En plazo" = sin documento y aún no vence: para la caseta es "sin documento".
            detalle = {"requerimiento": req["nombre"], "estado": "Sin documento" if estado == "En plazo" else estado}
            if periodo["clave"] != "unico":
                detalle["periodo"] = periodo["clave"]
            if estado == "Vencido" and doc:
                vfin = (doc.get("answers") or {}).get(self.ctr_f["documentos_de_cumplimiento"]["vigencia_fin"])
                if vfin:
                    detalle["vigencia_fin"] = str(vfin)[:10]
            pendientes.append(detalle)
        return pendientes

    def _acc_activos(self, contrato):
        """{tipo_id: activos ligados con foto y pendientes}. Es informativo: lo que le
        falte a un activo no detiene a la persona."""
        fc, f = self.ctr_f["contratos_de_servicio"], self.ctr_f["cumplimiento_de_requerimientos"]
        grupo = (contrato.get("answers") or {}).get(fc["activos"]) or []
        if not grupo:
            return {}
        faltan = {}
        if self.CUMPLIMIENTO_FORM:
            for r in self._ctr_find(self.CUMPLIMIENTO_FORM, {
                    f"answers.{f['contrato_id']}": str(contrato["_id"]),
                    f"answers.{f['sujeto_equipo_id']}": {"$in": [str(g.get(fc["activo_id"])) for g in grupo]}}):
                a = r.get("answers") or {}
                estado = label(ESTADOS_MANUALES, a.get(f["estado_manual"])) or label(ESTADOS, a.get(f["estado"])) or "En plazo"
                if estado not in NO_PENDIENTE:
                    faltan.setdefault(str(a.get(f["sujeto_equipo_id"])), set()).add(a.get(f["requerimiento"]) or "")
        out = {}
        for g in grupo:
            aid = str(g.get(fc["activo_id"]) or "")
            out.setdefault(str(g.get(fc["activo_equipo_id"]) or ""), []).append({
                "id": aid, "nombre": g.get(fc["activo"]) or "", "marca": g.get(fc["activo_marca"]) or None,
                "modelo": g.get(fc["activo_modelo"]) or None, "serie": g.get(fc["activo_serie"]) or None,
                "foto_url": g.get(fc["activo_foto_url"]) or None, "pendientes": sorted(faltan.get(aid, ()))})
        return out

    # ---------------------------------------------------------------- API

    def empleado_puede_entrar(self, empleado_id):
        """¿El empleado de contratista puede entrar hoy? Junta todos los motivos."""
        rec = self._acc_empleado(empleado_id)
        if not rec:
            self._acc_error("El QR no corresponde a un empleado de esta cuenta.", 404)
        e = self.emp_out(rec)
        empleado = {k: e.get(k) for k in ("id", "nombre", "folio", "foto", "curp", "empresa")}
        propia_id = self._acc_propia_id()
        if not e.get("empresa") or e["empresa"]["id"] == propia_id:
            return {"es_contratista": False, "permitido": False, "empleado": empleado,
                    "autorizable": False,
                    "motivos": ["El QR es de un empleado propio: su entrada se registra con el check-in de personal."],
                    "contratos": []}
        # Bloqueantes: el guardia no los puede saltar. Documentos: sí, con motivo.
        bloqueantes, documentos = [], []
        if e.get("estatus") != "Activo":
            bloqueantes.append("Empleado desactivado.")
        if e.get("vetado"):
            bloqueantes.append(f"Empleado vetado: {e['vetado'].get('motivo') or 'sin motivo'}.")
        suspendido = self.suspension_empleado(e["id"])
        if suspendido:
            bloqueantes.append(f"Suspendido sin acceso hasta {suspendido}.")
        vigentes, pausados = self._acc_contratos(e["id"], propia_id)
        fc = self.ctr_f["contratos_de_servicio"]
        contratos = []
        if not vigentes:
            bloqueantes.append("Contrato pausado." if pausados else "Sin contrato vigente con esta empresa.")
        cache = {}
        for c in vigentes:
            pendientes = self._acc_limitantes(c, e["id"], cache)
            ca = c.get("answers") or {}
            folio = ca.get(fc["folio"]) or ""
            try:
                activos = self._acc_activos(c)
            except Exception as e:  # noqa: BLE001 (es informativo: no detiene la entrada)
                print(f"caseta: no se pudieron leer los activos del contrato {c['_id']}: {str(e)[:200]}")
                activos = {}
            # 2612-1869: vigencia y equipos del contrato para la pantalla de caseta.
            equipos = [{"id": str(x.get(fc["equipo_id"]) or ""), "nombre": x.get(fc["equipo"]) or "",
                        "clase": label(CLASES_EQUIPO, x.get(fc["equipo_clase"])) or "Equipo", "cantidad": _int(x.get(fc["equipo_cantidad"]), 1),
                        "activos": activos.get(str(x.get(fc["equipo_id"]) or ""), [])}
                       for x in ca.get(fc["equipos"]) or []]
            contratos.append({"id": str(c["_id"]), "folio": folio, "pendientes": pendientes,
                              "fin": ca.get(fc["fin"]) or None, "equipos": equipos})
            for p in pendientes:
                extra = ", ".join(x for x in (p.get("periodo"), p.get("vigencia_fin") and f"vigencia {p['vigencia_fin']}") if x)
                extra = f" ({extra})" if extra else ""
                documentos.append(f"{p['requerimiento']}: {p['estado']}{extra}" + (f" · {folio}" if len(vigentes) > 1 else ""))
        motivos = bloqueantes + documentos
        return {"es_contratista": True, "permitido": not motivos, "autorizable": bool(documentos) and not bloqueantes,
                "motivos": motivos, "motivos_bloqueantes": bloqueantes, "motivos_documentos": documentos,
                "empleado": empleado, "contratos": contratos}

    def buscar_qr_caseta(self, qr):
        """Para la caseta: si el QR es de un empleado, su evaluación y si toca entrada o salida."""
        qr = id_de_qr(qr)
        if not self._acc_empleado(qr):
            return {"es_empleado": False}
        moves = self.get_list_last_user_move(str(qr), limit=5) or []
        dentro = bool(moves) and moves[0].get("status_visita") == "entrada"
        out = {"es_empleado": True, "tipo_movimiento": "Salida" if dentro else "Entrada",
               **self.empleado_puede_entrar(qr)}
        # 2612-1869: lo que muestra la caseta junto al estatus, como con los visitantes.
        out["ultimos_accesos"] = self._acc_ultimos_accesos(moves)
        out["documentos"] = self._acc_documentos_caseta(qr) if out.get("es_contratista") else []
        return out

    @staticmethod
    def _acc_ultimos_accesos(moves):
        return [{"folio": m.get("folio") or "", "entrada": m.get("checkin_date") or None,
                 "salida": m.get("checkout_date") or None, "duracion": m.get("duration") or None,
                 "estatus": m.get("status_visita") or ""} for m in moves]

    def _acc_documentos_caseta(self, empleado_id):
        if not getattr(self, "DOCUMENTOS_FORM", None):
            return []
        # Dato de apoyo: si falla (p. ej. sin empresa propia), la caseta sigue sin él.
        try:
            docs = self.list_documentos(empleado_id=str(empleado_id), limit=50).get("items") or []
        except Exception as e:  # noqa: BLE001
            print(f"[caseta] documentos del empleado {empleado_id}: {e}")
            return []
        # Uno por requerimiento, el más reciente (vienen por updated_at descendente).
        out, vistos = [], set()
        for d in docs:
            req = (d.get("requerimiento") or {}).get("id") or d["id"]
            if req in vistos:
                continue
            vistos.add(req)
            out.append({"id": d["id"], "nombre": (d.get("requerimiento") or {}).get("nombre") or d.get("nombre") or "",
                        "estatus": d.get("estatus") or "", "vigencia_fin": d.get("vigencia_fin")})
        return out

    def acceso_empleado(self, qr, location, area, autorizar=False, motivo_autorizacion=""):
        """Registra la entrada del empleado si `empleado_puede_entrar` lo permite,
        o si solo faltan documentos y el guardia la autoriza con un motivo."""
        if not location or not area:
            self._acc_error("Se requiere la ubicación y el área de la caseta.")
        qr = id_de_qr(qr)
        ev = self.empleado_puede_entrar(qr)
        data = {}
        if not ev["permitido"]:
            if not autorizar:
                self._acc_error(" ".join(ev["motivos"]), 403)
            if not ev.get("autorizable"):
                self._acc_error(" ".join(ev.get("motivos_bloqueantes") or ev["motivos"]), 403)
            motivo = str(motivo_autorizacion or "").strip()[:MOTIVO_MAX]
            if not motivo:
                self._acc_error("El motivo de la autorización es obligatorio.")
            # Nombre del catálogo de empleados, igual que "Reporta" en incidencias.
            usuario = self.user or {}
            guardia = self._reporta_sesion() or usuario.get("name") or usuario.get("email") or "guardia sin nombre"
            texto = (f"Autorizado bajo responsabilidad de {guardia}. Motivo: {motivo}. "
                     f"Pendientes: {'; '.join(ev['motivos_documentos'])}")
            data["comentario_acceso"] = [{"comentario_pase": texto, "tipo_de_comentario": "entrada"}]
        if self.validate_access_pass_location(str(qr), location):
            self._acc_error("El empleado ya se encuentra dentro de una ubicación.", 409)
        rec = self._acc_empleado(qr)
        a = rec.get("answers") or {}
        ef = self.Employee.employee_fields
        e = ev["empleado"]
        access_pass = {
            "_id": e["id"], "nombre": e["nombre"], "curp": e.get("curp") or "",
            "empresa": (e.get("empresa") or {}).get("razon_social") or "",
            "tipo_de_pase": TIPO_PASE_EMPLEADO,
            "foto": a.get(ef["picture"]) or [],
        }
        res = self._do_access(access_pass, location, area, data) or {}
        if res.get("status_code") not in (200, 201, 202):
            self._acc_error(f"No se pudo registrar la entrada en la bitácora: {res.get('json') or res}", 500)
        return res

    def salida_empleado(self, qr, location, area):
        """La salida no se condiciona: es la misma de los pases (busca por codigo_qr)."""
        return self.do_out(id_de_qr(qr), location, area)

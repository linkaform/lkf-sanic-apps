# -*- coding: utf-8 -*-
"""Motor de cumplimiento de Contratistas (ME-15).

Spec: clave10-sdk/specs/contratos/contratos-001-modelo-de-datos.md
(secciones "Requerimientos que exige un contrato" y "Cumplimiento de
requerimientos").

- Materializa en la forma Cumplimiento de requerimientos una fila por
  (contrato, requerimiento, sujeto, periodo). Solo el motor la escribe.
- Requerimientos de un contrato = los de sus servicios + perfiles + equipos,
  menos los excluidos de cada renglón. Ámbito Empresa aplica al contratista,
  Persona a cada empleado ligado (según su perfil; los de servicio a todos),
  Equipo a cada activo ligado al tipo (o al tipo, si no hay ninguno).
- Los requerimientos asignados a la relación generan filas con contrato vacío.
- Los homologados en el mapeo del contrato (ME-13) cuentan como de sus servicios.
- Periodos: único / por vigencia = una fila "unico"; por periodo = los
  periodos del año en curso dentro de la vigencia del sujeto (o los de su
  primer año, si el contrato empieza en un año futuro).
- Cambio de año: las filas de años anteriores se conservan y se siguen
  actualizando (diciembre vence en enero). Lo que quedó sin resolver sigue
  contando en los % y el estatus; lo resuelto queda como historial.
- Sincroniza por diferencia: crea lo nuevo, actualiza lo que cambió y borra
  lo que ya no aplica (renglón o empleado quitado, contrato cancelado).
- Recalcula los % y el estatus del contrato, y el % de la relación.
"""
from datetime import date

from bson import ObjectId

from .contratistas_contratos import ESTATUS, MESES, _fecha, _ids, _int, label, opt

AMBITOS = ["Empresa", "Persona", "Equipo"]
ESTADOS = ["Por transcurrir", "En plazo", "Por subir", "Por revisar", "Cumplido", "Rechazado",
           "Vencido", "En ceros", "No aplica"]
ESTADOS_MANUALES = ["No aplica", "Cumplido", "Rechazado", "Vencido"]
CUMPLE = ("Cumplido", "En ceros")
# "En plazo" (sin documento, aún no vence) sí cuenta: ya se pide y no está entregado.
NO_APLICABLE = ("No aplica", "Por transcurrir")
# No bloquean el contrato aunque el requerimiento sea limitante.
NO_PENDIENTE = ("Cumplido", "En ceros", "No aplica", "Por transcurrir")
DECISIONES = ["Pendiente", "Aprobado", "Rechazado"]
PERIODICIDAD_MESES = {"Mensual": 1, "Bimestral": 2, "Trimestral": 3, "Cuatrimestral": 4,
                      "Semestral": 6, "Anual": 12}
PERIODICIDAD_LETRA = {2: "B", 3: "T", 4: "C", 6: "S"}
PERIODICIDADES = ["Única", "Mensual", "Bimestral", "Trimestral", "Cuatrimestral", "Semestral", "Anual",
                  "Cada 3 años", "Cada 10 años"]
DIA_LIMITE = 17


def _fin_de_mes(anio, mes):
    sig = date(anio + mes // 12, mes % 12 + 1, 1)
    return date.fromordinal(sig.toordinal() - 1)


def _dia(anio, mes, dia):
    """Día `dia` del mes (recortado al último día); mes 13 = enero del siguiente."""
    while mes > 12:
        anio, mes = anio + 1, mes - 12
    return date(anio, mes, min(dia, _fin_de_mes(anio, mes).day))


def periodos(req, anio, desde, hasta):
    """Periodos de `req` en `anio` que tocan [desde, hasta] (fechas)."""
    unico = [{"clave": "unico", "inicio": desde.isoformat(), "fin": hasta.isoformat(), "vence": desde.isoformat()}]
    if req["vigencia_modo"] != "Periodo":
        return unico
    n = PERIODICIDAD_MESES.get(req["periodicidad"])
    if not n:  # Única, Cada 3 años, Cada 10 años
        return unico
    dia = req["dia_limite"] or DIA_LIMITE
    vence_meses = req["meses_periodo"]
    out = []
    for i, mes_ini in enumerate(range(1, 13, n)):
        mes_fin = mes_ini + n - 1
        inicio, fin = date(anio, mes_ini, 1), _fin_de_mes(anio, mes_fin)
        if fin < desde or inicio > hasta:
            continue
        # Vence el día límite del mes siguiente al periodo o, si hay meses
        # indicados (ICSOE: ene, may, sep), del primero que viene después.
        despues = [m for m in vence_meses if m > mes_fin]
        if despues:
            vence = _dia(anio, despues[0], dia)
        elif vence_meses:
            vence = _dia(anio + 1, vence_meses[0], dia)
        else:
            vence = _dia(anio, mes_fin + 1, dia)
        if n == 1:
            clave = f"{anio}-{mes_ini:02d}"
        elif n == 12:
            clave = f"{anio}"
        else:
            clave = f"{anio}-{PERIODICIDAD_LETRA[n]}{i + 1}"
        out.append({"clave": clave, "inicio": inicio.isoformat(), "fin": fin.isoformat(),
                    "vence": vence.isoformat()})
    return out


def porcentaje(estados):
    """% de filas que cumplen. None si no hay nada que aplique: el front muestra
    "Sin requerimientos" en vez de un 100% que no dice nada."""
    aplicables = [e for e in estados if e not in NO_APLICABLE]
    if not aplicables:
        return None
    return round(sum(1 for e in aplicables if e in CUMPLE) * 100 / len(aplicables))


def con_pct(answers, pcts):
    """answers con los campos nuevos (los % y, en la sync, el estatus). Uno que
    llega None se quita: patch_record reemplaza las answers completas, así que
    quitar la llave es dejar el campo vacío."""
    return {k: v for k, v in {**answers, **pcts}.items() if not (k in pcts and v is None)}


class CumplimientoMixin:
    """Se mezcla en Accesos junto con ContratosMixin y RelacionesMixin."""

    def _cum_error(self, msg, status=400):
        return self.LKFException({"title": "Cumplimiento", "msg": msg, "status_code": status})

    # --------------------------------------------------------- catálogos

    def _cum_requerimiento(self, req_id, cache):
        """Requerimiento normalizado (o None si no existe o está inactivo)."""
        key = f"req:{req_id}"
        if key not in cache:
            f = self.ctr_f["requerimientos_de_cumplimiento"]
            a = (self._ctr_get(self.REQUERIMIENTOS_FORM, req_id) or {}).get("answers")
            if not a or a.get(f["estatus"]) == opt("Inactivo"):
                cache[key] = None
            else:
                meses = a.get(f["meses_periodo"]) or []
                meses = meses if isinstance(meses, list) else [meses]
                cache[key] = {
                    "id": str(req_id),
                    "nombre": a.get(f["nombre"]) or "",
                    "ambito": label(AMBITOS, a.get(f["ambito"])) or "Empresa",
                    "vigencia_modo": label(["Vigencia", "Periodo"], a.get(f["vigencia_modo"])) or "Vigencia",
                    "periodicidad": label(PERIODICIDADES, a.get(f["periodicidad"])) or "Única",
                    "meses_periodo": sorted(MESES.index(m) + 1 for m in (label(MESES, x) for x in meses) if m),
                    "dia_limite": _int(a.get(f["dia_limite"]), 0),
                    "limitante": a.get(f["limitante"]) == opt("Sí"),
                }
        return cache[key]

    def _cum_reqs_recurso(self, recurso_id, cache):
        key = f"rec:{recurso_id}"
        if key not in cache:
            f = self.ctr_f["recursos_de_contrato"]
            a = (self._ctr_get(self.RECURSOS_CONTRATO_FORM, recurso_id) or {}).get("answers") or {}
            activo = a.get(f["estatus"]) != opt("Inactivo")
            cache[key] = [str(r.get(f["requerimientos_id"])) for r in (a.get(f["requerimientos"]) or [])
                          if activo and r.get(f["requerimientos_id"])]
        return cache[key]

    def _cum_documentos(self, empresa_id, cache):
        """Documentos de la empresa sujeto, de la subida más nueva a la más vieja."""
        key = f"docs:{empresa_id}"
        if key not in cache:
            f = self.ctr_f["documentos_de_cumplimiento"]
            cache[key] = self._doc_recientes(self._ctr_find(
                self.DOCUMENTOS_FORM, {f"answers.{f['dueno_empresa_id']}": empresa_id},
                sort=[("updated_at", -1)])) if self.DOCUMENTOS_FORM else []
        return cache[key]

    # ------------------------------------------------------------ estado

    def _cum_mismo_requerimiento(self, req_doc, fila, cache):
        """El del documento es el que se pide, o el contratista dijo que son equivalentes."""
        if req_doc == fila["requerimiento"]["id"]:
            return True
        key = f"eqv:{fila['sujeto']['empresa']['id']}"
        if key not in cache:
            cache[key] = self._eqv_mapa(self._eqv_relaciones(fila["sujeto"]["empresa"]["id"]))
        mapa = cache[key]
        return bool(mapa and req_doc) and self._eqv_canon(req_doc, mapa) == self._eqv_canon(fila["requerimiento"]["id"], mapa)

    def _cum_estado(self, fila, cliente_id, cache):
        """Estado calculado y el documento más reciente (regla de la spec).

        Uno nuevo que el cliente no ha aprobado, o que rechazó, no quita lo que ya
        tenía aprobado: la fila sigue cumpliendo mientras aquello esté vigente. Se
        regresa el nuevo, para que se vea que hay algo por revisar."""
        hoy = self._ctr_hoy().isoformat()
        p = fila["periodo"]
        if p["clave"] != "unico" and p["inicio"] > hoy:
            return "Por transcurrir", None
        f = self.ctr_f["documentos_de_cumplimiento"]
        suj = fila["sujeto"]
        nuevo = None
        for d in self._cum_documentos(suj["empresa"]["id"], cache):
            a = d.get("answers") or {}
            if not self._cum_mismo_requerimiento(str(a.get(f["requerimiento_id"]) or ""), fila, cache):
                continue
            if suj["tipo"] == "Persona" and str(a.get(f["dueno_empleado_id"]) or "") != suj["empleado"]["id"]:
                continue
            if suj["tipo"] == "Equipo" and str(a.get(f["dueno_equipo_id"]) or "") != suj["equipo"]["id"]:
                continue
            if p["clave"] != "unico" and a.get(f["periodo_clave"]) != p["clave"]:
                continue
            # MX-02: solo cubre al cliente con quien se compartió.
            if cliente_id not in {str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}:
                continue
            estado, aprobado = self._cum_estado_documento(a, cliente_id, p, hoy)
            nuevo = nuevo or (estado, d)
            if aprobado == "vigente":
                return ("En ceros" if estado == "En ceros" else "Cumplido"), nuevo[1]
            if aprobado == "vencido":  # lo último que aprobó ya venció: uno más viejo no lo revive
                break
        return nuevo or (("Por subir" if p["vence"] < hoy else "En plazo"), None)

    def _cum_estado_documento(self, a, cliente_id, periodo, hoy):
        """(estado del documento para ese cliente, cómo está lo que aprobó: "vigente",
        "vencido" o None). Sin aprobar cuenta la versión anterior que sí aprobó."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        # Lo de un año anterior se juzga al cierre de ese año: que el documento
        # venza después no deja pendiente lo que ya se cumplió.
        corte = min(hoy, f"{periodo['fin'][:4]}-12-31")

        def vigencia(vence):
            return "vigente" if not vence or str(vence)[:10] >= corte else "vencido"

        apr = next((x for x in a.get(f["aprobaciones"]) or []
                    if str(x.get(f["aprobacion_cliente_id"]) or "") == cliente_id), {})
        decision = label(DECISIONES, apr.get(f["aprobacion_decision"]))
        if decision == "Aprobado":
            if vigencia(a.get(f["vigencia_fin"])) == "vencido":
                return "Vencido", "vencido"
            return ("En ceros" if a.get(f["en_ceros"]) == opt("Sí") else "Cumplido"), "vigente"
        previa = vigencia(apr.get(f["aprobacion_previa_vence"])) if apr.get(f["aprobacion_previa_version"]) else None
        return ("Rechazado" if decision == "Rechazado" else "Por revisar"), previa

    # ------------------------------------------------------ filas deseadas

    def _cum_filas_contrato(self, rec, cache, anio=None):
        """Filas que exige el contrato hoy, o las de `anio` (sin estado aún)."""
        fc = self.ctr_f["contratos_de_servicio"]
        a = rec.get("answers") or {}
        if a.get(fc["estatus_manual"]) == opt("Cancelado"):
            return []
        ini, fin = _fecha(a.get(fc["inicio"])), _fecha(a.get(fc["fin"]))
        if not ini or not fin:
            return []
        # Un contrato que empieza en un año futuro pide desde ya los periodos
        # de su primer año (salen Por transcurrir / En plazo).
        anio = anio or max(self._ctr_hoy().year, ini.year)
        y0, y1 = date(anio, 1, 1), date(anio, 12, 31)
        base = {
            "relacion": {"id": str(a.get(fc["relacion_id"]) or ""), "nombre": a.get(fc["relacion"]) or ""},
            "contrato": {"id": str(rec["_id"]), "nombre": a.get(fc["folio"]) or ""},
        }
        empresa = {"id": str(a.get(fc["contratista_id"]) or ""), "nombre": a.get(fc["contratista"]) or ""}
        filas = []

        def agregar(req, sujeto, desde):
            d, h = max(desde, ini), fin
            if h < y0 or d > y1:
                return
            for p in periodos(req, anio, d, h):
                filas.append({**base, "requerimiento": {"id": req["id"], "nombre": req["nombre"]},
                              "limitante": req["limitante"], "sujeto": sujeto, "periodo": p})

        def reqs(ids, ambito, excluidos=()):
            for i in dict.fromkeys(ids):
                r = self._cum_requerimiento(i, cache)
                if r and r["ambito"] == ambito and i not in excluidos:
                    yield r

        servicio_reqs = [i for g in a.get(fc["servicios"]) or [] for i in
                         self._cum_reqs_recurso(str(g.get(fc["servicio_id"]) or ""), cache)]
        # ME-13: los homologados en el mapeo se exigen igual que los de los servicios.
        servicio_reqs += [str(g[fc["mapeo_requerimiento_id"]]) for g in a.get(fc["mapeo"]) or []
                          if g.get(fc["mapeo_requerimiento_id"])]
        # Empresa: de los servicios.
        for r in reqs(servicio_reqs, "Empresa"):
            agregar(r, {"tipo": "Empresa", "empresa": empresa}, ini)
        # Persona: perfil del empleado (menos excluidos del renglón) + servicios.
        perfiles = {str(g.get(fc["perfil_id"]) or ""): g for g in a.get(fc["perfiles"]) or []}
        for e in a.get(fc["empleados"]) or []:
            perfil_id = str(e.get(fc["empleado_perfil_id"]) or "")
            renglon = perfiles.get(perfil_id) or {}
            excl = _ids(renglon.get(fc["perfil_requerimientos_excluidos"]))
            sujeto = {"tipo": "Persona", "empresa": empresa,
                      "empleado": {"id": str(e.get(fc["empleado_id"]) or ""), "nombre": e.get(fc["empleado"]) or ""}}
            alta = _fecha(e.get(fc["empleado_fecha_alta"])) or ini
            for r in reqs(self._cum_reqs_recurso(perfil_id, cache) + servicio_reqs, "Persona", excl):
                agregar(r, sujeto, alta)
        # Equipo: cada activo real ligado a ese tipo; si aún no hay ninguno, el
        # tipo mismo, para que el contrato no salga completo sin activos.
        ligados = {}
        for g in a.get(fc["activos"]) or []:
            ligados.setdefault(str(g.get(fc["activo_equipo_id"]) or ""), []).append(g)
        for g in a.get(fc["equipos"]) or []:
            eq_id = str(g.get(fc["equipo_id"]) or "")
            excl = _ids(g.get(fc["equipo_requerimientos_excluidos"]))
            sujetos = [(str(x.get(fc["activo_id"]) or ""), x.get(fc["activo"]) or "", _fecha(x.get(fc["activo_fecha_alta"])) or ini)
                       for x in ligados.get(eq_id) or []] or [(eq_id, g.get(fc["equipo"]) or "", ini)]
            for sid, nombre, alta in sujetos:
                sujeto = {"tipo": "Equipo", "empresa": empresa, "equipo": {"id": sid, "nombre": nombre}}
                for r in reqs(self._cum_reqs_recurso(eq_id, cache) + servicio_reqs, "Equipo", excl):
                    agregar(r, sujeto, alta)
        return filas

    def _cum_filas_relacion(self, rel, cache, anio=None):
        """Filas de los requerimientos asignados a la relación (contrato vacío), hoy o de `anio`."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        a = rel.get("answers") or {}
        if a.get(fr["estatus"]) == opt("Inactivo"):
            return []
        anio = anio or self._ctr_hoy().year
        desde = max(_fecha(a.get(fr["fecha_alta"])) or date(anio, 1, 1), date(anio, 1, 1))
        hasta = date(anio, 12, 31)
        empresa = {"id": str(a.get(fr["contratista_id"]) or ""), "nombre": a.get(fr["contratista"]) or ""}
        base = {"relacion": {"id": str(rel["_id"]), "nombre": a.get(fr["folio"]) or ""}, "contrato": None}
        filas = []
        for g in a.get(fr["requerimientos_asignados"]) or []:
            r = self._cum_requerimiento(str(g.get(fr["requerimientos_asignados_id"]) or ""), cache)
            if not r or r["ambito"] != "Empresa":
                continue
            for p in periodos(r, anio, desde, hasta):
                filas.append({**base, "requerimiento": {"id": r["id"], "nombre": r["nombre"]},
                              "limitante": r["limitante"], "sujeto": {"tipo": "Empresa", "empresa": empresa},
                              "periodo": p})
        return filas

    def _cum_con_anteriores(self, generar, existentes):
        """Filas de hoy más las de años anteriores que se conservan.

        `generar(anio)` da las filas de ese año (None = hoy). De un año anterior
        entran las que ya están guardadas y siguen aplicando, y las que faltan
        pero aún no vencen (diciembre vence en enero). No se crean adeudos ya
        vencidos que nunca se pidieron."""
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        hoy = self._ctr_hoy()
        filas = generar(None)
        guardadas = {self._cum_llave_rec(r) for r in existentes}
        fines = [_fecha((r.get("answers") or {}).get(f["periodo_fin"])) for r in existentes]
        anios = {d.year for d in fines if d and d.year < hoy.year} | {hoy.year - 1}
        for anio in sorted(anios, reverse=True):
            for fila in generar(anio):
                p = fila["periodo"]
                if self._cum_llave(fila) in guardadas or (p["clave"] != "unico" and p["vence"] >= hoy.isoformat()):
                    filas.append(fila)
        return filas

    def _cum_contratos_terminados(self, ids):
        """De esos contratos, los que terminaron en un año anterior."""
        fc = self.ctr_f["contratos_de_servicio"]
        ids = [ObjectId(i) for i in ids if ObjectId.is_valid(i)]
        if not ids:
            return set()
        fines = {str(c["_id"]): _fecha((c.get("answers") or {}).get(fc["fin"]))
                 for c in self._ctr_find(self.CONTRATOS_FORM, {"_id": {"$in": ids}})}
        return {i for i, fin in fines.items() if fin and fin.year < self._ctr_hoy().year}

    def cum_filas_vigentes(self, rows, anio=None):
        """Las filas que se piden en el año en curso (o en `anio`, si es anterior).

        Un contrato o relación que aún no se recalcula este año sigue con sus
        filas del último: no tenerlas nuevas no es haber terminado."""
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        hoy = self._ctr_hoy().year

        def datos(r):
            a = r.get("answers") or {}
            fin = _fecha(a.get(f["periodo_fin"]))
            contrato = str(a.get(f["contrato_id"]) or "")
            return contrato, contrato or f"rel:{a.get(f['relacion_id'])}", a.get(f["periodo_clave"]) == "unico", \
                fin.year if fin else hoy

        ultimo = {}  # último año calculado, según sus periodos
        for r in rows:
            contrato, grupo, unico, fin = datos(r)
            if not unico:
                ultimo[grupo] = max(ultimo.get(grupo, 0), fin)
        atrasados = {g for g, y in ultimo.items() if y < hoy}
        atrasados -= self._cum_contratos_terminados([g for g in atrasados if not g.startswith("rel:")])

        def vigente(r):
            contrato, grupo, unico, fin = datos(r)
            if unico and not contrato:
                return True  # el de la relación se renueva cada año
            desde = ultimo[grupo] if grupo in atrasados and not unico else hoy
            return fin >= min(anio or hoy, desde)
        return [r for r in rows if vigente(r)]

    def cum_filas_que_cuentan(self, rows):
        """Las que entran en los % y los avisos: las vigentes y los periodos de
        años anteriores sin resolver."""
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        vigentes = {id(r) for r in self.cum_filas_vigentes(rows)}

        def cuenta(r):
            a = r.get("answers") or {}
            estado = label(ESTADOS_MANUALES, a.get(f["estado_manual"])) or label(ESTADOS, a.get(f["estado"]))
            return id(r) in vigentes or (a.get(f["periodo_clave"]) != "unico" and estado not in NO_PENDIENTE)
        return [r for r in rows if cuenta(r)]

    # --------------------------------------------------------- escritura

    @staticmethod
    def _cum_llave(fila):
        s = fila["sujeto"]
        sid = (s.get("empleado") or s.get("equipo") or s["empresa"])["id"]
        return ((fila["contrato"] or {}).get("id") or "", fila["requerimiento"]["id"], s["tipo"], sid,
                fila["periodo"]["clave"])

    def _cum_llave_rec(self, rec):
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        a = rec.get("answers") or {}
        tipo = label(AMBITOS, a.get(f["sujeto_tipo"])) or "Empresa"
        sid = a.get({"Persona": f["sujeto_empleado_id"], "Equipo": f["sujeto_equipo_id"]}.get(tipo, f["sujeto_empresa_id"]))
        return (str(a.get(f["contrato_id"]) or ""), str(a.get(f["requerimiento_id"]) or ""), tipo, str(sid or ""),
                a.get(f["periodo_clave"]) or "")

    def _cum_answers(self, fila, estado, doc):
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        fd = self.ctr_f["documentos_de_cumplimiento"]
        s, p = fila["sujeto"], fila["periodo"]
        a = {
            f["relacion_id"]: fila["relacion"]["id"], f["relacion"]: fila["relacion"]["nombre"],
            f["requerimiento_id"]: fila["requerimiento"]["id"], f["requerimiento"]: fila["requerimiento"]["nombre"],
            f["limitante"]: opt("Sí") if fila["limitante"] else opt("No"),
            f["sujeto_tipo"]: opt(s["tipo"]),
            f["sujeto_empresa_id"]: s["empresa"]["id"], f["sujeto_empresa"]: s["empresa"]["nombre"],
            f["periodo_clave"]: p["clave"], f["periodo_inicio"]: p["inicio"], f["periodo_fin"]: p["fin"],
            f["periodo_vence"]: p["vence"],
            f["estado"]: opt(estado),
            f["documento_id"]: str(doc["_id"]) if doc else "",
            f["documento"]: ((doc.get("answers") or {}).get(fd["folio"]) or "") if doc else "",
        }
        if fila["contrato"]:
            a.update({f["contrato_id"]: fila["contrato"]["id"], f["contrato"]: fila["contrato"]["nombre"]})
        if s.get("empleado"):
            a.update({f["sujeto_empleado_id"]: s["empleado"]["id"], f["sujeto_empleado"]: s["empleado"]["nombre"]})
        if s.get("equipo"):
            a.update({f["sujeto_equipo_id"]: s["equipo"]["id"], f["sujeto_equipo"]: s["equipo"]["nombre"]})
        return a

    def _cum_sincronizar(self, filas, existentes, cliente_id, cache):
        """Deja la forma igual a `filas`. Regresa los estados finales (con manual)."""
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        por_llave, duplicadas = {}, []
        for r in existentes:
            k = self._cum_llave_rec(r)
            if k in por_llave:
                duplicadas.append(r)
            else:
                por_llave[k] = r
        nuevas, cambios, estados, vistas = [], {}, [], set()
        for fila in filas:
            k = self._cum_llave(fila)
            if k in vistas:
                continue
            vistas.add(k)
            estado, doc = self._cum_estado(fila, cliente_id, cache)
            ans = self._cum_answers(fila, estado, doc)
            r = por_llave.get(k)
            if not r:
                nuevas.append(ans)
                estados.append(estado)
                continue
            actual = r.get("answers") or {}
            manual = label(ESTADOS_MANUALES, actual.get(f["estado_manual"]))
            estados.append(manual or estado)
            # estado_manual y motivo_manual no se tocan: los fija el cliente.
            dif = {c: v for c, v in ans.items() if (actual.get(c) if actual.get(c) is not None else "") != v}
            if dif:
                cambios.setdefault(tuple(sorted(dif.items())), []).append(str(r["_id"]))
        sobran = [str(r["_id"]) for k, r in por_llave.items() if k not in vistas] + [str(r["_id"]) for r in duplicadas]
        if nuevas:
            metadata = self.lkf_api.get_metadata(form_id=self.CUMPLIMIENTO_FORM)
            props = {"device_properties": {"System": "Script", "Module": "Accesos",
                                           "Process": "Contratistas · cumplimiento", "Action": "motor_cumplimiento"}}
            res = self.lkf_api.post_forms_answers_list(
                [{**metadata, "properties": props, "answers": a} for a in nuevas])
            malas = [x for x in res or [] if x.get("status_code") not in (200, 201, 202)]
            if malas:
                self._cum_error(f"No se pudieron crear {len(malas)} de {len(nuevas)} filas de cumplimiento: "
                                f"{(malas[0].get('json') or malas[0])}", 500)
        sin_guardar = 0
        for dif, ids in cambios.items():
            # Sin threading: esa ruta no copia el JWT de la petición a los hilos.
            res = self.lkf_api.patch_multi_record(dict(dif), self.CUMPLIMIENTO_FORM, record_id=ids)
            sin_guardar += self._cum_sin_guardar(res, ids, dict(dif))
        if sobran:
            res = self.lkf_api.patch_record_list(
                {"deleted_objects": [f"/api/infosync/form_answer/{i}/" for i in sobran]})
            # Regresa [(índice, respuesta)].
            sin_guardar += self._cum_sin_guardar(res[0][1] if res else None, sobran)
        out = {"creadas": len(nuevas), "actualizadas": sum(len(v) for v in cambios.values()),
               "borradas": len(sobran), "estados": estados}
        if sin_guardar:
            out["sin_guardar"] = sin_guardar
        return out

    def _cum_sin_guardar(self, res, ids, dif=None):
        """Cuántas de esas filas no quedaron cambiadas a `dif` (o borradas, sin `dif`).

        linkaform_api no lanza si LinkaForm rechaza la escritura: sin esto, un
        vencido que no se guardó pasa por bueno. Se reporta y no se lanza, porque
        el motor también corre al final de otras acciones que ya se guardaron. Con
        una respuesta mala se revisa en Mongo: un 502 se reintenta por dentro,
        pero lo que regresa es la primera respuesta."""
        status = (res or {}).get("status_code")
        if status in (200, 201, 202, 204):
            return 0
        rows = self._ctr_find(self.CUMPLIMIENTO_FORM, {"_id": {"$in": [ObjectId(i) for i in ids]}})
        malas = [r for r in rows if not dif or any((r.get("answers") or {}).get(c, "") != v for c, v in dif.items())]
        if malas:
            print(f"[cumplimiento] LinkaForm respondió {status}: {len(malas)} de {len(ids)} filas sin guardar",
                  flush=True)
        return len(malas)

    # ------------------------------------------------------------ motor

    def recalcular_contrato(self, contrato_id, cache=None):
        """Sincroniza las filas del contrato y guarda % y estatus. Regresa resumen."""
        if not self.CUMPLIMIENTO_FORM:
            return None
        cache = {} if cache is None else cache
        fc = self.ctr_f["contratos_de_servicio"]
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        rec = self._ctr_get(self.CONTRATOS_FORM, contrato_id)
        if not rec:
            return None
        a = rec.get("answers") or {}
        # Contrato que llegó de la cuenta del cliente: sus filas, % y estatus los
        # manda el cliente (sync_cumplimiento_a_contratista). Aquí no se calculan:
        # los requerimientos no existen en esta cuenta y se borrarían las filas.
        if self.sync_es_espejo(a):
            return {"contrato": str(contrato_id), "espejo": True}
        existentes = self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{fcu['contrato_id']}": str(contrato_id)})
        filas = self._cum_con_anteriores(lambda anio: self._cum_filas_contrato(rec, cache, anio), existentes)
        res = self._cum_sincronizar(filas, existentes, str(a.get(fc["cliente_id"]) or ""), cache)

        # % del contrato (los tres anillos) y estatus.
        rows = self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{fcu['contrato_id']}": str(contrato_id)})
        fin = _fecha(a.get(fc["fin"]))
        # Un contrato que terminó en un año anterior conserva su % con todas sus filas.
        if not fin or fin.year >= self._ctr_hoy().year:
            rows = self.cum_filas_que_cuentan(rows)
        def est(r):
            x = r.get("answers") or {}
            return label(ESTADOS_MANUALES, x.get(fcu["estado_manual"])) or label(ESTADOS, x.get(fcu["estado"])) or "En plazo"
        def tipo(r):
            return label(AMBITOS, (r.get("answers") or {}).get(fcu["sujeto_tipo"]))
        def unico(r):
            return (r.get("answers") or {}).get(fcu["periodo_clave"]) == "unico"
        nuevos = {
            fc["cumplimiento_pct"]: porcentaje([est(r) for r in rows]),
            fc["cumplimiento_contrato_pct"]: porcentaje([est(r) for r in rows if tipo(r) == "Empresa" and unico(r)]),
            fc["cumplimiento_empleados_pct"]: porcentaje([est(r) for r in rows if tipo(r) == "Persona"]),
            fc["cumplimiento_periodicos_pct"]: porcentaje([est(r) for r in rows if not unico(r)]),
        }
        # Calcular toma segundos y el PATCH reemplaza el registro completo: se relee
        # para no quitar a quien ligaron mientras tanto.
        a = (self._ctr_get(self.CONTRATOS_FORM, contrato_id) or rec).get("answers") or {}
        antes = label(ESTATUS, a.get(fc["estatus"]))
        a2 = con_pct(a, nuevos)
        despues = self.ctr_calcular_estatus(a2, str(contrato_id))
        a2[fc["estatus"]] = opt(despues)
        if a.get(fc["estatus"]) != a2[fc["estatus"]] or any(a.get(k) != v for k, v in nuevos.items()):
            self._ctr_patch(self.CONTRATOS_FORM, str(contrato_id), a2, "motor_cumplimiento")
            if antes != despues:
                self._ctr_evento(str(contrato_id), a.get(fc["folio"]) or "", "Estatus",
                                 f"Estatus: {antes} → {despues} (cumplimiento)",
                                 {"estatus": antes}, {"estatus": despues})
        res.pop("estados", None)
        res.update({"contrato": str(contrato_id), "estatus": despues, "cumplimiento_pct": nuevos[fc["cumplimiento_pct"]]})
        res["sync"] = self.sync_cumplimiento_seguro(str(contrato_id))
        self._cum_compartir_nuevas(res, a.get(fc["contratista_id"]), a.get(fc["relacion_id"]))
        return res

    def _cum_compartir_nuevas(self, res, contratista_id, relacion_id):
        """Un cliente de esta misma cuenta me pide algo nuevo: se le comparte lo que ya
        tengo. Al final del recálculo, que ya leyó los documentos."""
        propia = str((self.ctr_empresa_propia() or {}).get("_id") or "") if res.get("creadas") else ""
        if propia and relacion_id and propia == str(contratista_id or ""):
            self._sync_en_fondo((self.sync_compartir_relacion, (str(relacion_id),), {}))

    def recalcular_relacion(self, relacion_id, cache=None, solo_filas=False):
        """Sincroniza las filas asignadas a la relación y guarda su % (`solo_filas` = sin el %)."""
        if not self.CUMPLIMIENTO_FORM:
            return None
        cache = {} if cache is None else cache
        fr = self.ctr_f["relaciones_entre_empresas"]
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        rel = self._ctr_get(self.RELACIONES_FORM, relacion_id)
        if not rel:
            return None
        a = rel.get("answers") or {}
        existentes = self._ctr_find(self.CUMPLIMIENTO_FORM, {
            f"answers.{fcu['relacion_id']}": str(relacion_id),
            f"answers.{fcu['contrato_id']}": {"$in": [None, ""]}})
        filas = self._cum_con_anteriores(lambda anio: self._cum_filas_relacion(rel, cache, anio), existentes)
        res = self._cum_sincronizar(filas, existentes, str(a.get(fr["cliente_id"]) or ""), cache)
        if solo_filas:
            self._cum_compartir_nuevas(res, a.get(fr["contratista_id"]), relacion_id)
            return {**res, "relacion": str(relacion_id)}
        rows = self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{fcu['relacion_id']}": str(relacion_id)})
        pct = porcentaje([label(ESTADOS_MANUALES, (r.get("answers") or {}).get(fcu["estado_manual"]))
                          or label(ESTADOS, (r.get("answers") or {}).get(fcu["estado"])) or "En plazo"
                          for r in self.cum_filas_que_cuentan(rows)])
        a = (self._ctr_get(self.RELACIONES_FORM, relacion_id) or rel).get("answers") or {}  # igual que el contrato
        if a.get(fr["cumplimiento_pct"]) != pct:
            self._ctr_patch(self.RELACIONES_FORM, str(relacion_id), con_pct(a, {fr["cumplimiento_pct"]: pct}),
                            "motor_cumplimiento")
        res.pop("estados", None)
        res.update({"relacion": str(relacion_id), "cumplimiento_pct": pct})
        self._cum_compartir_nuevas(res, a.get(fr["contratista_id"]), relacion_id)
        return res

    def cum_despues_de_contrato(self, contrato_id):
        """Gancho de ME-14: recalcula contrato y relación tras guardar."""
        if not self.CUMPLIMIENTO_FORM:
            return
        cache = {}
        self.recalcular_contrato(contrato_id, cache)
        rel_id = ((self._ctr_get(self.CONTRATOS_FORM, contrato_id) or {}).get("answers") or {}).get(
            self.ctr_f["contratos_de_servicio"]["relacion_id"])
        if rel_id:
            self.recalcular_relacion(str(rel_id), cache)

    # ------------------------------------------------------------------ API

    def _cum_relaciones_visibles(self, mi_empresa):
        fr = self.ctr_f["relaciones_entre_empresas"]
        return [str(r["_id"]) for r in self._ctr_find(self.RELACIONES_FORM, {"$or": [
            {f"answers.{fr['cliente_id']}": mi_empresa}, {f"answers.{fr['contratista_id']}": mi_empresa}]})]

    def cum_fila_out(self, rec):
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        a = rec.get("answers") or {}
        tipo = label(AMBITOS, a.get(f["sujeto_tipo"])) or "Empresa"
        sujeto = {"tipo": tipo, "empresa": {"id": str(a.get(f["sujeto_empresa_id"]) or ""),
                                            "nombre": a.get(f["sujeto_empresa"]) or ""}}
        if a.get(f["sujeto_empleado_id"]):
            sujeto["empleado"] = {"id": str(a[f["sujeto_empleado_id"]]), "nombre": a.get(f["sujeto_empleado"]) or ""}
        if a.get(f["sujeto_equipo_id"]):
            sujeto["equipo"] = {"id": str(a[f["sujeto_equipo_id"]]), "nombre": a.get(f["sujeto_equipo"]) or ""}
        manual = label(ESTADOS_MANUALES, a.get(f["estado_manual"]))
        out = {
            "id": str(rec["_id"]),
            "relacion": str(a.get(f["relacion_id"]) or ""),
            "contrato": str(a.get(f["contrato_id"])) if a.get(f["contrato_id"]) else None,
            "requerimiento": {"id": str(a.get(f["requerimiento_id"]) or ""), "nombre": a.get(f["requerimiento"]) or ""},
            "limitante": a.get(f["limitante"]) == opt("Sí"),
            "sujeto": sujeto,
            "periodo": {"clave": a.get(f["periodo_clave"]) or "", "inicio": a.get(f["periodo_inicio"]) or "",
                        "fin": a.get(f["periodo_fin"]) or "", "vence": a.get(f["periodo_vence"]) or ""},
            "documento": a.get(f["documento_id"]) or None,
            "estado": manual or label(ESTADOS, a.get(f["estado"])) or "En plazo",
        }
        if manual:
            out["motivo_manual"] = a.get(f["motivo_manual"]) or ""
        return out

    def list_cumplimiento(self, relacion_id=None, contrato_id=None, sujeto_tipo=None, empleado_id=None, anio=None):
        if not self.CUMPLIMIENTO_FORM:
            return []
        mi_empresa = self.ctr_empresa_activa_id()
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        # Sin `anio`: lo vigente y lo pendiente de años anteriores, no el historial.
        # Un contrato que ya terminó sí muestra todo lo suyo.
        solo_cuentan = not anio
        if contrato_id:
            a = (self._ctr_contrato_visible(contrato_id) or {}).get("answers") or {}
            fin = _fecha(a.get(self.ctr_f["contratos_de_servicio"]["fin"]))
            if fin and fin.year < self._ctr_hoy().year:
                solo_cuentan = False
            match = {f"answers.{f['contrato_id']}": str(contrato_id)}
        elif relacion_id:
            self._rel_visible(relacion_id, mi_empresa)
            match = {f"answers.{f['relacion_id']}": str(relacion_id)}
        else:
            match = {f"answers.{f['relacion_id']}": {"$in": self._cum_relaciones_visibles(mi_empresa)}}
        if sujeto_tipo:
            if sujeto_tipo not in AMBITOS:
                self._cum_error(f"sujeto_tipo no válido: {sujeto_tipo}.")
            match[f"answers.{f['sujeto_tipo']}"] = opt(sujeto_tipo)
        if empleado_id:
            match[f"answers.{f['sujeto_empleado_id']}"] = str(empleado_id)
        if anio:
            # Los "unico" de un contrato que terminó antes de ese año, o que empieza
            # después, no se piden en él.
            match["$or"] = [{f"answers.{f['periodo_clave']}": "unico",
                             "$or": [{f"answers.{f['contrato_id']}": {"$in": [None, ""]}},
                                     {f"answers.{f['periodo_fin']}": {"$gte": f"{_int(anio)}-"},
                                      f"answers.{f['periodo_inicio']}": {"$lte": f"{_int(anio)}-12-31"}}]},
                            {f"answers.{f['periodo_inicio']}": {"$regex": f"^{_int(anio)}-"}}]
        rows = self._ctr_find(self.CUMPLIMIENTO_FORM, match,
                              sort=[(f"answers.{f['requerimiento']}", 1), (f"answers.{f['periodo_inicio']}", 1)])
        return [self.cum_fila_out(r) for r in (self.cum_filas_que_cuentan(rows) if solo_cuentan else rows)]

    def set_estado_cumplimiento(self, cumplimiento_id, estado=None, motivo=""):
        """Fija o quita el estado manual (ccOv). Solo el cliente de la relación."""
        if not self.CUMPLIMIENTO_FORM:
            self._cum_error("La forma Cumplimiento de requerimientos no está instalada.", 409)
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        fr = self.ctr_f["relaciones_entre_empresas"]
        motivo = (motivo or "").strip()
        if not motivo:
            self._cum_error("El motivo es obligatorio.")
        if estado not in (None, "", *ESTADOS_MANUALES):
            self._cum_error(f"Estado manual no válido: {estado}. Opciones: {', '.join(ESTADOS_MANUALES)}.")
        rec = self._ctr_get(self.CUMPLIMIENTO_FORM, cumplimiento_id)
        if not rec:
            self._cum_error("La fila de cumplimiento no existe.", 404)
        a = rec.get("answers") or {}
        mi_empresa = self.ctr_empresa_activa_id()
        rel = self._rel_visible(str(a.get(f["relacion_id"]) or ""), mi_empresa)
        if str((rel.get("answers") or {}).get(fr["cliente_id"]) or "") != mi_empresa:
            self._cum_error("Solo el cliente de la relación puede fijar el estado.", 403)
        self.lkf_api.patch_multi_record({f["estado_manual"]: opt(estado) if estado else "",
                                         f["motivo_manual"]: motivo if estado else ""},
                                        self.CUMPLIMIENTO_FORM, record_id=[str(cumplimiento_id)])
        if a.get(f["contrato_id"]):
            self.cum_despues_de_contrato(str(a[f["contrato_id"]]))
        else:
            self.recalcular_relacion(str(a.get(f["relacion_id"])))
        return self.cum_fila_out(self._ctr_get(self.CUMPLIMIENTO_FORM, cumplimiento_id))

    def recalcular_cumplimiento(self, contrato_id=None, relacion_id=None, empresa_id=None):
        """Recalcula un contrato, una relación (con sus contratos) o todo lo de mi empresa.

        Para soporte y para la corrida diaria (cambio de periodo y vencidos), que
        pasa `empresa_id`. Al recalcular todo, un registro que falla se reporta con
        "error" y los demás siguen."""
        mi_empresa = empresa_id or self.ctr_empresa_activa_id()
        cache, out = {}, []
        if contrato_id:
            self._ctr_contrato_visible(contrato_id)
            self.cum_despues_de_contrato(str(contrato_id))
            return [self.recalcular_contrato(str(contrato_id), cache)]
        rel_ids = [str(relacion_id)] if relacion_id else self._cum_relaciones_visibles(mi_empresa)
        if relacion_id:
            self._rel_visible(relacion_id, mi_empresa)

        def correr(tipo, fn, rec_id, *args, **kw):
            try:
                return fn(rec_id, *args, **kw)
            except Exception as e:  # noqa: BLE001
                if relacion_id:
                    raise
                print(f"[cumplimiento] {tipo} {rec_id} no se pudo recalcular: {e}", flush=True)
                return {tipo: rec_id, "error": str(e)[:300]}

        fc = self.ctr_f["contratos_de_servicio"]
        for rid in rel_ids:
            cache = {}  # por relación: los documentos se releen durante una corrida larga
            # Primero las filas de la relación: lo limitante de ahí también decide el
            # estatus de sus contratos. Su % va al final porque cuenta las de todos.
            filas_rel = correr("relacion", self.recalcular_relacion, rid, cache, solo_filas=True)
            contratos = correr("relacion", lambda r: self._ctr_find(
                self.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": r}), rid)
            if isinstance(contratos, dict):  # no se pudieron leer: sigue con la otra relación
                out.append(contratos)
                continue
            for c in contratos:
                out.append(correr("contrato", self.recalcular_contrato, str(c["_id"]), cache))
            res = correr("relacion", self.recalcular_relacion, rid, cache)
            # Los cambios de filas se hicieron en la primera vuelta; si algo quedó sin
            # guardar, la segunda lo volvió a intentar y manda su resultado.
            if filas_rel and res and "error" not in res:
                for k in ("creadas", "actualizadas", "borradas"):
                    res[k] = max(res.get(k, 0), filas_rel.get(k, 0))
            out.append(res)
        return [x for x in out if x]

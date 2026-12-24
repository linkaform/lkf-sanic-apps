# -*- coding: utf-8 -*-
"""Equivalencias de requerimientos por cliente (lado contratista).

Cada cliente pide sus documentos con su propio catálogo: el "INE" de uno y la
"Identificación oficial" de otro son registros distintos, y un documento solo lleva
un requerimiento. Aquí el contratista dice, una vez por cliente, cuál de sus
requerimientos cubre cada uno que le pide ese cliente. Con eso un documento:

- se comparte solo con los clientes que lo piden (directo o por equivalencia) y
  donde está su empleado o activo;
- viaja a cada cliente con el requerimiento de ese cliente (`_eqv_answers_para`).
  Cada quien lo aprueba por su cuenta.

Se guardan en la relación (grupo `equivalencias`) de la cuenta del contratista. "Mío"
es un requerimiento del catálogo de la cuenta, o el de otro cliente. El mapeo del
contrato (contratistas_mapeo.py, ME-13) es otra cosa: ahí el cliente homologa los
textos de su contrato con su propio catálogo.
"""
import re

from .contratistas_contratos import label, opt
from .contratistas_mapeo import HOMOLOGA, NIVELES, SUGIERE, _norm, similitud

LETRA_PERIODICIDAD = {"B": "Bimestral", "T": "Trimestral", "C": "Cuatrimestral", "S": "Semestral"}
UNICA = "Única"


def periodicidad_de(clave):
    """De la clave del periodo: 2026-05 mensual, 2026 anual, 2026-B1 bimestral, unico."""
    clave = str(clave or "")
    if re.fullmatch(r"\d{4}-\d{2}", clave):
        return "Mensual"
    if re.fullmatch(r"\d{4}", clave):
        return "Anual"
    m = re.fullmatch(r"\d{4}-([BTCS])\d+", clave)
    return LETRA_PERIODICIDAD[m[1]] if m else UNICA


def parecido(nombre, mio):
    """0 a 1 contra el nombre y el código. "INE" dentro de "INE vigente" cuenta aunque
    las letras en común sean pocas."""
    def uno(otro):
        a, b = set(_norm(nombre).split()), set(_norm(otro).split())
        contenido = bool(a and b) and (a <= b or b <= a)
        return max(similitud(nombre, otro), HOMOLOGA if contenido else 0)
    return max(uno(mio["nombre"]), uno(mio.get("codigo") or ""))


class EquivalenciasMixin:
    """Se mezcla en Accesos junto con RelacionesMixin, CumplimientoMixin y DocumentosMixin."""

    def _eqv_error(self, msg, status=400):
        return self.LKFException({"title": "Equivalencias", "msg": msg, "status_code": status})

    # ------------------------------------------------------------- datos

    def _eqv_relaciones(self, contratista_id):
        """Relaciones activas donde esa empresa es el contratista."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        if not (self.RELACIONES_FORM and contratista_id):
            return []
        return self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['contratista_id']}": str(contratista_id),
                                                     f"answers.{fr['estatus']}": opt("Activo")})

    def _eqv_mapa(self, relaciones):
        """{requerimiento del cliente: el mío} de todas mis relaciones."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        return {str(g[fr["eqv_requerimiento_id"]]): str(g[fr["eqv_mio_id"]])
                for r in relaciones for g in (r.get("answers") or {}).get(fr["equivalencias"]) or []
                if g.get(fr["eqv_requerimiento_id"]) and g.get(fr["eqv_mio_id"])}

    @staticmethod
    def _eqv_canon(requerimiento_id, mapa):
        """El requerimiento que representa a todos sus equivalentes."""
        vistos = set()
        while requerimiento_id in mapa and requerimiento_id not in vistos:
            vistos.add(requerimiento_id)
            requerimiento_id = mapa[requerimiento_id]
        return requerimiento_id

    def _eqv_pedidos(self, relacion_id):
        """{id: {id, nombre, nivel, periodicidad}} de lo que pide ese cliente, según las
        filas de cumplimiento de la relación."""
        if not self.CUMPLIMIENTO_FORM:
            return {}
        f = self.ctr_f["cumplimiento_de_requerimientos"]
        out = {}
        for r in self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{f['relacion_id']}": str(relacion_id)}):
            a = r.get("answers") or {}
            rid = str(a.get(f["requerimiento_id"]) or "")
            if not rid:
                continue
            x = out.setdefault(rid, {"id": rid, "nombre": a.get(f["requerimiento"]) or "",
                                     "nivel": label(NIVELES, a.get(f["sujeto_tipo"])) or "Empresa", "periodicidad": UNICA})
            if x["periodicidad"] == UNICA:
                x["periodicidad"] = periodicidad_de(a.get(f["periodo_clave"]))
        return out

    def _eqv_catalogo(self):
        """Mis requerimientos activos, con la misma forma que `_eqv_pedidos`."""
        from .contratistas_cumplimiento import PERIODICIDAD_MESES

        cache = {}
        out = {}
        for c in self._map_catalogo():
            r = self._cum_requerimiento(c["id"], cache) or {}
            periodico = r.get("vigencia_modo") == "Periodo" and r.get("periodicidad") in PERIODICIDAD_MESES
            out[c["id"]] = {**c, "periodicidad": r["periodicidad"] if periodico else UNICA}
        return out

    # --------------------------------------------------------- documentos

    def _eqv_para(self, a, pedidos, mapa):
        """Requerimiento de ese cliente que cubre el documento, o None si no lo pide."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        mio = str(a.get(f["requerimiento_id"]) or "")
        if not mio:
            return None
        if mio in pedidos:
            return pedidos[mio]
        canon = self._eqv_canon(mio, mapa)
        nivel = label(NIVELES, a.get(f["dueno_tipo"])) or "Empresa"
        periodo = periodicidad_de(a.get(f["periodo_clave"]))
        return next((p for p in pedidos.values() if p["nivel"] == nivel and p["periodicidad"] in (UNICA, periodo)
                     and self._eqv_canon(p["id"], mapa) == canon), None)

    def _eqv_excluidos(self, a):
        """Clientes a los que el dueño se lo quitó a mano: no se les vuelve a compartir solo."""
        return set(str(a.get(self.ctr_f["documentos_de_cumplimiento"]["no_compartir_con"]) or "").split(",")) - {""}

    def _eqv_clientes(self, a):
        """{cliente_id: nombre} de los clientes que piden este documento mío. Un
        contratista que trabaja dentro de la cuenta de su cliente no tiene otros."""
        f, fr = self.ctr_f["documentos_de_cumplimiento"], self.ctr_f["relaciones_entre_empresas"]
        duena = str(a.get(f["dueno_empresa_id"]) or "")
        if duena != str((self.ctr_empresa_propia() or {}).get("_id") or ""):
            return self._doc_clientes(duena)
        relaciones = self._eqv_relaciones(duena)
        mapa = self._eqv_mapa(relaciones)
        out = {}
        for r in relaciones:
            ra = r.get("answers") or {}
            if str(ra.get(fr["cliente_id"])) in self._eqv_excluidos(a):
                continue
            if self._eqv_para(a, self._eqv_pedidos(r["_id"]), mapa) and self._sync_sujetos_en_contrato(str(r["_id"]))(a):
                out[str(ra.get(fr["cliente_id"]))] = ra.get(fr["cliente"]) or ""
        return out

    def _eqv_compartir_en(self, a, cliente_id, cliente):
        """Agrega el cliente a las respuestas del documento, o regresa su decisión a
        Pendiente si ya estaba."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        a[f["compartido_con"]] = [x for x in a.get(f["compartido_con"]) or []
                                  if str(x.get(f["compartido_con_id"]) or "") != cliente_id] + [
            {f["compartido_con_id"]: cliente_id, f["compartido_con_nombre"]: cliente}]
        a[f["aprobaciones"]] = [x for x in a.get(f["aprobaciones"]) or []
                                if str(x.get(f["aprobacion_cliente_id"]) or "") != cliente_id] + [
            {f["aprobacion_cliente_id"]: cliente_id, f["aprobacion_cliente"]: cliente,
             f["aprobacion_decision"]: opt("Pendiente")}]

    def _eqv_guardar_documento(self, documento_id, a, accion):
        f = self.ctr_f["documentos_de_cumplimiento"]
        estatus = opt(self._doc_estatus(a))
        a[f["estatus"]] = estatus
        if a.get(f["versiones"]):
            a[f["versiones"]] = a[f["versiones"]][:-1] + [{**a[f["versiones"]][-1], f["version_estatus"]: estatus}]
        self._ctr_patch(self.DOCUMENTOS_FORM, documento_id, a, accion)

    def _eqv_mis_documentos(self, contratista_id):
        f = self.ctr_f["documentos_de_cumplimiento"]
        return self._ctr_find(self.DOCUMENTOS_FORM, {
            f"answers.{f['dueno_empresa_id']}": str(contratista_id),
            f"answers.{f['requerimiento_id']}": {"$nin": [None, ""]}}) if self.DOCUMENTOS_FORM else []

    def _eqv_compartir_relacion(self, relacion_id):
        """Comparte con ese cliente mis documentos que pide y aún no tiene (llegó un
        contrato, un requerimiento o una persona). Regresa sus ids."""
        f, fr = self.ctr_f["documentos_de_cumplimiento"], self.ctr_f["relaciones_entre_empresas"]
        rel = self._ctr_get(self.RELACIONES_FORM, str(relacion_id)) or {}
        ra = rel.get("answers") or {}
        cliente_id, dueno_id = str(ra.get(fr["cliente_id"]) or ""), str(ra.get(fr["contratista_id"]) or "")
        propia = str((self.ctr_empresa_propia() or {}).get("_id") or "")
        if not cliente_id or dueno_id != propia or ra.get(fr["estatus"]) == opt("Inactivo"):
            return []
        pedidos, mapa = self._eqv_pedidos(relacion_id), self._eqv_mapa(self._eqv_relaciones(dueno_id))
        en_contrato = self._sync_sujetos_en_contrato(str(relacion_id))
        out = []
        for d in self._eqv_mis_documentos(dueno_id) if pedidos else []:
            a = dict(d.get("answers") or {})
            if cliente_id in self._eqv_excluidos(a) | {
                    str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}:
                continue
            if self._eqv_para(a, pedidos, mapa) and en_contrato(a):
                self._eqv_compartir_en(a, cliente_id, ra.get(fr["cliente"]) or "")
                self._eqv_guardar_documento(str(d["_id"]), a, "compartir_documento")
                out.append(str(d["_id"]))
        return out

    def _eqv_answers_para(self, relacion_id):
        """fn(answers) -> lo que se le manda a ese cliente: con su requerimiento, y sin
        nada de los demás (con quién lo compartí, qué decidieron o comentaron, sus contratos)."""
        f, fr, fc = (self.ctr_f[k] for k in ("documentos_de_cumplimiento", "relaciones_entre_empresas", "contratos_de_servicio"))
        contratos = {str(c["_id"]) for c in self._ctr_find(self.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": str(relacion_id)})}
        ra = (self._ctr_get(self.RELACIONES_FORM, str(relacion_id)) or {}).get("answers") or {}
        cliente_id = str(ra.get(fr["cliente_id"]) or "")
        pedidos, mapa = self._eqv_pedidos(relacion_id), self._eqv_mapa(self._eqv_relaciones(ra.get(fr["contratista_id"])))

        def para(a):
            a = dict(a or {})
            for grupo, campo in (("compartido_con", "compartido_con_id"), ("aprobaciones", "aprobacion_cliente_id")):
                if a.get(f[grupo]):
                    a[f[grupo]] = [x for x in a[f[grupo]] if str(x.get(f[campo]) or "") == cliente_id]
            a[f["contratos"]] = [x for x in a.get(f["contratos"]) or [] if str(x.get(f["contratos_id"]) or "") in contratos]
            a[f["comentarios"]] = self._doc_comentarios_para(a, cliente_id)
            a[f["versiones"]] = [{k: v for k, v in x.items() if k not in (f["version_estatus"], f["version_motivo_rechazo"])}
                                 for x in a.get(f["versiones"]) or []]
            a[f["estatus"]] = opt(self._doc_estatus(a))
            a.pop(f["no_compartir_con"], None)
            req = self._eqv_para(a, pedidos, mapa)
            if req:
                a[f["requerimiento_id"]], a[f["requerimiento"]] = req["id"], req["nombre"]
            return a
        return para

    # --------------------------------------------------------------- API

    def _eqv_relacion(self, relacion_id):
        """(registro, answers) de una relación donde mi empresa es el contratista."""
        rec = self._rel_visible(relacion_id)
        fr = self.ctr_f["relaciones_entre_empresas"]
        a = rec.get("answers") or {}
        if str(a.get(fr["contratista_id"]) or "") != self.ctr_empresa_activa_id():
            self._eqv_error("Las equivalencias las define el contratista.", 403)
        return rec, a

    def _eqv_opciones(self, relacion_id, relaciones, mapa):
        """{id: requerimiento} que puedo elegir como míos: mi catálogo y lo que piden mis
        otros clientes, sin repetir los que ya son equivalentes entre sí."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        todas = {i: {**r, "origen": "Mi catálogo"} for i, r in self._eqv_catalogo().items()}
        for r in relaciones:
            if str(r["_id"]) != str(relacion_id):
                for i, p in self._eqv_pedidos(r["_id"]).items():
                    todas.setdefault(i, {**p, "origen": (r.get("answers") or {}).get(fr["cliente"]) or ""})
        return {i: o for i, o in todas.items() if i not in mapa}

    @staticmethod
    def _eqv_compatible(pedido, mio):
        """Mismo nivel y, si el cliente lo pide por periodo, el mismo periodo."""
        return pedido["nivel"] == mio["nivel"] and pedido["periodicidad"] in (UNICA, mio["periodicidad"])

    def get_equivalencias(self, relacion_id):
        """Lo que pide el cliente, con qué lo cubro y una sugerencia por nombre o código."""
        rec, a = self._eqv_relacion(relacion_id)
        fr = self.ctr_f["relaciones_entre_empresas"]
        pedidos = self._eqv_pedidos(rec["_id"])
        relaciones = self._eqv_relaciones(a.get(fr["contratista_id"]))
        mapa = self._eqv_mapa(relaciones)
        guardadas = {str(g.get(fr["eqv_requerimiento_id"]) or ""): g for g in a.get(fr["equivalencias"]) or []}
        # Lo guardado aquí no estorba: se puede cambiar.
        opciones = self._eqv_opciones(rec["_id"], relaciones, {k: v for k, v in mapa.items() if k not in pedidos})
        usados = {str(g.get(fr["eqv_mio_id"]) or "") for g in guardadas.values()}
        items = []
        for p in pedidos.values():
            g = guardadas.get(p["id"])
            sugerido = None
            if not g:
                sirven = [(parecido(p["nombre"], o), i)
                          for i, o in opciones.items() if i not in usados and i != p["id"] and self._eqv_compatible(p, o)]
                puntos, i = max(sirven, default=(0, None))
                if puntos >= SUGIERE:
                    sugerido = {"id": i, "nombre": opciones[i]["nombre"], "similitud": round(puntos * 100)}
            # Una relación dentro de esta cuenta ya pide con mi catálogo: no hay qué elegir.
            directo = opciones.get(p["id"], {}).get("origen") == "Mi catálogo"
            items.append({"requerimiento": p, "sugerido": None if directo else sugerido, "directo": directo,
                          "mio": {"id": str(g[fr["eqv_mio_id"]]), "nombre": g.get(fr["eqv_mio"]) or ""} if g else None})
        items.sort(key=lambda x: (NIVELES.index(x["requerimiento"]["nivel"]), x["requerimiento"]["nombre"].lower()))
        return {"relacion_id": str(rec["_id"]), "cliente": a.get(fr["cliente"]) or "", "items": items,
                "opciones": sorted(opciones.values(), key=lambda o: o["nombre"].lower()),
                "mapeados": sum(1 for x in items if x["mio"] or x["directo"]), "total": len(items)}

    def save_equivalencias(self, relacion_id, filas):
        """filas = [{requerimiento_id, mio_id}] (lista completa). Comparte lo que ahora sí
        cubre a este cliente y le vuelve a mandar lo que cambió de requerimiento."""
        rec, a = self._eqv_relacion(relacion_id)
        if not isinstance(filas, list):
            self._eqv_error("filas debe ser una lista.")
        fr = self.ctr_f["relaciones_entre_empresas"]
        contratista_id = str(a.get(fr["contratista_id"]))
        pedidos = self._eqv_pedidos(rec["_id"])
        relaciones = self._eqv_relaciones(contratista_id)
        antes = self._eqv_mapa(relaciones)
        otras = self._eqv_mapa([r for r in relaciones if str(r["_id"]) != str(rec["_id"])])
        opciones = self._eqv_opciones(rec["_id"], relaciones, otras)
        nuevas = {}
        for x in filas:
            rid, mio = (str((x if isinstance(x, dict) else {}).get(k) or "") for k in ("requerimiento_id", "mio_id"))
            if not rid or not mio:
                continue
            p, o = pedidos.get(rid), opciones.get(mio)
            if not p:
                self._eqv_error("Ese cliente ya no pide uno de los requerimientos. Actualiza la pantalla.", 409)
            if not o or mio == rid:
                self._eqv_error(f"El requerimiento elegido para {p['nombre']} no existe o está inactivo.", 404)
            if not self._eqv_compatible(p, o):
                self._eqv_error(f"{o['nombre']} no cubre {p['nombre']}: debe ser del mismo nivel y periodo.")
            nuevas[rid] = o
        mapa = {**otras, **{rid: o["id"] for rid, o in nuevas.items()}}
        # Un documento le llega a cada cliente con un solo requerimiento. Lo elegido aquí
        # puede juntar dos de otro cliente, así que se revisan todos.
        for r in relaciones:
            otro = "" if str(r["_id"]) == str(rec["_id"]) else f" de {r['answers'].get(fr['cliente']) or 'otro cliente'}"
            por_canon = {}
            for p in (pedidos if not otro else self._eqv_pedidos(r["_id"])).values():
                canon = self._eqv_canon(p["id"], mapa)
                if canon == p["id"] and p["id"] in mapa:
                    self._eqv_error(f"{p['nombre']}{otro} queda equivalente a sí mismo por lo que elegiste en otro cliente.")
                if canon in por_canon:
                    self._eqv_error(f"{por_canon[canon]} y {p['nombre']}{otro} no pueden cubrirse con el mismo requerimiento.")
                por_canon[canon] = p["nombre"]
        a = dict(a)
        a[fr["equivalencias"]] = [{fr["eqv_requerimiento_id"]: rid, fr["eqv_requerimiento"]: pedidos[rid]["nombre"],
                                   fr["eqv_mio_id"]: o["id"], fr["eqv_mio"]: o["nombre"]} for rid, o in nuevas.items()]
        self._ctr_patch(self.RELACIONES_FORM, str(rec["_id"]), a, "save_equivalencias")
        self._eqv_repartir(contratista_id, relaciones, antes, mapa)
        return self.get_equivalencias(str(rec["_id"]))

    def _eqv_repartir(self, contratista_id, relaciones, antes, ahora):
        """Aplica el cambio de equivalencias a mis documentos. Unir dos requerimientos
        puede cubrir también a otro cliente, así que se revisan todos."""
        f, fr = self.ctr_f["documentos_de_cumplimiento"], self.ctr_f["relaciones_entre_empresas"]
        rels = [(str(r["_id"]), str(r["answers"].get(fr["cliente_id"])), r["answers"].get(fr["cliente"]) or "",
                 self._eqv_pedidos(r["_id"]), self._sync_sujetos_en_contrato(str(r["_id"]))) for r in relaciones]
        mandar = {}
        for d in self._eqv_mis_documentos(contratista_id):
            a, cambio = dict(d.get("answers") or {}), False
            compartido = {str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}
            for rid, cliente_id, cliente, pedidos, en_contrato in rels:
                x, y = (self._eqv_para(a, pedidos, m) for m in (antes, ahora))
                if (x or {}).get("id") == (y or {}).get("id"):
                    continue
                # El que ya no cubre nada se queda compartido: allá sale sin requerimiento suyo.
                if cliente_id in compartido or (y and en_contrato(a) and cliente_id not in self._eqv_excluidos(a)):
                    self._eqv_compartir_en(a, cliente_id, cliente)
                    mandar.setdefault(rid, []).append(str(d["_id"]))
                    cambio = True
            if cambio:
                self._eqv_guardar_documento(str(d["_id"]), a, "save_equivalencias")
        if mandar:
            self.sync_mandar_documentos(mandar)
            self._doc_recalcular(contratista_id, {c for rid, c, *_ in rels if rid in mandar and not self.sync_conexion(rid, "Contratista")})

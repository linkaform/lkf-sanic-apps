# -*- coding: utf-8 -*-
"""Documentos de cumplimiento de Contratistas (ME-06-B).

Spec: clave10-sdk/specs/contratos/contratos-001-modelo-de-datos.md (forma
Documentos de cumplimiento). Contrato con el front: Documento / DocumentoInput /
RevisionDocumento en clave10/src/types/contratistas/contratos.ts.

- Con E = empresa activa: E ve sus propios documentos (dueño) y los que le
  compartieron (E está en compartido_con, como cliente).
- Solo el dueño sube y reemplaza; solo un cliente de compartido_con aprueba o
  rechaza (rechazar exige motivo) y cada cliente decide lo suyo.
- Reemplazar agrega una versión y regresa todas las aprobaciones a Pendiente;
  "conservar ambos" es otra alta normal.
- Estatus: Rechazado si algún cliente rechazó; Aceptado si todos aprobaron;
  si no, Por revisar. Vencido gana sobre Aceptado con vigencia_fin < hoy.
- Sin compartido_con explícito se comparte con todos los clientes activos de E.
- MX-02: todo cliente de compartido_con debe aprobar (una fila en aprobaciones
  por cliente). Cualquiera que vea el documento ve todas las decisiones, el
  resumen "N de M" y, si es cliente, su propia decisión (mi_decision). El
  dueño cambia compartido_con con update_compartido_documento: cliente nuevo
  entra Pendiente, el que sale pierde su decisión.
- ME-07-B: el dueño elimina un documento solo si ningún cliente lo aprobó.
- Cada alta, reemplazo y revisión recalcula el cumplimiento (motor ME-15) de
  las relaciones afectadas.
"""
import re
from contextlib import nullcontext
from datetime import datetime, timedelta

import pytz
import simplejson
from dateutil.relativedelta import relativedelta

from .contratistas_contratos import _fecha, _int, label, opt

AMBITOS = ["Empresa", "Persona", "Equipo"]
ESTATUS_DOC = ["Por revisar", "Aceptado", "Rechazado", "Vencido"]
DECISIONES = ["Pendiente", "Aprobado", "Rechazado"]
# Lo último que aprobó ese cliente, mientras la versión nueva no se aprueba (_doc_previa).
PREVIA = ("aprobacion_previa_version", "aprobacion_previa_vence")
# Para qué se aprobó: si algo de esto cambia, la aprobación ya no vale.
DESTINO = ("requerimiento_id", "dueno_tipo", "dueno_empleado_id", "dueno_equipo_id", "periodo_clave")
ORIGENES = ["Carga", "Carga masiva", "Sesión"]
# En `compartido_con_requerimiento_id`: el cliente lo tiene, pero no cubre nada que él pida.
SIN_REQUERIMIENTO = "ninguno"
MAX_COMENTARIO = 2000
# 2612-1867: rango del umbral con que la IA aprueba sola (configuración de la cuenta).
UMBRAL_IA_MIN, UMBRAL_IA_MAX = 70, 95
UMBRAL_IA_PRUEBA = 85  # probar la configuración con la IA apagada


# Criterio del requerimiento que habla de fechas ("Está vigente a la fecha de carga").
CRITERIO_VIGENCIA = re.compile(r"\b(vigen|venc|venz|caduc|expir)", re.IGNORECASE)


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def fecha_subida(valor, ahora):
    """La fecha de una versión, o None si no se entiende o es futura: la pone la cuenta
    del contratista y decide qué documento va primero. Con un día de margen: va en la hora
    de quien subió, y quien la lee puede estar en otra zona."""
    formato = "%Y-%m-%d %H:%M:%S"
    try:
        fecha = datetime.strptime(str(valor or ""), formato)
    except ValueError:
        return None
    return fecha.strftime(formato) if fecha <= datetime.strptime(ahora, formato) + timedelta(days=1) else None


def vence_por_emision(fecha, vigencia):
    """Emisión (date) + la vigencia del requerimiento ({n, unidad}), en ISO; "" si no se puede calcular."""
    vigencia = vigencia or {}
    unidad = {"días": "days", "meses": "months", "años": "years"}.get(vigencia.get("unidad"))
    if not (fecha and unidad and vigencia.get("n")):
        return ""
    return (fecha + relativedelta(**{unidad: _int(vigencia["n"], 0)})).isoformat()


def trae_vencimiento(lectura):
    """¿El archivo dice cuándo vence?, aunque no se haya entendido la fecha."""
    campos = lectura.get("campos") if isinstance(lectura.get("campos"), dict) else {}
    return bool(campos.get("vigencia_fin") or lectura.get("trae_vencimiento"))


def doc_auto_decision(lectura, umbral, hoy, vigencia_fin=None, requerimiento_id=None, propietario_id=None,
                      evaluar_dueno=True, en_ceros=False, calculada="", vence=False):
    """Qué decide la IA con su lectura: (decision, motivo).

    `lectura` es la que hace la cuenta del cliente (nunca la que manda el
    contratista). Sin umbral no decide nada (None, ""). Rechaza solo cuando
    está segura (confianza >= umbral): ilegible, otro requerimiento, otro
    dueño, vencido o un criterio del requerimiento que no se cumple (salvo el de
    vigencia si por la fecha leída sigue vigente). Lo dudoso
    (confianza baja, requerimiento o dueño sin reconocer, alertas de RFC o
    registro patronal, criterio sin respuesta, algo del prompt del cliente que
    no se cumple o no se pudo confirmar, `vigencia_fin` o `en_ceros` capturados que no salen en el
    archivo) queda Pendiente con su motivo, para el revisor. Sin evaluar_dueno (prueba de la
    configuración) no revisa de quién es ni lo capturado. `calculada`: el vencimiento
    según la emisión, para el archivo que no lo trae (un acuse). `vence`: el
    requerimiento pide vigencia; sin una fecha que la confirme queda Pendiente. `hoy` y `vigencia_fin` en ISO (YYYY-MM-DD)."""
    if not umbral or not isinstance(lectura, dict):
        return None, ""
    if not lectura.get("legible"):
        return "Rechazado", "No se pudo leer el documento. Sube un archivo más nítido y completo."
    if _num(lectura.get("confianza")) < umbral:
        return "Pendiente", f"Confianza de la lectura menor al {umbral:g} % configurado."
    mapeo = lectura.get("mapeo") if isinstance(lectura.get("mapeo"), dict) else {}
    if not mapeo.get("id"):
        return "Pendiente", "No se reconoció qué requerimiento cumple el documento."
    if not requerimiento_id or str(mapeo["id"]) != str(requerimiento_id):
        if _num(mapeo.get("confianza")) < umbral or lectura.get("esperado_en_lista") is False:
            return "Pendiente", "El documento parece ser de otro requerimiento, sin certeza."
        return "Rechazado", "El documento no corresponde al requerimiento que se pide."
    dueno = lectura.get("propietario") if isinstance(lectura.get("propietario"), dict) else {}
    if evaluar_dueno and not dueno.get("id"):
        return "Pendiente", "No se reconoció a quién pertenece el documento."
    if evaluar_dueno and (not propietario_id or str(dueno["id"]) != str(propietario_id)):
        if _num(dueno.get("confianza")) < umbral:
            return "Pendiente", "El documento parece ser de otra persona o empresa, sin certeza."
        return "Rechazado", "El documento es de otra persona o empresa."
    # Primero la que leyó la IA: la del contratista es captura suya.
    campos = lectura.get("campos") if isinstance(lectura.get("campos"), dict) else {}
    leida, capturada = str(campos.get("vigencia_fin") or "")[:10], str(vigencia_fin or "")[:10]
    # Si por su emisión sigue vigente, la registrada está en duda: no alcanza para rechazar.
    vfin = leida or ("" if calculada and calculada >= hoy else capturada)
    if vfin and vfin < hoy:
        return "Rechazado", f"El documento venció el {vfin}."
    criterios = [c for c in lectura.get("criterios") or [] if isinstance(c, dict)]
    no_cumple = [c for c in criterios if c.get("cumple") is False]
    # La IA a veces da por vencido uno que, por la fecha que ella misma leyó, sigue vigente.
    vence_el = leida or calculada
    contradice = [c for c in no_cumple if vence_el and vence_el >= hoy and CRITERIO_VIGENCIA.search(str(c.get("texto") or ""))]
    no_cumple = [c for c in no_cumple if c not in contradice]
    if no_cumple:
        return "Rechazado", " ".join(f"No cumple: {c.get('texto') or 'criterio'}"
                                     + (f" ({c['motivo']})." if c.get("motivo") else ".") for c in no_cumple)
    dudas = [f"La IA dice que no cumple: {c['texto']}" + (f" ({c['motivo']})" if c.get("motivo") else "")
             + f", pero el archivo vence el {vence_el}." for c in contradice]
    # Cuenta la registrada: aprobar sin comparar dejaría entrar con una vigencia inventada.
    sin_confirmar = not (leida or calculada) and (vence or lectura.get("trae_vencimiento"))
    if evaluar_dueno and sin_confirmar and not capturada:
        dudas.append("No se registró cuándo vence y no se lee en el archivo"
                     + (", pero el requerimiento pide vigencia." if vence else ", aunque parece traerlo."))
    elif evaluar_dueno and (leida or calculada) != capturada:
        del_archivo = leida or (f"{calculada}, según su emisión y la vigencia del requerimiento" if calculada else "no se lee")
        dudas.append(f"La vigencia registrada ({capturada or 'ninguna'}) no coincide con la del archivo "
                     f"({del_archivo}).")
    if evaluar_dueno and en_ceros and not campos.get("en_ceros"):
        dudas.append("Se capturó en ceros y el archivo no lo dice.")
    errores = [x for x in lectura.get("alertas") or [] if isinstance(x, dict) and x.get("nivel") == "error"]
    if errores:
        return "Pendiente", " ".join([*(f"{x.get('titulo') or 'Alerta'}." for x in errores), *dudas])
    sin_respuesta = [c for c in criterios if c.get("cumple") is None]
    if sin_respuesta:
        dudas.append("No se pudo confirmar: " + "; ".join(c.get("texto") or "criterio" for c in sin_respuesta) + ".")
    # El prompt del cliente nunca rechaza solo: es texto libre y se puede malinterpretar.
    indicaciones = lectura.get("indicaciones") if isinstance(lectura.get("indicaciones"), dict) else {}
    if indicaciones.get("cumple") is False:
        dudas.append(f"Indicaciones del cliente: {indicaciones.get('motivo') or 'no se cumplen'}".rstrip(".") + ".")
    elif indicaciones.get("exige") and indicaciones.get("cumple") is None:
        dudas.append("No se pudieron confirmar las indicaciones del cliente"
                     + (f": {indicaciones['motivo']}" if indicaciones.get("motivo") else "").rstrip(".") + ".")
    if dudas:
        return "Pendiente", " ".join(dudas)
    return "Aprobado", ""


class DocumentosMixin:
    """Se mezcla en Accesos junto con ContratosMixin y CumplimientoMixin."""

    def _doc_error(self, msg, status=400):
        return self.LKFException({"title": "Documentos", "msg": msg, "status_code": status})

    def _doc_requiere_forma(self):
        if not self.DOCUMENTOS_FORM:
            self._doc_error("La forma Documentos de cumplimiento no está instalada en esta cuenta.", 409)

    def _doc_ahora(self):
        tz = (self.user or {}).get("timezone") or "America/Mexico_City"
        try:
            return datetime.now(pytz.timezone(tz)).strftime("%Y-%m-%d %H:%M:%S")
        except pytz.UnknownTimeZoneError:
            return datetime.now(pytz.timezone("America/Mexico_City")).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _doc_file(archivo):
        if not isinstance(archivo, dict) or not str(archivo.get("file_url") or "").startswith("http"):
            return None
        return [{"file_name": archivo.get("name") or archivo["file_url"].rsplit("/", 1)[-1],
                 "file_url": archivo["file_url"]}]

    # ------------------------------------------------------ umbral de la IA

    def get_umbral_ia(self):
        """Umbral (70-95) con que la IA aprueba sola los documentos de
        contratistas en esta cuenta; None = apagado. Vive en la empresa propia."""
        propia = self.ctr_empresa_propia() if getattr(self, "EMPRESAS_FORM", None) else None
        campo = self.ctr_f["empresas"].get("ia_umbral_aprobacion")
        if not propia or not campo:
            return {"umbral": None}
        try:
            umbral = int((propia.get("answers") or {}).get(campo))
        except (TypeError, ValueError):
            umbral = None
        return {"umbral": umbral if umbral and UMBRAL_IA_MIN <= umbral <= UMBRAL_IA_MAX else None}

    def set_umbral_ia(self, umbral):
        """Guarda el umbral en la empresa propia (None o vacío = apagado)."""
        if umbral in (None, "", "null"):
            umbral = None
        else:
            try:
                umbral = int(umbral)
            except (TypeError, ValueError):
                self._doc_error("El umbral debe ser un número.")
            if not UMBRAL_IA_MIN <= umbral <= UMBRAL_IA_MAX:
                self._doc_error(f"El umbral debe estar entre {UMBRAL_IA_MIN} y {UMBRAL_IA_MAX} %.")
        propia = self.ctr_empresa_propia() if getattr(self, "EMPRESAS_FORM", None) else None
        if not propia:
            self._doc_error("La cuenta no tiene su empresa propia dada de alta en Contratistas.", 409)
        if self.ctr_empresa_activa_id() != str(propia["_id"]):
            self._doc_error("Solo la empresa de la cuenta puede cambiar la aprobación automática.", 403)
        campo = self.ctr_f["empresas"]["ia_umbral_aprobacion"]
        a = dict(propia.get("answers") or {})
        if umbral is None:
            a.pop(campo, None)
        else:
            a[campo] = umbral
        self._ctr_patch(self.EMPRESAS_FORM, str(propia["_id"]), a, "set_umbral_ia")
        return {"umbral": umbral}

    def _doc_decidio(self, version, quien):
        """Marca quién decidió primero esa versión y cuándo. No cambia si después la
        corrige otro: es lo que se cuenta por mes (get_contadores_ia)."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        if version.get(f["version_decidio"]):
            return version
        return {**version, f["version_decidio"]: quien, f["version_decidio_fecha"]: self._doc_ahora()}

    def get_contadores_ia(self, meses=12):
        """Documentos de contratistas decididos por mes, con y sin IA, del más reciente al
        más viejo. Cada versión cuenta una vez, en el mes de su primera decisión."""
        self._req_solo_mi_cuenta()
        self._doc_requiere_forma()
        f = self.ctr_f["documentos_de_cumplimiento"]
        mia = str(self.ctr_empresa_propia()["_id"])
        hoy = self._ctr_hoy()
        claves = [f"{(n := hoy.year * 12 + hoy.month - 1 - i) // 12}-{n % 12 + 1:02d}" for i in range(max(1, min(int(meses or 12), 24)))]
        cuenta = {c: {"mes": c, "con_ia": 0, "sin_ia": 0} for c in claves}
        for r in self._ctr_find(self.DOCUMENTOS_FORM, {f"answers.{f['compartido_con']}.{f['compartido_con_id']}": mia}):
            a = r.get("answers") or {}
            versiones = a.get(f["versiones"]) or [{}]
            decisiones = [(v.get(f["version_decidio"]), v.get(f["version_decidio_fecha"])) for v in versiones]
            if not decisiones[-1][0]:
                # Decidido antes de que se guardara la marca: sale de la aprobación vigente.
                x = next((x for x in a.get(f["aprobaciones"]) or [] if str(x.get(f["aprobacion_cliente_id"]) or "") == mia), {})
                revisor = str(x.get(f["aprobacion_revisor"]) or "")
                # La constancia de una sesión nace aceptada: nadie la revisó.
                if revisor != "Sesión" and label(DECISIONES, x.get(f["aprobacion_decision"])) in ("Aprobado", "Rechazado"):
                    ia = revisor.startswith("IA (")
                    decisiones[-1] = ("IA" if ia else "Persona", x.get(f["aprobacion_fecha"]))
            for quien, fecha in decisiones:
                mes = cuenta.get(str(fecha or "")[:7])
                if quien and mes:
                    mes["con_ia" if quien == "IA" else "sin_ia"] += 1
        return {"meses": [{**m, "total": m["con_ia"] + m["sin_ia"]} for m in cuenta.values()]}

    def probar_revision_ia(self, archivo, criterios=None, prompt_ia=None, requerimiento_id=None, nombre=None,
                           ambito=None):
        """Qué contestaría y decidiría la IA con esta configuración, aunque no se
        haya guardado ni exista el requerimiento. No crea ni cambia registros."""
        self._req_solo_mi_cuenta()
        f = self.ctr_f["requerimientos_de_cumplimiento"]
        if requerimiento_id:
            req = self.get_requerimiento(requerimiento_id)
            nombre, ambito = nombre or req["nombre"], ambito or req["ambito"]
        nombre = " ".join(str(nombre or "").split())
        if not nombre:
            self._doc_error("Escribe el nombre del requerimiento antes de probar.")
        analisis = self.analizar_documento(archivo, requerimiento_id, config={
            "nombre": nombre, "ambito": ambito or "Empresa", "prompt_ia": self._req_prompt_in(prompt_ia),
            "criterios": [c[f["criterio"]] for c in self._req_criterios_in(criterios)]})
        guardado = self.get_umbral_ia()["umbral"]
        umbral = guardado or UMBRAL_IA_PRUEBA
        decision, motivo = doc_auto_decision(analisis, umbral, self._ctr_hoy().isoformat(), None,
                                             requerimiento_id or "nuevo", evaluar_dueno=False)
        return {"analisis": analisis, "decision": decision, "motivo": motivo, "umbral": umbral,
                "umbral_guardado": bool(guardado)}

    def aprobar_documento_ia(self, documento_id, candado=None):
        """Cuenta del cliente: relee el documento con la IA y guarda su decisión
        (doc_auto_decision) a nombre de "IA (N %)": Aprobado, Rechazado con
        motivo, o Pendiente con el motivo para el revisor. La lectura que mandó
        el contratista no cuenta (la podría editar). Regresa la decisión
        guardada o None.

        La lectura tarda (10-60 s) y corre sin `candado`; para guardar se
        vuelve a leer el registro dentro del candado y solo se aprueba si
        sigue Pendiente con el mismo archivo, vigencia y versiones (una
        revisión manual o lo que llegue mientras mandan)."""
        umbral = self.get_umbral_ia()["umbral"]
        propia = self.ctr_empresa_propia() if umbral else None
        if not propia or not getattr(self, "ai", None):
            return None
        f = self.ctr_f["documentos_de_cumplimiento"]
        cliente_id = str(propia["_id"])

        def leer():
            rec = self._ctr_get(self.DOCUMENTOS_FORM, str(documento_id))
            a = dict((rec or {}).get("answers") or {})
            mia = next((x for x in a.get(f["aprobaciones"]) or []
                        if str(x.get(f["aprobacion_cliente_id"]) or "") == cliente_id), None)
            pendiente = bool(mia) and mia.get(f["aprobacion_decision"]) == opt("Pendiente")
            archivo = self._ctr_archivo(a.get(f["archivo"]))
            firma = ((archivo or {}).get("file_url"),
                     [self._doc_url(v.get(f["version_archivo"])) for v in a.get(f["versiones"]) or []],
                     *(a.get(f[k]) for k in (*DESTINO, "vigencia_inicio", "vigencia_fin", "en_ceros")))
            return a, mia, pendiente, archivo, firma

        a, mia, pendiente, archivo, firma = leer()
        req_id = str(a.get(f["requerimiento_id"]) or "")
        empresa_id = str(a.get(f["dueno_empresa_id"]) or "")
        if not pendiente or not req_id or not archivo or not empresa_id:
            return None
        # Dueño esperado: el empleado (Persona) o la empresa contratista.
        dueno_id = str(a.get(f["dueno_empleado_id"]) or "") or empresa_id
        lectura = self.analizar_documento(archivo, req_id, dueno_id if dueno_id != empresa_id else None,
                                          empresa_id=empresa_id)
        campos, vigencia, calculada = lectura.get("campos") or {}, None, ""
        if not campos.get("vigencia_fin"):
            req = self._ctr_get(self.REQUERIMIENTOS_FORM, req_id)
            vigencia = self.req_out(req)["vigencia"] if req else None  # None = permanente
            if not lectura.get("trae_vencimiento"):
                # Un acuse solo trae su emisión: vence según el requerimiento de esta cuenta (subir_acuse).
                calculada = vence_por_emision(_fecha(campos.get("vigencia_inicio")), vigencia)
        decision, motivo = doc_auto_decision(lectura, umbral, self._ctr_hoy().isoformat(), a.get(f["vigencia_fin"]),
                                             req_id, dueno_id, en_ceros=a.get(f["en_ceros"]) == opt("Sí"),
                                             calculada=calculada, vence=bool(vigencia))
        if not decision:
            return None

        with candado or nullcontext():
            a, mia, pendiente, _, firma_ahora = leer()
            if not pendiente or firma_ahora != firma:
                return None
            confianza = round(_num(lectura.get("confianza")))
            # Pendiente también se guarda: el revisor ve por qué la IA no decidió.
            nueva = {**mia, f["aprobacion_decision"]: opt(decision),
                     f["aprobacion_revisor"]: f"IA ({confianza} %)", f["aprobacion_fecha"]: self._doc_ahora()}
            for k in ("aprobacion_motivo", *(PREVIA if decision == "Aprobado" else ())):
                nueva.pop(f[k], None)
            if motivo:
                nueva[f["aprobacion_motivo"]] = motivo
            a[f["aprobaciones"]] = [nueva if x is mia else x for x in a.get(f["aprobaciones"]) or []]
            estatus = self._doc_estatus(a)
            a[f["estatus"]] = opt(estatus)
            versiones = list(a.get(f["versiones"]) or [])
            if versiones:
                # Igual que review_documento: el rechazo deja su motivo en la versión.
                ultima = {**versiones[-1], f["version_estatus"]: opt(estatus)}
                if decision == "Rechazado":
                    ultima[f["version_motivo_rechazo"]] = motivo
                elif decision == "Aprobado":
                    ultima.pop(f["version_motivo_rechazo"], None)
                if decision != "Pendiente":
                    ultima = self._doc_decidio(ultima, "IA")
                a[f["versiones"]] = versiones[:-1] + [ultima]
            self._ctr_patch(self.DOCUMENTOS_FORM, str(documento_id), a, "aprobar_documento_ia")
        if decision != "Pendiente":
            self._doc_decidido(str(documento_id), empresa_id, cliente_id)
        return decision

    def _doc_estatus(self, a):
        f = self.ctr_f["documentos_de_cumplimiento"]
        decisiones = [label(DECISIONES, x.get(f["aprobacion_decision"])) for x in a.get(f["aprobaciones"]) or []]
        if "Rechazado" in decisiones:
            return "Rechazado"
        if decisiones and all(d == "Aprobado" for d in decisiones):
            fin = a.get(f["vigencia_fin"])
            if fin and str(fin)[:10] < self._ctr_hoy().isoformat():
                return "Vencido"
            return "Aceptado"
        return "Por revisar"

    def _doc_comentarios_para(self, a, empresa_id):
        """El hilo que ve esa empresa: el dueño ve todo; un cliente no ve lo que escribió otro."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        todos = a.get(f["comentarios"]) or []
        if not empresa_id or empresa_id == str(a.get(f["dueno_empresa_id"]) or ""):
            return todos
        return [c for c in todos if empresa_id in str(c.get(f["comentario_cliente_id"]) or empresa_id).split(",")]

    def _doc_sellar_comentarios(self, a, quedan):
        """Antes de cambiar con quién se comparte (`quedan`: la lista completa): los comentarios
        viejos no dicen de quién son, así que se quedan solo con los clientes que ya los veían."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        previos = [str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []]
        if set(quedan) != set(previos):
            quienes = ",".join(previos) or str(a.get(f["dueno_empresa_id"]) or "")  # nadie lo veía: solo el dueño
            a[f["comentarios"]] = [c if c.get(f["comentario_cliente_id"]) else {**c, f["comentario_cliente_id"]: quienes}
                                   for c in a.get(f["comentarios"]) or []]

    def _doc_contratos_con(self, contratista_id, cliente_id):
        """Ids de los contratos entre esas dos empresas."""
        fc = self.ctr_f["contratos_de_servicio"]
        return {str(c["_id"]) for c in self._ctr_find(self.CONTRATOS_FORM, {
            f"answers.{fc['contratista_id']}": str(contratista_id or ""), f"answers.{fc['cliente_id']}": str(cliente_id or "")})}

    def _doc_vista_cliente(self, a, cliente_id, contratos=None):
        """Las respuestas como las ve ese cliente: con el requerimiento que él pide y sin
        nada de los demás (con quién más se compartió, qué decidieron o comentaron, sus contratos)."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = dict(a or {})
        # También cuentan los clientes a los que ya se les quitó: su decisión sigue en las versiones.
        otros = (self._eqv_excluidos(a) | {str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}
                 ) - {cliente_id}
        suyos = []
        for c in self._doc_comentarios_para(a, cliente_id):
            de_todos = {k: v for k, v in c.items() if k != f["comentario_cliente_id"]}
            suyos.append({**de_todos, f["comentario_cliente_id"]: cliente_id} if c.get(f["comentario_cliente_id"]) else de_todos)
        a[f["comentarios"]] = suyos
        for grupo, campo in (("compartido_con", "compartido_con_id"), ("aprobaciones", "aprobacion_cliente_id")):
            a[f[grupo]] = [x for x in a.get(f[grupo]) or [] if str(x.get(f[campo]) or "") == cliente_id]
        if a.get(f["contratos"]):
            contratos = self._doc_contratos_con(a.get(f["dueno_empresa_id"]), cliente_id) if contratos is None else contratos
            a[f["contratos"]] = [x for x in a[f["contratos"]] if str(x.get(f["contratos_id"]) or "") in contratos]
        a.pop(f["no_compartir_con"], None)
        a[f["estatus"]] = opt(self._doc_estatus(a))
        if otros:
            # El estatus y el motivo de cada versión pueden ser la decisión de otro cliente.
            ajenos = [f[k] for k in ("version_estatus", "version_motivo_rechazo", "version_decidio", "version_decidio_fecha")]
            a[f["versiones"]] = [{k: v for k, v in x.items() if k not in ajenos} for x in a.get(f["versiones"]) or []]
            mia = next(iter(a[f["aprobaciones"]]), {})
            if a[f["versiones"]]:
                a[f["versiones"]][-1][f["version_estatus"]] = a[f["estatus"]]
                if label(DECISIONES, mia.get(f["aprobacion_decision"])) == "Rechazado" and mia.get(f["aprobacion_motivo"]):
                    a[f["versiones"]][-1][f["version_motivo_rechazo"]] = mia[f["aprobacion_motivo"]]
        suyo = next(iter(a[f["compartido_con"]]), {})
        if suyo.get(f["compartido_con_requerimiento_id"]) == SIN_REQUERIMIENTO:
            a.pop(f["requerimiento_id"], None)
            a.pop(f["requerimiento"], None)
        elif suyo.get(f["compartido_con_requerimiento_id"]):
            a[f["requerimiento_id"]] = suyo[f["compartido_con_requerimiento_id"]]
            a[f["requerimiento"]] = suyo.get(f["compartido_con_requerimiento"]) or ""
        return a

    # -------------------------------------------------------------- salida

    def doc_out(self, rec, mi_empresa=None):
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = rec.get("answers") or {}
        if mi_empresa and mi_empresa != str(a.get(f["dueno_empresa_id"]) or ""):
            a = self._doc_vista_cliente(a, mi_empresa)

        def ref(k_id, k):
            return {"id": str(a.get(f[k_id])), "nombre": a.get(f[k]) or ""} if a.get(f[k_id]) else None

        def reflist(g, k_id, k_n):
            return [{"id": str(x.get(f[k_id]) or ""), "nombre": x.get(f[k_n]) or ""} for x in a.get(f[g]) or []]

        dueno = {"tipo": label(AMBITOS, a.get(f["dueno_tipo"])) or "Empresa",
                 "empresa": ref("dueno_empresa_id", "dueno_empresa") or {"id": "", "nombre": ""}}
        if ref("dueno_empleado_id", "dueno_empleado"):
            dueno["empleado"] = ref("dueno_empleado_id", "dueno_empleado")
        if ref("dueno_equipo_id", "dueno_equipo"):
            dueno["equipo"] = ref("dueno_equipo_id", "dueno_equipo")
        try:
            lectura = simplejson.loads(a[f["lectura_ia"]]) if a.get(f["lectura_ia"]) else None
        except (ValueError, TypeError):
            lectura = None
        def revision(x):
            # Pendiente: es la nota de la IA para el revisor y puede citar el prompt del cliente.
            ajeno = str(x.get(f["aprobacion_cliente_id"]) or "") != str(mi_empresa or "")
            if ajeno and (label(DECISIONES, x.get(f["aprobacion_decision"])) or "Pendiente") == "Pendiente":
                return {}
            return {k: x[f[f"aprobacion_{k}"]] for k in ("revisor", "fecha", "motivo") if x.get(f[f"aprobacion_{k}"])}

        out = {
            "id": str(rec["_id"]),
            "folio": a.get(f["folio"]) or "",
            "nombre": a.get(f["nombre"]) or "",
            "categoria": a.get(f["categoria"]) or None,
            "requerimiento": ref("requerimiento_id", "requerimiento"),
            "dueno": dueno,
            "en_ceros": a.get(f["en_ceros"]) == opt("Sí"),
            "vigencia_inicio": a.get(f["vigencia_inicio"]) or None,
            "vigencia_fin": a.get(f["vigencia_fin"]) or None,
            "archivo": self._ctr_archivo(a.get(f["archivo"])) or {"name": "", "file_url": ""},
            # Se calcula al leer: Vencido depende de la fecha de hoy.
            "estatus": self._doc_estatus(a),
            "compartido_con": reflist("compartido_con", "compartido_con_id", "compartido_con_nombre"),
            "contratos": reflist("contratos", "contratos_id", "contratos_nombre"),
            "origen": label(ORIGENES, a.get(f["origen"])) or "Carga",
            "versiones": [{
                "numero": _int(v.get(f["version_numero"]), i + 1),
                "archivo": self._ctr_archivo(v.get(f["version_archivo"])) or {"name": "", "file_url": ""},
                "estatus": label(ESTATUS_DOC, v.get(f["version_estatus"])) or "Por revisar",
                "subido_por": v.get(f["version_subido_por"]) or "",
                "fecha": v.get(f["version_fecha"]) or "",
                **({"motivo_rechazo": v[f["version_motivo_rechazo"]]} if v.get(f["version_motivo_rechazo"]) else {}),
            } for i, v in enumerate(a.get(f["versiones"]) or [])],
            "comentarios": [{"autor": c.get(f["comentario_autor"]) or "", "fecha": c.get(f["comentario_fecha"]) or "",
                             "texto": c.get(f["comentario_texto"]) or ""} for c in a.get(f["comentarios"]) or []],
            "aprobaciones": [{
                "cliente": {"id": str(x.get(f["aprobacion_cliente_id"]) or ""), "nombre": x.get(f["aprobacion_cliente"]) or ""},
                "decision": label(DECISIONES, x.get(f["aprobacion_decision"])) or "Pendiente",
                **revision(x),
                # La versión que ese cliente ya había aprobado y sigue contando.
                **({"previa": {"version": _int(x[f["aprobacion_previa_version"]]),
                               "vigencia_fin": x.get(f["aprobacion_previa_vence"]) or None}}
                   if x.get(f["aprobacion_previa_version"]) else {}),
            } for x in a.get(f["aprobaciones"]) or []],
        }
        decs = [x["decision"] for x in out["aprobaciones"]]
        out["resumen_aprobacion"] = {"aprobados": decs.count("Aprobado"), "rechazados": decs.count("Rechazado"),
                                     "pendientes": decs.count("Pendiente"), "total": len(decs)}
        if mi_empresa:
            mia = [x for x in out["aprobaciones"] if x["cliente"]["id"] == mi_empresa]
            if mia:
                out["mi_decision"] = mia[0]["decision"]
                # Con revisor y motivo: el front marca lo que decidió la IA ("IA (N %)").
                out["mi_aprobacion"] = {k: v for k, v in mia[0].items() if k != "cliente"}
        if a.get(f["periodo_clave"]):
            out["periodo"] = {"clave": a[f["periodo_clave"]], "inicio": a.get(f["periodo_inicio"]) or "",
                              "fin": a.get(f["periodo_fin"]) or ""}
        if lectura is not None:
            out["lectura_ia"] = lectura
        return {k: v for k, v in out.items() if v is not None or k in ("requerimiento", "vigencia_fin")}

    # ---------------------------------------------------------- visibilidad

    def _doc_visible(self, documento_id, mi_empresa):
        f = self.ctr_f["documentos_de_cumplimiento"]
        rec = self._ctr_get(self.DOCUMENTOS_FORM, documento_id) if documento_id else None
        if not rec:
            self._doc_error("El documento no existe.", 404)
        if not self._doc_puede_ver(rec.get("answers") or {}, mi_empresa):
            self._doc_error("No tienes acceso a este documento.", 403)
        return rec

    def _doc_puede_ver(self, a, mi_empresa):
        """El dueño, o un cliente con quien se compartió."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        return mi_empresa in {str(a.get(f["dueno_empresa_id"]) or "")} | {
            str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}

    def _doc_nombre_requerimiento(self, req_id, mi_empresa):
        """Nombre del requerimiento, o None si no existe. Primero el catálogo de la
        cuenta; si no, el de una fila de cumplimiento de mi empresa: en un contrato
        que llegó de la cuenta del cliente, el requerimiento es del catálogo del
        cliente y solo viaja en sus filas (sincronización entre cuentas)."""
        fq = self.ctr_f["requerimientos_de_cumplimiento"]
        q = self._ctr_get(self.REQUERIMIENTOS_FORM, req_id) if self.REQUERIMIENTOS_FORM else None
        if q:
            return (q.get("answers") or {}).get(fq["nombre"]) or ""
        if not self.CUMPLIMIENTO_FORM:
            return None
        fcu = self.ctr_f["cumplimiento_de_requerimientos"]
        fila = self._ctr_find(self.CUMPLIMIENTO_FORM, {f"answers.{fcu['requerimiento_id']}": req_id,
                                                       f"answers.{fcu['sujeto_empresa_id']}": mi_empresa}, one=True)
        return ((fila or {}).get("answers") or {}).get(fcu["requerimiento"]) if fila else None

    def _doc_clientes(self, mi_empresa):
        """{empresa_id: razón social} de los clientes activos de mi empresa."""
        fr = self.ctr_f["relaciones_entre_empresas"]
        if not self.RELACIONES_FORM:
            return {}
        return {str(r["answers"].get(fr["cliente_id"])): r["answers"].get(fr["cliente"]) or ""
                for r in self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['contratista_id']}": mi_empresa,
                                                               f"answers.{fr['estatus']}": opt("Activo")})}

    def _doc_recalcular(self, contratista_id, clientes):
        """Motor ME-15 de las relaciones (cliente en `clientes`, contratista dado)."""
        if not (self.CUMPLIMIENTO_FORM and self.RELACIONES_FORM and clientes):
            return
        fr, fc = self.ctr_f["relaciones_entre_empresas"], self.ctr_f["contratos_de_servicio"]
        cache = {}
        for rel in self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['contratista_id']}": contratista_id,
                                                         f"answers.{fr['cliente_id']}": {"$in": list(clientes)}}):
            for c in self._ctr_find(self.CONTRATOS_FORM, {f"answers.{fc['relacion_id']}": str(rel["_id"])}):
                self.recalcular_contrato(str(c["_id"]), cache)
            self.recalcular_relacion(str(rel["_id"]), cache)

    # ------------------------------------------------------------------ API

    def list_documentos(self, dueno_tipo=None, empresa_id=None, empleado_id=None, contrato_id=None,
                        requerimiento_id=None, estatus=None, search=None, limit=25, offset=0):
        if not self.DOCUMENTOS_FORM:
            return {"items": [], "total": 0}
        mi_empresa = self.ctr_empresa_activa_id()
        f = self.ctr_f["documentos_de_cumplimiento"]
        match = {"$and": [{"$or": [{f"answers.{f['dueno_empresa_id']}": mi_empresa},
                                   {f"answers.{f['compartido_con']}.{f['compartido_con_id']}": mi_empresa}]}]}
        if dueno_tipo:
            if dueno_tipo not in AMBITOS:
                self._doc_error(f"dueno_tipo no válido: {dueno_tipo}.")
            match[f"answers.{f['dueno_tipo']}"] = opt(dueno_tipo)
        for valor, campo in ((empresa_id, "dueno_empresa_id"), (empleado_id, "dueno_empleado_id")):
            if valor:
                match[f"answers.{f[campo]}"] = str(valor)
        rows = self._doc_recientes(self._ctr_find(self.DOCUMENTOS_FORM, match, sort=[("updated_at", -1)]))
        items = [self.doc_out(r, mi_empresa) for r in rows]
        # Requerimiento, contratos y búsqueda se filtran sobre lo que esta empresa puede ver: en
        # la consulta revelarían los de otro cliente, y no encontrarían el requerimiento suyo.
        if requerimiento_id:
            items = [d for d in items if (d.get("requerimiento") or {}).get("id") == str(requerimiento_id)]
        if contrato_id:
            items = [d for d in items if any(c["id"] == str(contrato_id) for c in d["contratos"])]
        if search and search.strip():
            texto = search.strip().lower()
            items = [d for d in items if any(texto in str(x or "").lower() for x in (
                d["nombre"], d["folio"], (d.get("requerimiento") or {}).get("nombre"),
                (d["dueno"].get("empleado") or {}).get("nombre")))]
        if estatus:  # se filtra después: Vencido se calcula al leer
            estatus = [estatus] if isinstance(estatus, str) else estatus
            items = [d for d in items if d["estatus"] in estatus]
        off, lim = max(0, _int(offset)), max(1, min(_int(limit, 25), 200))
        return {"items": items[off:off + lim], "total": len(items)}

    def get_documento(self, documento_id):
        self._doc_requiere_forma()
        mi_empresa = self.ctr_empresa_activa_id()
        return self.doc_out(self._doc_visible(documento_id, mi_empresa), mi_empresa)

    def _doc_recientes(self, rows):
        """De la subida más nueva a la más vieja. No por updated_at: comentar, compartir o
        sincronizar uno vencido lo pondría delante del vigente y la caseta no dejaría entrar."""
        f, ahora = self.ctr_f["documentos_de_cumplimiento"], self._doc_ahora()

        def subida(r):
            version = ((r.get("answers") or {}).get(f["versiones"]) or [{}])[-1]
            creado = str(r.get("created_at") or "")
            # Si se subieron en el mismo segundo, el último creado.
            return fecha_subida(version.get(f["version_fecha"]), ahora) or creado, creado

        return sorted(rows, key=subida, reverse=True)

    def _doc_siguiente_folio(self):
        f = self.ctr_f["documentos_de_cumplimiento"]
        n = 0
        for r in self._ctr_find(self.DOCUMENTOS_FORM):
            m = re.match(r"^D-(\d+)$", str((r.get("answers") or {}).get(f["folio"]) or ""))
            if m:
                n = max(n, int(m.group(1)))
        return f"D-{n + 1:04d}"

    def _doc_datos_in(self, d):
        """Campos editables comunes de alta y reemplazo."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = {}
        if d.get("periodo"):
            p = d["periodo"] if isinstance(d["periodo"], dict) else {}
            if not p.get("clave"):
                self._doc_error("El periodo necesita su clave (p. ej. 2026-05).")
            ini, fin = _fecha(p.get("inicio")), _fecha(p.get("fin"))
            a.update({f["periodo_clave"]: str(p["clave"]), f["periodo_inicio"]: ini.isoformat() if ini else "",
                      f["periodo_fin"]: fin.isoformat() if fin else ""})
        if "en_ceros" in d:
            a[f["en_ceros"]] = opt("Sí") if d.get("en_ceros") else opt("No")
        for k in ("vigencia_inicio", "vigencia_fin"):
            if k in d:
                fecha = _fecha(d.get(k))
                if d.get(k) and not fecha:
                    self._doc_error(f"{k} no es una fecha válida (YYYY-MM-DD).")
                a[f[k]] = fecha.isoformat() if fecha else ""
        ini, fin = _fecha(a.get(f["vigencia_inicio"])), _fecha(a.get(f["vigencia_fin"]))
        if ini and fin and fin < ini:
            self._doc_error("La vigencia termina antes de empezar.")
        if d.get("lectura_ia") is not None:
            a[f["lectura_ia"]] = simplejson.dumps(d["lectura_ia"], ensure_ascii=False)[:20000]
        return {k: v for k, v in a.items() if v is not None}

    def _doc_lectura(self, a):
        """La lectura de la IA guardada en el documento; {} si no hay o quedó cortada."""
        try:
            lectura = simplejson.loads(a.get(self.ctr_f["documentos_de_cumplimiento"]["lectura_ia"]) or "{}")
        except (TypeError, ValueError):
            return {}
        return lectura if isinstance(lectura, dict) else {}

    def _doc_poner_vencimiento(self, a):
        """Al que solo trae su emisión (la que leyó la IA al subirlo) le pone cuándo vence según su
        requerimiento: sin eso contaría para siempre al aprobarlo. Queda marcado en la lectura."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        lectura = self._doc_lectura(a)
        campos = lectura.get("campos") if isinstance(lectura.get("campos"), dict) else {}
        # En un acuse la emisión la captura la persona: la IA pudo no leerla.
        capturada = a.get(f["vigencia_inicio"]) if lectura.get("vence_calculado") else None
        emision, req_id = _fecha(campos.get("vigencia_inicio")) or _fecha(capturada), str(a.get(f["requerimiento_id"]) or "")
        if a.get(f["vigencia_fin"]) or not emision or trae_vencimiento(lectura) or not (req_id and self.REQUERIMIENTOS_FORM):
            return
        req = self._ctr_get(self.REQUERIMIENTOS_FORM, req_id)
        vence = vence_por_emision(_fecha(a.get(f["vigencia_inicio"])) or emision, self.req_out(req)["vigencia"]) if req else ""
        if vence:
            a[f["vigencia_fin"]] = vence
            a[f["lectura_ia"]] = simplejson.dumps({**lectura, "vence_calculado": vence}, ensure_ascii=False)

    def _doc_version(self, numero, archivo_lkf):
        f = self.ctr_f["documentos_de_cumplimiento"]
        return {f["version_numero"]: numero, f["version_archivo"]: archivo_lkf,
                f["version_estatus"]: opt("Por revisar"), f["version_subido_por"]: self._ctr_autor(),
                f["version_fecha"]: self._doc_ahora()}

    def _doc_previa(self, aprobacion, a=None):
        """Lo último que ese cliente aprobó, para que siga contando mientras no apruebe
        la versión nueva. Con `a` (el documento antes de reemplazarlo), su versión
        aprobada pasa a ser la previa; si no la había aprobado, se conserva la que traía."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        if a is not None and label(DECISIONES, aprobacion.get(f["aprobacion_decision"])) == "Aprobado":
            previa = {"aprobacion_previa_version": len(a.get(f["versiones"]) or []) or 1,
                      "aprobacion_previa_vence": a.get(f["vigencia_fin"])}
            return {f[k]: v for k, v in previa.items() if v}
        return {f[k]: aprobacion[f[k]] for k in PREVIA if aprobacion.get(f[k])}

    def _doc_cambio_destino(self, antes, ahora):
        f = self.ctr_f["documentos_de_cumplimiento"]
        return any(str(antes.get(f[k]) or "") != str(ahora.get(f[k]) or "") for k in DESTINO)

    def _doc_url(self, archivo):
        return (self._ctr_archivo(archivo) or {}).get("file_url") or ""

    def _doc_cambio_contenido(self, antes, ahora):
        """¿Cambió lo que el cliente revisó (archivos, vigencia o "en ceros") sin subir una
        versión? Clave 10 siempre sube una: así solo llega si alteraron el registro."""
        f = self.ctr_f["documentos_de_cumplimiento"]

        def contenido(a):
            return (self._doc_url(a.get(f["archivo"])),
                    [self._doc_url(v.get(f["version_archivo"])) for v in a.get(f["versiones"]) or []],
                    [str(a.get(f[k]) or "")[:10] for k in ("vigencia_inicio", "vigencia_fin")],
                    a.get(f["en_ceros"]) == opt("Sí"))

        return contenido(antes) != contenido(ahora)

    def _doc_mismo_destino(self, a, d):
        """Una versión nueva no cambia de requerimiento ni de periodo: si no, el
        documento sale de la fila que cubría y la deja sin archivo."""
        f = self.ctr_f["documentos_de_cumplimiento"]
        folio = a.get(f["folio"]) or "el documento"
        req_doc, req_in = str(a.get(f["requerimiento_id"]) or ""), str(d.get("requerimiento_id") or "")
        if req_doc and req_in and req_doc != req_in:
            self._doc_error(f"Ese archivo ya es {folio} ({a.get(f['requerimiento']) or 'otro requerimiento'}). "
                            "Para este requerimiento súbelo como documento nuevo.", 409)
        p = d.get("periodo") if isinstance(d.get("periodo"), dict) else {}
        per_doc, per_in = str(a.get(f["periodo_clave"]) or ""), str(p.get("clave") or "")
        if per_doc and per_in and per_doc != per_in:
            self._doc_error(f"Ese archivo ya es {folio} del periodo {per_doc}. "
                            f"Para el periodo {per_in} súbelo como documento nuevo.", 409)

    def upload_documento(self, documento):
        """Alta, o versión nueva si trae reemplaza_id (Reemplazar)."""
        self._doc_requiere_forma()
        d = documento if isinstance(documento, dict) else {}
        f = self.ctr_f["documentos_de_cumplimiento"]
        mi_empresa = self.ctr_empresa_activa_id()
        archivo = self._doc_file(d.get("archivo"))
        if not archivo:
            self._doc_error("Falta el archivo (name y file_url).")

        if d.get("reemplaza_id"):
            rec = self._doc_visible(str(d["reemplaza_id"]), mi_empresa)
            antes = rec.get("answers") or {}
            a = dict(antes)
            if str(a.get(f["dueno_empresa_id"]) or "") != mi_empresa:
                self._doc_error("Solo el dueño del documento puede reemplazarlo.", 403)
            self._doc_mismo_destino(a, d)
            # Reemplazar regresa todas las aprobaciones a Pendiente; lo que cada cliente
            # ya había aprobado sigue contando hasta que apruebe la nueva.
            a[f["aprobaciones"]] = [{f["aprobacion_cliente_id"]: x.get(f["aprobacion_cliente_id"]),
                                     f["aprobacion_cliente"]: x.get(f["aprobacion_cliente"]),
                                     f["aprobacion_decision"]: opt("Pendiente"), **self._doc_previa(x, a)}
                                    for x in a.get(f["aprobaciones"]) or []]
            versiones = list(a.get(f["versiones"]) or [])
            a[f["versiones"]] = versiones + [self._doc_version(len(versiones) + 1, archivo)]
            a[f["archivo"]] = archivo
            # La vigencia es de la versión: no heredar la anterior (si no, un
            # documento nuevo aprobado sale Vencido con la fecha de la v1).
            # Tampoco la lectura de la IA: es del archivo anterior (2612-1867).
            for k in ("vigencia_inicio", "vigencia_fin", "lectura_ia"):
                a.pop(f[k], None)
            a.update(self._doc_datos_in(d))
            self._doc_poner_vencimiento(a)
            if self._doc_cambio_destino(antes, a):  # le pusieron un periodo que no se aprobó
                a[f["aprobaciones"]] = [{k: v for k, v in x.items() if k not in [f[p] for p in PREVIA]}
                                        for x in a[f["aprobaciones"]]]
            if d.get("nombre"):
                a[f["nombre"]] = str(d["nombre"]).strip()
            if not a.get(f["compartido_con"]):  # nadie lo pedía cuando se subió
                for cliente_id, (cliente, req) in self._eqv_clientes(a).items():
                    self._eqv_compartir_en(a, cliente_id, cliente, req)
            a[f["estatus"]] = opt(self._doc_estatus(a))
            self._ctr_patch(self.DOCUMENTOS_FORM, str(rec["_id"]), a, "reemplazar_documento")
            clientes = {str(x.get(f["compartido_con_id"])) for x in a.get(f["compartido_con"]) or []}
            self._doc_recalcular(mi_empresa, clientes)
            return self.get_documento(str(rec["_id"]))

        nombre = str(d.get("nombre") or "").strip()
        if not nombre:
            self._doc_error("El nombre del documento es obligatorio.")
        dueno = d.get("dueno") if isinstance(d.get("dueno"), dict) else {}
        tipo = dueno.get("tipo") or "Empresa"
        if tipo not in AMBITOS:
            self._doc_error(f"Tipo de dueño no válido: {tipo}.")
        if str(dueno.get("empresa_id") or mi_empresa) != mi_empresa:
            self._doc_error("Solo puedes subir documentos de tu empresa.", 403)
        cache = {}
        empresa = self._ctr_empresa_ref(mi_empresa, cache)
        a = {
            f["folio"]: self._doc_siguiente_folio(), f["nombre"]: nombre,
            f["dueno_tipo"]: opt(tipo), f["dueno_empresa_id"]: mi_empresa, f["dueno_empresa"]: empresa["razon_social"],
            f["archivo"]: archivo, f["estatus"]: opt("Por revisar"),
            f["origen"]: opt(d.get("origen") if d.get("origen") in ("Carga", "Carga masiva") else "Carga"),
            f["versiones"]: [self._doc_version(1, archivo)], f["comentarios"]: [],
            f["en_ceros"]: opt("No"),
        }
        if d.get("categoria"):
            a[f["categoria"]] = str(d["categoria"]).strip()
        if tipo == "Persona":
            emp = self.Employee
            e = self._ctr_get(emp.EMPLEADOS, str(dueno.get("empleado_id") or ""))
            if not e:
                self._doc_error("El empleado dueño del documento no existe.", 404)
            emp_empresa = str((e.get("answers") or {}).get(self.ctr_f["empleados"]["empresa_id"]) or "")
            propia = self.ctr_empresa_propia()
            if emp_empresa != mi_empresa and not (not emp_empresa and propia and str(propia["_id"]) == mi_empresa):
                self._doc_error("El empleado no es de tu empresa.", 403)
            a.update({f["dueno_empleado_id"]: str(e["_id"]),
                      f["dueno_empleado"]: (e.get("answers") or {}).get(emp.employee_fields["worker_name"]) or ""})
        if tipo == "Equipo":
            if not dueno.get("equipo_id"):
                self._doc_error("Falta el activo dueño del documento.")
            a.update({f["dueno_equipo_id"]: str(dueno["equipo_id"]), f["dueno_equipo"]: str(dueno.get("equipo_nombre") or "")})
        if d.get("requerimiento_id"):
            req_id = str(d["requerimiento_id"])
            nombre_req = self._doc_nombre_requerimiento(req_id, mi_empresa)
            if nombre_req is None:
                self._doc_error("El requerimiento no existe.", 404)
            a.update({f["requerimiento_id"]: req_id, f["requerimiento"]: nombre_req})
        a.update(self._doc_datos_in(d))  # antes de compartir: el periodo dice quién lo pide
        self._doc_poner_vencimiento(a)
        if d.get("compartido_con") is None:
            clientes = self._eqv_clientes(a)  # solo los que piden este documento
        else:
            clientes = self._doc_clientes(mi_empresa)
            pedidos = [str(i) for i in d["compartido_con"]]
            ajenos = [i for i in pedidos if i not in clientes]
            if ajenos:
                self._doc_error("Solo puedes compartir con tus clientes activos.", 403)
            piden = self._eqv_clientes(a)
            a[f["no_compartir_con"]] = ",".join(i for i in piden if i not in pedidos)
            clientes = {i: piden.get(i) or (clientes[i], None) for i in pedidos}
        a[f["compartido_con"]], a[f["aprobaciones"]] = [], []
        for i, (n, req) in clientes.items():
            self._eqv_compartir_en(a, i, n, req)
        contratos = []
        fc = self.ctr_f["contratos_de_servicio"]
        for cid in d.get("contratos") or []:
            c = self._ctr_get(self.CONTRATOS_FORM, str(cid))
            if not c or str((c.get("answers") or {}).get(fc["contratista_id"]) or "") != mi_empresa:
                self._doc_error(f"El contrato {cid} no existe o no es tuyo.", 404)
            contratos.append({f["contratos_id"]: str(c["_id"]), f["contratos_nombre"]: (c.get("answers") or {}).get(fc["folio"]) or ""})
        a[f["contratos"]] = contratos
        documento_id = self._ctr_post(self.DOCUMENTOS_FORM, a, "upload_documento")
        if not documento_id:
            self._doc_error("LinkaForm no regresó el id del documento.", 500)
        self._doc_recalcular(mi_empresa, set(clientes))
        return self.get_documento(documento_id)

    def review_documento(self, documento_id, decision, motivo=""):
        """Decisión del cliente activo (aprobar / rechazar con motivo)."""
        self._doc_requiere_forma()
        if decision not in ("Aprobado", "Rechazado"):
            self._doc_error("La decisión debe ser Aprobado o Rechazado.")
        motivo = (motivo or "").strip()
        if decision == "Rechazado" and not motivo:
            self._doc_error("El motivo es obligatorio al rechazar.")
        mi_empresa = self.ctr_empresa_activa_id()
        rec = self._doc_visible(documento_id, mi_empresa)
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = dict(rec.get("answers") or {})
        compartido = {str(x.get(f["compartido_con_id"]) or ""): x.get(f["compartido_con_nombre"]) or ""
                      for x in a.get(f["compartido_con"]) or []}
        if mi_empresa not in compartido:
            self._doc_error("Solo un cliente con quien se compartió el documento puede revisarlo.", 403)
        nueva = {f["aprobacion_cliente_id"]: mi_empresa, f["aprobacion_cliente"]: compartido[mi_empresa],
                 f["aprobacion_decision"]: opt(decision), f["aprobacion_revisor"]: self._ctr_autor(),
                 f["aprobacion_fecha"]: self._doc_ahora()}
        if motivo:
            nueva[f["aprobacion_motivo"]] = motivo
        if decision == "Rechazado":  # rechazar la nueva no quita la que ya estaba aprobada
            nueva.update(self._doc_previa(next((x for x in a.get(f["aprobaciones"]) or []
                                                if str(x.get(f["aprobacion_cliente_id"]) or "") == mi_empresa), {})))
        aprobaciones = [x for x in a.get(f["aprobaciones"]) or []
                        if str(x.get(f["aprobacion_cliente_id"]) or "") != mi_empresa]
        a[f["aprobaciones"]] = aprobaciones + [nueva]
        estatus = self._doc_estatus(a)
        a[f["estatus"]] = opt(estatus)
        versiones = list(a.get(f["versiones"]) or [])
        if versiones:
            ultima = dict(versiones[-1])
            ultima[f["version_estatus"]] = opt(estatus)
            if decision == "Rechazado":
                ultima[f["version_motivo_rechazo"]] = motivo
            else:
                ultima.pop(f["version_motivo_rechazo"], None)
            a[f["versiones"]] = versiones[:-1] + [self._doc_decidio(ultima, "Persona")]
        self._ctr_patch(self.DOCUMENTOS_FORM, str(documento_id), a, "review_documento")
        self._doc_decidido(str(documento_id), str(a.get(f["dueno_empresa_id"]) or ""), mi_empresa)
        return self.get_documento(documento_id)

    def _doc_decidido(self, documento_id, dueno_id, cliente_id):
        """Después de aprobar o rechazar. contratistas_sync avisa a la cuenta del contratista."""
        self._doc_recalcular(dueno_id, {cliente_id})

    def update_compartido_documento(self, documento_id, compartido_con):
        """MX-02: el dueño cambia con qué clientes comparte (y quién aprueba)."""
        self._doc_requiere_forma()
        if not isinstance(compartido_con, list):
            self._doc_error("compartido_con debe ser una lista de ids de empresa.")
        mi_empresa = self.ctr_empresa_activa_id()
        rec = self._doc_visible(documento_id, mi_empresa)
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = dict(rec.get("answers") or {})
        if str(a.get(f["dueno_empresa_id"]) or "") != mi_empresa:
            self._doc_error("Solo el dueño del documento puede cambiar con quién se comparte.", 403)
        antes = {str(x.get(f["compartido_con_id"]) or ""): x.get(f["compartido_con_nombre"]) or ""
                 for x in a.get(f["compartido_con"]) or []}
        activos = self._doc_clientes(mi_empresa)
        pedidos = list(dict.fromkeys(str(i) for i in compartido_con if str(i).strip()))
        # Un cliente que ya estaba puede quedarse aunque la relación ya no esté activa.
        ajenos = [i for i in pedidos if i not in activos and i not in antes]
        if ajenos:
            self._doc_error("Solo puedes compartir con tus clientes activos.", 403)
        nuevos = {i: activos.get(i) or antes.get(i) or "" for i in pedidos}
        # Que las equivalencias no se lo vuelvan a compartir a quien se lo quitó.
        a[f["no_compartir_con"]] = ",".join(sorted((self._eqv_excluidos(a) | set(antes)) - set(nuevos)))
        self._doc_sellar_comentarios(a, nuevos)  # antes de quitar a los que ya no
        for grupo, campo in (("compartido_con", "compartido_con_id"), ("aprobaciones", "aprobacion_cliente_id")):
            a[f[grupo]] = [x for x in a.get(f[grupo]) or [] if str(x.get(f[campo]) or "") in nuevos]
        piden = self._eqv_clientes(a) if set(nuevos) - set(antes) else {}
        for i in [i for i in nuevos if i not in antes]:
            self._eqv_compartir_en(a, i, nuevos[i], (piden.get(i) or (None, None))[1])
        estatus = self._doc_estatus(a)
        a[f["estatus"]] = opt(estatus)
        versiones = list(a.get(f["versiones"]) or [])
        if versiones:
            ultima = dict(versiones[-1])
            ultima[f["version_estatus"]] = opt(estatus)
            a[f["versiones"]] = versiones[:-1] + [ultima]
        self._ctr_patch(self.DOCUMENTOS_FORM, str(documento_id), a, "update_compartido_documento")
        afectados = set(antes) ^ set(nuevos)
        self._doc_recalcular(mi_empresa, afectados)
        return self.get_documento(documento_id)

    def delete_documento(self, documento_id):
        """El dueño borra un documento que ningún cliente ha aprobado (ME-07-B)."""
        self._doc_requiere_forma()
        mi_empresa = self.ctr_empresa_activa_id()
        rec = self._doc_visible(documento_id, mi_empresa)
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = rec.get("answers") or {}
        if str(a.get(f["dueno_empresa_id"]) or "") != mi_empresa:
            self._doc_error("Solo el dueño del documento puede eliminarlo.", 403)
        if any(label(DECISIONES, x.get(f["aprobacion_decision"])) == "Aprobado" or x.get(f["aprobacion_previa_version"])
               for x in a.get(f["aprobaciones"]) or []):
            self._doc_error("Un cliente ya aprobó este documento: solo se puede reemplazar.", 409)
        res = self.lkf_api.patch_record_list({"deleted_objects": [f"/api/infosync/form_answer/{rec['_id']}/"]})
        if isinstance(res, dict) and res.get("status_code") not in (None, 200, 201, 202, 204):
            self._doc_error(f"No se pudo eliminar el documento: {str(res)[:200]}", 502)
        clientes = {str(x.get(f["compartido_con_id"]) or "") for x in a.get(f["compartido_con"]) or []}
        self._doc_recalcular(mi_empresa, clientes)
        return {"eliminado": str(rec["_id"]), "folio": a.get(f["folio"]) or ""}

    def comment_documento(self, documento_id, texto):
        self._doc_requiere_forma()
        texto = (texto or "").strip()
        if not texto:
            self._doc_error("El comentario está vacío.")
        if len(texto) > MAX_COMENTARIO:
            self._doc_error(f"El comentario pasa de {MAX_COMENTARIO} caracteres.")
        mi_empresa = self.ctr_empresa_activa_id()
        rec = self._doc_visible(documento_id, mi_empresa)
        f = self.ctr_f["documentos_de_cumplimiento"]
        a = dict(rec.get("answers") or {})
        a[f["comentarios"]] = list(a.get(f["comentarios"]) or []) + [{
            f["comentario_autor"]: self._ctr_autor(), f["comentario_fecha"]: self._doc_ahora(),
            f["comentario_texto"]: texto,
            # Lo que el dueño escribe sin compartirlo con nadie es solo suyo.
            **({f["comentario_cliente_id"]: mi_empresa} if mi_empresa != str(a.get(f["dueno_empresa_id"]) or "")
               or not a.get(f["compartido_con"]) else {})}]
        self._ctr_patch(self.DOCUMENTOS_FORM, str(documento_id), a, "comment_documento")
        return self.get_documento(documento_id)

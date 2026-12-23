# -*- coding: utf-8 -*-
"""Activos reales que cubren un contrato (contratista).

El contrato pide tipos de activo con cantidad (grupo `equipos`); aquí el
contratista dice con cuáles de sus activos cubre cada tipo (grupo `activos`),
igual que liga a sus empleados a los perfiles.

- Cada activo ligado tiene sus propias filas de cumplimiento, con los
  requerimientos de su tipo (contratistas_cumplimiento._cum_filas_contrato).
- El renglón lleva copia de nombre, marca, modelo, serie y foto: el cliente no
  tiene el registro del activo y con eso lo ve en su contrato y en la caseta.
- No condicionan el acceso del personal: solo bajan el % del contrato.
"""
from .contratistas_contratos import CLASES_EQUIPO, label
from .contratistas_relaciones import CONTRATO_NO_VIGENTE

# Datos del activo que viajan en el renglón (clave de act_out -> campo).
COPIA_ACTIVO = {"nombre": "activo", "marca": "activo_marca", "modelo": "activo_modelo"}


class ActivosContratoMixin:
    """Se mezcla en Accesos junto con ActivosMixin y ContratosMixin."""

    def _cact_renglon(self, rec, tipo_id, tipo, alta):
        f = self.ctr_f["contratos_de_servicio"]
        d = self.act_out(rec)
        out = {f[campo]: d.get(k) or None for k, campo in COPIA_ACTIVO.items()}
        out.update({
            f["activo_id"]: d["id"], f["activo_equipo_id"]: tipo_id, f["activo_equipo"]: tipo,
            f["activo_serie"]: (d.get("vehiculo") or {}).get("serie_chasis"),
            f["activo_foto_url"]: (d.get("foto") or {}).get("file_url") or None,
            f["activo_fecha_alta"]: alta,
        })
        return out

    def _cact_tipos(self, a):
        """{equipo_id: (nombre, clase)} de los tipos que pide el contrato."""
        f = self.ctr_f["contratos_de_servicio"]
        return {str(g.get(f["equipo_id"]) or ""): (g.get(f["equipo"]) or "", label(CLASES_EQUIPO, g.get(f["equipo_clase"])) or "Equipo")
                for g in a.get(f["equipos"]) or [] if g.get(f["equipo_id"])}

    def _cact_renglones(self, a):
        """Renglones de activos cuyo tipo sigue en el contrato: si el cliente quitó el
        tipo, el activo queda libre."""
        f, tipos = self.ctr_f["contratos_de_servicio"], self._cact_tipos(a)
        return [g for g in a.get(f["activos"]) or [] if str(g.get(f["activo_equipo_id"]) or "") in tipos]

    def _cact_contratos_de(self, activo_id):
        """Contratos en curso (también los pausados: se pueden reanudar) de mi empresa
        como contratista donde este activo cubre un tipo que el contrato pide."""
        if not self.CONTRATOS_FORM:
            return []
        f = self.ctr_f["contratos_de_servicio"]
        return [c for c in self._ctr_find(self.CONTRATOS_FORM, {
            f"answers.{f['contratista_id']}": self.ctr_empresa_activa_id(),
            f"answers.{f['activos']}.{f['activo_id']}": str(activo_id)})
            if self.ctr_calcular_estatus(c.get("answers") or {}, str(c["_id"])) not in ("Cancelado", "Vencido")
            and any(str(g.get(f["activo_id"]) or "") == str(activo_id)
                    for g in self._cact_renglones(c.get("answers") or {}))]

    # ------------------------------------------------------------------ API

    def ligar_activos_contrato(self, contrato_id, equipo_id, activo_ids):
        """Deja exactamente `activo_ids` cubriendo ese tipo de activo del contrato."""
        f = self.ctr_f["contratos_de_servicio"]
        contrato = self._ctr_contrato_visible(contrato_id)
        a = contrato.get("answers") or {}
        if str(a.get(f["contratista_id"]) or "") != self.ctr_empresa_activa_id():
            self._act_error("Solo la empresa contratista liga sus activos al contrato.", 403)
        if self.ctr_calcular_estatus(a, str(contrato["_id"])) in CONTRATO_NO_VIGENTE:
            self._act_error("Solo se liga a contratos vigentes.", 409)
        tipos = self._cact_tipos(a)
        equipo_id = str(equipo_id or "")
        if equipo_id not in tipos:
            self._act_error("El contrato no pide ese tipo de activo.")
        tipo, clase = tipos[equipo_id]
        previos = {str(g.get(f["activo_id"]) or ""): g for g in self._cact_renglones(a)}
        otros = [g for g in self._cact_renglones(a) if str(g.get(f["activo_equipo_id"]) or "") != equipo_id]
        ocupados = {str(g.get(f["activo_id"]) or "") for g in otros}
        hoy = self._ctr_hoy().isoformat()
        renglones = []
        for i in dict.fromkeys(str(x) for x in activo_ids or [] if x):
            if i in previos and not self._ctr_get(self.ACTIVOS_FORM, i):
                continue  # ya no existe: sale del contrato
            rec = self._act_get(i)
            d = self.act_out(rec)
            if i in ocupados:
                self._act_error(f"{d['nombre']} ya cubre otro tipo de activo en este contrato.", 409)
            # Los que ya estaban se quedan aunque después cambiaran de tipo o de estado.
            if i not in previos:
                if d["clase"] != clase:
                    self._act_error(f"{d['nombre']} es {d['clase']} y el contrato pide {clase}.")
                if d["estado"] != "Activo":
                    self._act_error(f"{d['nombre']} está inactivo.", 409)
            renglones.append(self._cact_renglon(rec, equipo_id, tipo,
                                                (previos.get(i) or {}).get(f["activo_fecha_alta"]) or hoy))
        return self._ctr_guardar_cambio(contrato, {f["activos"]: otros + renglones}, "ligar_activos_contrato")

    # Cambios en el activo: su copia en los contratos vigentes se actualiza.

    def _cact_refrescar(self, activo_id):
        """Contratos donde cambió la copia del activo."""
        f = self.ctr_f["contratos_de_servicio"]
        rec = self._act_get(activo_id)
        cambiados = []
        for c in self._cact_contratos_de(activo_id):
            grupo = (c.get("answers") or {}).get(f["activos"]) or []
            nuevo = [self._cact_renglon(rec, g.get(f["activo_equipo_id"]), g.get(f["activo_equipo"]), g.get(f["activo_fecha_alta"]))
                     if str(g.get(f["activo_id"]) or "") == str(activo_id) else g for g in grupo]
            sin_vacios = lambda l: [{k: v for k, v in g.items() if v not in (None, "")} for g in l]  # noqa: E731
            if sin_vacios(nuevo) != sin_vacios(grupo):
                self._ctr_guardar_cambio(c, {f["activos"]: nuevo}, "actualizar_activo_contrato")
                cambiados.append(str(c["_id"]))
        return cambiados

    def update_activo(self, activo_id, cambios):
        out = super().update_activo(activo_id, cambios)
        try:
            self._cact_refrescar(activo_id)
        except Exception as e:  # noqa: BLE001 (el activo ya se guardó; la copia se rehace en la siguiente edición)
            print(f"update_activo: no se refrescó la copia de {activo_id} en sus contratos: {str(e)[:300]}")
        return out

    def delete_activo(self, activo_id):
        contratos = self._cact_contratos_de(activo_id)
        if contratos:
            f = self.ctr_f["contratos_de_servicio"]
            folios = ", ".join((c.get("answers") or {}).get(f["folio"]) or "" for c in contratos)
            self._act_error(f"El activo está ligado a contratos vigentes ({folios}): quítalo de ellos primero.", 409)
        return super().delete_activo(activo_id)

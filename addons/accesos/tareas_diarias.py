# -*- coding: utf-8 -*-
"""Proceso diario de la cuenta (2612-1865).

Un solo cron por cuenta llama tareas_diarias_sdk.py -> POST /accesos/tareas_diarias
y aquí se corren todas, una tras otra. Para sumar una tarea se agrega su método a
TAREAS_DIARIAS; el script y el cron no cambian. Cada método regresa un resumen
corto para el log. Si una falla, las demás siguen.
"""
import time
import traceback

from .candado_procesos import CandadoProcesos
from .contratistas_sync import _opt


class TareasDiariasMixin:

    # Un recálculo general de contratistas a la vez en todos los workers: lo toman la tarea
    # diaria y el recálculo manual (routes.post_recalcular_cumplimiento).
    RECALCULO = CandadoProcesos("recalculo_contratistas")

    # (nombre en el log, método).
    TAREAS_DIARIAS = (
        ("contratistas", "diaria_contratistas"),
        ("reenvio_documentos", "diaria_reenvio_documentos"),
    )

    def correr_tareas_diarias(self):
        """Corre todas y regresa {nombre: resumen}. El cron termina antes que esto:
        lo que dice si corrió bien es el log."""
        out = {}
        print(f"[tareas_diarias] inicia: {len(self.TAREAS_DIARIAS)} tarea(s)", flush=True)
        for nombre, metodo in self.TAREAS_DIARIAS:
            t = time.monotonic()
            try:
                out[nombre] = getattr(self, metodo)()
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                out[nombre] = {"error": str(e)[:300]}
            print(f"[tareas_diarias] {nombre} ({time.monotonic() - t:.0f} s): {out[nombre]}", flush=True)
        print("[tareas_diarias] termina", flush=True)
        return out

    def diaria_contratistas(self):
        """Vencidos, cambio de periodo, % y estatus de los contratos."""
        propia = self.ctr_empresa_propia() if self.CUMPLIMIENTO_FORM and self.EMPRESAS_FORM else None
        if not propia:
            return {"omitida": "la cuenta no usa contratistas"}
        if not self.RECALCULO.acquire(blocking=False):
            return {"omitida": "ya había un recálculo corriendo"}
        try:
            # La empresa propia y no la del usuario del cron, que puede estar ligado a otra.
            filas = self.recalcular_cumplimiento(empresa_id=str(propia["_id"]))
        finally:
            self.RECALCULO.release()
        bien = [x for x in filas if "error" not in x]
        return {
            "contratos": sum(1 for x in bien if "contrato" in x and not x.get("espejo")),
            "espejo": sum(1 for x in bien if x.get("espejo")),
            "relaciones": sum(1 for x in bien if "relacion" in x),
            # Lo que se mandó cambiar: así se ve en el log si la corrida marcó
            # vencidos. Incluye lo que LinkaForm rechazó (sin_guardar).
            **{k: sum(x.get(k) or 0 for x in bien) for k in ("creadas", "actualizadas", "borradas")},
            "errores": [x for x in filas if "error" in x],
            "sin_guardar": {x.get("contrato") or x.get("relacion"): x["sin_guardar"]
                            for x in bien if x.get("sin_guardar")},
            "sync_fallidas": [x["contrato"] for x in bien if isinstance(x.get("sync"), dict) and x["sync"].get("error")],
        }

    def diaria_reenvio_documentos(self):
        """Documentos, decisiones y comentarios que no llegaron a la otra cuenta."""
        cons = []
        if self.DOCUMENTOS_FORM and getattr(self, "CONEXIONES_FORM", None):
            fx = self.ctr_f["conexiones_entre_cuentas"]
            cons = self._ctr_find(self.CONEXIONES_FORM, {f"answers.{fx['estado']}": _opt("Aceptada"),
                                                         f"answers.{fx['rol_local']}": _opt("Cliente")})
        if not cons:
            return {"omitida": "la cuenta no es cliente de ningún contratista conectado"}
        out = {"conexiones": len(cons), "enviando": 0, "borrando": 0, "decisiones": 0, "sin_contrato": 0,
               "sin_tocar": [], "errores": []}
        for con in cons:
            try:
                res = self.sync_cuadrar_documentos(con)  # ya viene con los tipos validados
            except Exception as e:  # noqa: BLE001
                res = {"errores": [{"conexion": str(con["_id"]), "error": str(e)[:300]}]}
            for k, v in res.items():
                out[k] += v
        return out

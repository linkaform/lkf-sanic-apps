# -*- coding: utf-8 -*-
"""Cola guardada de la sincronización entre cuentas de Contratistas.

Lo que un usuario cambia se manda a la otra cuenta en un hilo (_sync_en_fondo).
Antes de correr, cada paso se anota en la colección `sync_pendientes` de la
cuenta y se borra al terminar: si Sanic se reinicia a la mitad, o la otra cuenta
no responde, `sync_retomar` lo vuelve a intentar.

Hay un renglón por paso y registro ("sync_documento:<id>"). Los pasos leen el
registro al correr, así que dos cambios seguidos se mandan una sola vez con el
último estado; `token` evita borrar un cambio que llegó mientras se mandaba.
"""
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

from .candado_procesos import CandadoProcesos

COLECCION = "sync_pendientes"
# Pasos que se guardan: solo reciben ids (y las respuestas de un documento borrado).
PASOS = ("sync_personal_a_cliente", "sync_documento", "sync_decision_documento", "sync_recalcular",
         "sync_recalcular_contrato", "sync_recalcular_relacion",
         "sync_compartir_relacion", "sync_documentos_relacion")
_VUELTA = CandadoProcesos("sync_cola")  # un solo worker da la vuelta

CADA = 600  # segundos entre vueltas de sync_retomar
ESPERA_MAX = timedelta(hours=6)
VIVE = timedelta(days=30)  # después se descarta y queda en el log
MAX_FALLOS_POR_VUELTA = 3  # cada uno puede tardar 180 s


class ColaSyncMixin:
    """Usa `_sync_seguro` y `_SYNC_FILA` de contratistas_sync."""

    def _cola(self):
        if "_sync_cola" not in self.__dict__:
            self.__dict__["_sync_cola"] = self.net.get_collections(collection=COLECCION)
        return self.__dict__["_sync_cola"]

    def _cola_anotar(self, fn, args, kw):
        """Guarda el paso y regresa su clave. None si no es de los que se guardan o
        no se pudo: entonces corre solo en memoria."""
        nombre = getattr(fn, "__name__", "")
        if nombre not in PASOS or getattr(fn, "__self__", None) is not self:
            return None
        clave = ":".join([nombre, *map(str, args)])
        ahora = datetime.utcnow()
        try:
            self._cola().replace_one({"_id": clave}, {
                "paso": nombre, "args": [str(x) for x in args], "kw": kw, "token": uuid.uuid4().hex,
                "creado": ahora, "proximo": ahora, "intentos": 0}, upsert=True)
        except Exception as e:  # noqa: BLE001
            print(f"[sync] {clave} no se pudo guardar en la cola: {e}", flush=True)
            return None
        return clave

    def _cola_correr(self, clave, reintentos=False, si_toca=False):
        """Corre un paso guardado (con la fila tomada). Solo se borra si se mandó o la
        otra cuenta lo rechazó; True si falló por otra cosa y quedó para después.
        `si_toca`: nada si otro hilo ya lo intentó y lo dejó para más tarde."""
        p = self._cola().find_one({"_id": clave, **({"proximo": {"$lte": datetime.utcnow()}} if si_toca else {})})
        if not p:  # otro hilo ya lo mandó, con este mismo cambio incluido
            return False
        res = self._sync_seguro(getattr(self, p["paso"]), *p["args"], reintentos=reintentos, **(p.get("kw") or {}))
        este = {"_id": clave, "token": p["token"]}
        ahora = datetime.utcnow()
        pasajero = isinstance(res, dict) and res.get("pasajero")
        if pasajero and ahora - p["creado"] < VIVE:
            n = p["intentos"] + 1
            espera = min(timedelta(seconds=CADA) * 2 ** min(n - 1, 10), ESPERA_MAX)
            self._cola().update_one(este, {"$set": {"intentos": n, "proximo": ahora + espera,
                                                    "error": str(res.get("error"))[:300]}})
            return True
        if pasajero:
            print(f"[sync] {clave} se descarta después de {p['intentos'] + 1} intentos", flush=True)
        self._cola().delete_one(este)
        return bool(pasajero)

    def sync_retomar(self):
        """Manda lo que quedó en la cola y ya toca. Regresa cuántos pasos corrió."""
        from .contratistas_sync import PAUSA_CUADRE, _SYNC_FILA

        if not getattr(self, "CONEXIONES_FORM", None) or not _VUELTA.acquire(blocking=False):
            return 0
        try:
            return self._cola_vuelta(_SYNC_FILA, PAUSA_CUADRE)
        finally:
            _VUELTA.release()

    def _cola_vuelta(self, fila, pausa):
        listos = [p["_id"] for p in self._cola().find({"proximo": {"$lte": datetime.utcnow()}}, {"_id": 1})
                  .sort([("intentos", 1), ("creado", 1)])]
        corridos = fallos = 0
        for clave in listos:
            time.sleep(pausa)
            with fila:
                fallos += self._cola_correr(clave, si_toca=True)
            corridos += 1
            if fallos >= MAX_FALLOS_POR_VUELTA:
                break
        if corridos:
            print(f"[sync] cola: {corridos} de {len(listos)} paso(s) retomados, {fallos} siguen pendientes", flush=True)
        return corridos

    def sync_vigilar_cola(self):
        """Al arrancar Sanic: retoma la cola cada CADA segundos en un hilo propio. En
        una máquina de desarrollo no: apunta a cuentas reales con código sin publicar."""
        if os.environ.get("USE_LOCAL_SETTINGS", "").strip().lower() in ("1", "true", "yes"):
            return None

        def vueltas():
            while True:
                try:
                    self.sync_retomar()
                except Exception as e:  # noqa: BLE001
                    print(f"[sync] la cola no se pudo retomar: {e}", flush=True)
                time.sleep(CADA)

        hilo = threading.Thread(target=vueltas, daemon=True, name="sync_cola")
        hilo.start()
        return hilo

# -*- coding: utf-8 -*-
"""QR temporal del empleado de un contratista (2612-1868).

El QR dice quién es y cuándo se generó, firmado: `EMP:<id>.<momento>.<firma>`.
Cada cliente decide cuántas horas lo acepta (`qr_vigencia_horas` en su empresa
propia; vacío = apagado, y entonces también sirve el QR fijo de siempre).

Lo genera la cuenta del contratista y lo lee la caseta del cliente, que es otra
cuenta. Por eso la firma es Ed25519: la llave privada sale de la APIKEY de quien
genera y nunca viaja; el cliente pide la pública por la conexión (ping) la primera
vez y la guarda. Con ella puede comprobar un QR, no fabricarlo.

Solo lleva mayúsculas, números, ":" y ".": el QR queda menos denso y lo leen bien
los lectores que escriben como teclado.
"""
import base64
import hashlib
import threading
import time

from .contratistas_contratos import opt

QR_PREFIJO_EMPLEADO = "EMP:"
VIGENCIA_QR_MAX = 720  # horas (30 días)
ADELANTO_MAX = 300  # segundos que puede ir adelantado el reloj de la otra cuenta
RELEER_LLAVE = 3600  # si la firma no pasa, la llave se vuelve a pedir una vez por hora
VIDA_LLAVE = 24 * 3600  # y aunque pase, cada día
GRACIA_LLAVE = 3 * VIDA_LLAVE  # lo más que se usa si la otra cuenta no responde
ESPERA_LLAVE = 25  # segundos que espera la caseta por una llave que no tiene
REINTENTO_LLAVE = 120  # si falló, no se vuelve a pedir antes
COLECCION_LLAVES = "sync_llaves"

_CANDADO = threading.Lock()
_B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _base36(n):
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = _B36[r] + out
    return out or "0"


def id_de_qr(qr):
    """Id del empleado a partir del QR (con o sin prefijo, por si se teclea a mano)."""
    qr = str(qr or "").strip()
    if not qr.upper().startswith(QR_PREFIJO_EMPLEADO):
        return qr
    cuerpo = qr[len(QR_PREFIJO_EMPLEADO):]
    return cuerpo.split(".")[0].lower() if "." in cuerpo else cuerpo


def _llave_privada(apikey):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if not apikey:  # si no, cualquiera podría firmar con una llave conocida
        raise ValueError("La cuenta no tiene APIKEY: no se puede firmar el QR.")
    return Ed25519PrivateKey.from_private_bytes(hashlib.sha256(f"clave10-qr:{apikey}".encode()).digest())


def llave_publica(apikey):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return _llave_privada(apikey).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def qr_firmado(empleado_id, apikey, ahora=None):
    texto = f"{str(empleado_id).upper()}.{_base36(int(ahora if ahora is not None else time.time()))}"
    firma = base64.b32encode(_llave_privada(apikey).sign(texto.encode())).decode().rstrip("=")
    return f"{QR_PREFIJO_EMPLEADO}{texto}.{firma}"


def momento_de_qr(qr):
    """Segundos (epoch) en que se generó, o None si es un QR fijo."""
    partes = str(qr or "").strip().upper().split(".")
    if len(partes) != 3:
        return None
    try:
        return int(partes[1], 36)
    except ValueError:
        return None


def firma_valida(qr, llave):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    partes = str(qr or "").strip().upper()[len(QR_PREFIJO_EMPLEADO):].split(".")
    if len(partes) != 3:
        return False
    try:
        firma = base64.b32decode(partes[2] + "=" * (-len(partes[2]) % 8))
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(llave)).verify(firma, ".".join(partes[:2]).encode())
        return True
    except (InvalidSignature, ValueError):
        return False


class QrTemporalMixin:
    """Se mezcla en Accesos junto con AccesoContratistasMixin y SyncContratosMixin."""

    # ---------------------------------------------------------- configuración

    def get_vigencia_qr(self):
        """Horas que la caseta de esta cuenta acepta el QR de un empleado; None = sin límite."""
        propia = self.ctr_empresa_propia() if getattr(self, "EMPRESAS_FORM", None) else None
        try:
            horas = int(((propia or {}).get("answers") or {}).get(self.ctr_f["empresas"]["qr_vigencia_horas"]))
        except (TypeError, ValueError):
            horas = None
        return {"horas": horas if horas and 1 <= horas <= VIGENCIA_QR_MAX else None}

    def set_vigencia_qr(self, horas):
        """Guarda las horas en la empresa propia (None o vacío = apagado)."""
        if horas in (None, "", "null"):
            horas = None
        else:
            try:
                horas = int(horas)
            except (TypeError, ValueError):
                self._acc_error("Las horas deben ser un número.")
            if not 1 <= horas <= VIGENCIA_QR_MAX:
                self._acc_error(f"Las horas deben estar entre 1 y {VIGENCIA_QR_MAX}.")
        propia = self.ctr_empresa_propia() if getattr(self, "EMPRESAS_FORM", None) else None
        if not propia:
            self._acc_error("La cuenta no tiene su empresa propia dada de alta en Contratistas.", 409)
        if self.ctr_empresa_activa_id() != str(propia["_id"]):
            self._acc_error("Solo la empresa de la cuenta puede cambiar la vigencia del QR.", 403)
        a = dict(propia.get("answers") or {})
        a.pop(self.ctr_f["empresas"]["qr_vigencia_horas"], None)
        if horas:
            a[self.ctr_f["empresas"]["qr_vigencia_horas"]] = horas
        self._ctr_patch(self.EMPRESAS_FORM, str(propia["_id"]), a, "set_vigencia_qr")
        if horas:
            self._qr_pedir_llaves()
        return {"horas": horas}

    # ----------------------------------------------------------------- llaves

    def qr_llave_publica(self):
        return llave_publica(self.settings.config.get("APIKEY"))

    def _qr_llaves(self):
        if "_qr_cr_llaves" not in self.__dict__:
            self.__dict__["_qr_cr_llaves"] = self.net.get_collections(collection=COLECCION_LLAVES)
        return self.__dict__["_qr_cr_llaves"]

    def _qr_conexion_de(self, empleado_id):
        """Conexión con la cuenta del contratista dueño del empleado, o None si trabaja
        dentro de esta cuenta."""
        rec = self._acc_empleado(empleado_id) or {}
        duena = str((rec.get("answers") or {}).get(self.ctr_f["empleados"]["empresa_id"]) or "")
        propia = self.ctr_empresa_propia() or {}
        if not duena or duena == str(propia.get("_id") or ""):
            return None
        fr = self.ctr_f["relaciones_entre_empresas"]
        rel = self._ctr_find(self.RELACIONES_FORM, {f"answers.{fr['cliente_id']}": str(propia.get("_id") or ""),
                                                    f"answers.{fr['contratista_id']}": duena}, one=True)
        return self.sync_conexion(str(rel["_id"]), "Cliente", ("Aceptada", "Suspendida")) if rel else None

    def _qr_firma_valida(self, qr, empleado_id):
        """¿Lo firmó quien debe? La cuenta del contratista si está conectada (ahí no vale la
        firma de esta), o esta cuenta si el contratista trabaja dentro de ella. La llave
        guardada se vuelve a pedir cada día, o si la firma no pasa (allá pudo cambiar la
        APIKEY). Lanza excepción si no la pudo pedir y no hay una guardada."""
        con = self._qr_conexion_de(empleado_id)
        if not con:
            return firma_valida(qr, self.qr_llave_publica())
        clave = str(con["_id"])
        guardada = self._qr_llaves().find_one({"_id": clave}) or {}
        edad = time.time() - (guardada.get("leida") or 0)
        pasa = bool(guardada.get("llave")) and firma_valida(qr, guardada["llave"])
        if (con.get("answers") or {}).get(self.ctr_f["conexiones_entre_cuentas"]["estado"]) == opt("Suspendida"):
            return pasa  # suspendida: no se le habla a la otra cuenta, pero tampoco firma esta
        if edad < (VIDA_LLAVE if pasa else RELEER_LLAVE):
            return pasa
        if pasa and edad < GRACIA_LLAVE:  # la fila de la caseta no espera: se renueva aparte
            self._qr_pedir_llave(con)
            return True
        error = self._qr_pedir_llave(con, esperar=ESPERA_LLAVE)
        nueva = self._qr_llaves().find_one({"_id": clave}) or {}
        if nueva.get("leida") != guardada.get("leida"):
            return firma_valida(qr, nueva["llave"])
        if guardada.get("llave") and edad < GRACIA_LLAVE:
            return pasa
        raise error or RuntimeError("la otra cuenta no respondió a tiempo")

    def _qr_pedir_llaves(self):
        """Al prender la vigencia: pide de una vez la llave de cada contratista conectado,
        para que no falle el primer QR que lea la caseta."""
        if not getattr(self, "CONEXIONES_FORM", None):
            return
        fx = self.ctr_f["conexiones_entre_cuentas"]
        for con in self._ctr_find(self.CONEXIONES_FORM, {f"answers.{fx['rol_local']}": opt("Cliente"),
                                                         f"answers.{fx['estado']}": opt("Aceptada")}):
            self._qr_pedir_llave(con)

    def _qr_pedir_llave(self, con, esperar=0):
        """Pide la llave en un hilo, uno por conexión, y la guarda aunque ya nadie la
        espere: la otra cuenta puede tardar minutos y Sanic corta a los 60 s. Regresa el
        error si terminó mal; el mismo durante unos minutos, para no insistir por cada QR."""
        clave = str(con["_id"])
        with _CANDADO:
            p = self.__dict__.setdefault("_qr_pedidos", {}).get(clave)
            if not p or (not p["hilo"].is_alive() and time.time() - p["cuando"] > REINTENTO_LLAVE):
                p = {"cuando": time.time(), "error": None}
                p["hilo"] = threading.Thread(target=self._qr_guardar_llave, args=(con, p), daemon=True)
                self.__dict__["_qr_pedidos"][clave] = p
                p["hilo"].start()
        p["hilo"].join(esperar)
        return p["error"]

    def _qr_guardar_llave(self, con, pedido):
        try:
            llave = (self.sync_llamar(con, "ping", {}) or {}).get("qr_llave")
            if not llave:
                raise RuntimeError("la cuenta del contratista tiene una versión que no firma sus QR")
            self._qr_llaves().replace_one({"_id": str(con["_id"])}, {"llave": llave, "leida": time.time()}, upsert=True)
        except Exception as e:  # noqa: BLE001
            print(f"[caseta] no se pudo pedir la llave del QR: {e}", flush=True)
            pedido["error"] = e
            if getattr(e, "status", None) in (401, 403):  # nos quitó el acceso: su llave ya no vale
                self._qr_llaves().delete_one({"_id": str(con["_id"])})

    # ----------------------------------------------------------------- caseta

    def _qr_motivo_rechazo(self, qr, empleado_id):
        """Por qué la caseta no acepta este QR, o None. Sin vigencia configurada, siempre None."""
        horas = self.get_vigencia_qr()["horas"]
        if not horas:
            return None
        momento = momento_de_qr(qr)
        if momento is None:
            return "Este código QR es fijo y aquí ya no se acepta: hay que mostrar uno generado hoy."
        edad = time.time() - momento
        try:
            valida = self._qr_firma_valida(qr, empleado_id)
        except Exception as e:  # noqa: BLE001
            print(f"[caseta] no se pudo comprobar el QR del empleado {empleado_id}: {e}", flush=True)
            return "No se pudo comprobar el código QR con la cuenta del contratista. Intenta de nuevo."
        if not valida or edad < -ADELANTO_MAX:
            return "El código QR no es válido: hay que generar uno nuevo."
        if edad > horas * 3600:
            return f"El código QR ya venció (dura {horas} h): hay que generar uno nuevo."
        return None

    def _qr_evaluar(self, ev, qr):
        """`empleado_puede_entrar` más el QR. Un QR rechazado no lo autoriza el guardia.
        Solo aplica a empleados de contratistas."""
        if not ev.get("es_contratista"):
            return ev
        motivo = self._qr_motivo_rechazo(qr, id_de_qr(qr))
        if not motivo:
            return ev
        return {**ev, "permitido": False, "autorizable": False, "motivos": [motivo] + list(ev.get("motivos") or []),
                "motivos_bloqueantes": [motivo] + list(ev.get("motivos_bloqueantes") or [])}

# -*- coding: utf-8 -*-
"""Candado que vale para todos los procesos del contenedor.

Sanic corre varios workers (WORKERS, 4 por default) y cada uno es un proceso: un
threading.Lock solo frena dentro del suyo. Este usa flock sobre un archivo
temporal, así que dos workers no toman el mismo candado a la vez. Si el proceso
muere, el sistema lo suelta solo.
"""
import fcntl
import os
import tempfile
import threading


class CandadoProcesos:
    """acquire/release como threading.Lock; se puede soltar desde otro hilo."""

    def __init__(self, nombre):
        self.ruta = os.path.join(tempfile.gettempdir(), f"clave10_{nombre}.lock")
        self._hilos = threading.Lock()
        self._fd = None

    def acquire(self, blocking=True):
        if not self._hilos.acquire(blocking=blocking):
            return False
        fd = None
        try:
            fd = os.open(self.ruta, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(fd)
            self._hilos.release()
            return False
        except BaseException:
            if fd is not None:
                os.close(fd)
            self._hilos.release()
            raise
        self._fd = fd
        return True

    def release(self):
        if self._fd is None:
            raise RuntimeError("El candado no está tomado.")
        fd, self._fd = self._fd, None
        os.close(fd)  # al cerrar el archivo se suelta el flock
        self._hilos.release()

    def locked(self):
        """Si lo tiene este proceso (de los demás solo se sabe al intentar tomarlo)."""
        return self._fd is not None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()

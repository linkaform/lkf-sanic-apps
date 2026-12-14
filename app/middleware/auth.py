#!/usr/local/bin/python
# coding: utf-8
# middlewares/auth.py
import logging
import os
import sys
import warnings

# Puerto de sanic: main.py escucha en él y dispatch() lo usa para que los scripts
# *_sdk.py le hablen a su propio servidor. Un solo valor por defecto (8010, la
# familia 10) para que los dos no se desalineen; con PORT definido manda PORT.
# OJO: el 8080 es el backend de LinkaForm, no sanic.
SANIC_PORT = int(os.getenv('PORT', 8010))

# linkaform_api importa couchdb, que emite un UserWarning de pkg_resources al
# importarse. Los scripts *_sdk.py corren como subprocess y el runner de
# produccion trata cualquier escritura a stderr como fallo (success=False,
# HTTP 400) aunque el stdout traiga la respuesta correcta. Debe ir antes de
# importar linkaform_api.
warnings.filterwarnings('ignore', category=UserWarning, module='couchdb')

import requests
import simplejson
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from sanic import Sanic
from sanic.request import Request
from sanic.response import json

from linkaform_api.jwt_utils import decode_jwt_token
from linkaform_api.request_context import set_current_user, clear_current_user

logger = logging.getLogger(__name__)


class ConnectionClient(object):
    """Mismo patron de retry de conexion que linkaform_api/network.py
    (ConnectionClient) -- reintenta a nivel de conexion (timeouts, connection
    refused) con backoff exponencial, no reintenta por status code de la
    respuesta. Util aqui porque dispatch() llama a las propias rutas de este
    proceso Sanic, y justo despues de que el backend recrea el contenedor la
    primera peticion puede llegar antes de que el server termine de
    levantar."""

    def __init__(self, retries=9, backoff_factor=0.1):
        self.session = requests.Session()
        retry_strategy = Retry(
            total=retries,
            status_forcelist=None,
            status=0,
            allowed_methods=['GET', 'HEAD', 'OPTIONS', 'POST', 'PUT', 'PATCH', 'DELETE'],
            backoff_factor=backoff_factor,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

    def get(self, url, params=None, **kwargs):
        return self.session.get(url, params=params, **kwargs)

    def post(self, url, json=None, **kwargs):
        print('url....', url)
        return self.session.post(url, json=json, **kwargs)

    def put(self, url, json=None, **kwargs):
        return self.session.put(url, json=json, **kwargs)

    def delete(self, url, params=None, **kwargs):
        return self.session.delete(url, params=params, **kwargs)


# Singleton a nivel de modulo: se reusa la misma session (y su pool de
# conexiones) entre llamadas a dispatch(), igual que el resto de la
# arquitectura Sanic mantiene sus dependencias "calientes" entre requests.
_connection_client = ConnectionClient()


def setup_auth(app: Sanic):
    @app.middleware("request")
    async def validate_api_key(request: Request):
        # ejemplo ultra-simple
        expected = app.config.get("API_KEY")
        received = request.headers.get("X-API-KEY")
        if expected and expected != received:
            return json({"error": "Unauthorized"}, status=401)
        auth_header = request.headers.get("Authorization")
        user = {}
        if auth_header:
            try:
                user = decode_jwt_token(auth_header)
            except Exception as e:
                # JWT invalido/expirado: no tumba el request -- hoy ninguna
                # ruta depende de auth por JWT, y forzar 401 aqui seria un
                # cambio de comportamiento global no pedido (rompería health
                # checks y rutas protegidas solo por X-API-KEY).
                logger.warning("JWT invalido/expirado en %s: %s", request.path, e)
                user = {}
        set_current_user(user, raw_jwt=auth_header)

    @app.middleware("response")
    async def clear_user_context(request: Request, response):
        # Defensa en profundidad: el middleware de request de arriba ya
        # vuelve a llamar set_current_user() en cada request nueva; esto solo
        # evita dejar basura si algun path de error lo saltara.
        clear_current_user()



def get_jwt_from_api_key(api_key):
    """
    Intercambia un API key por un JWT valido usando el mecanismo ya existente
    en linkaform_api (utils.Cache.get_jwt -> network.login). Es el equivalente
    a instanciar la clase de un modulo con use_api=True en el sistema legacy:
    en vez de requerir el JWT de un usuario logeado, se autentica con el
    API key de la cuenta (que el cliente puede elegir por llamada).
    """
    import warnings
    # linkaform_api importa couchdb, que en este proceso (subprocess fresco del
    # CLI wrapper, no el proceso persistente de Sanic) emite un UserWarning de
    # pkg_resources en cada invocacion -- el runner de Django trata cualquier
    # escritura a stderr como fallo (success=False, HTTP 400) aunque la
    # respuesta sea correcta.
    warnings.filterwarnings('ignore', category=UserWarning, module='couchdb')
    from linkaform_api import settings, utils
    lkf_api = utils.Cache(settings)
    return lkf_api.get_jwt(api_key=api_key)


def dispatch_with_api_key(end_point, api_key, module='accesos', params={}, method='get', **kwargs):
    """
    Igual que dispatch(), pero en vez de reusar el jwt del payload original
    (kwargs['jwt']/kwargs['Bearer']), lo reemplaza por uno obtenido a partir
    del API key indicado. Util para scripts que antes se ejecutaban con
    use_api=True.
    """
    jwt = get_jwt_from_api_key(api_key)
    kwargs = {k: v for k, v in kwargs.items() if k not in ('jwt', 'Bearer')}
    kwargs['jwt'] = f"Bearer {jwt}"
    return dispatch(end_point, module=module, params=params, method=method, **kwargs)


def console_run(sys_module):
    """
    Imprime el comando python para reproducir a mano la llamada actual del
    script (sys_module.argv[0..2]). Antes se copiaba/pegaba en cada script
    standalone de items/scripts/*/*.py; ahora vive aqui una sola vez.
    """
    argv = sys_module.argv
    print(f"python {argv[0].split('/')[-1]} '{argv[1]}' '{argv[2]}'")


def _print_trace(response):
    """Vuelca a stdout el traceback que sanic manda en un error: el runner lo
    regresa a LinkaForm en `log` y el desarrollador ve el error completo."""
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except ValueError:
        return
    if isinstance(body, dict) and body.get('traceback'):
        print(f"--- traceback sanic [request_id={body.get('request_id')}] "
              f"HTTP {response.status_code} ---\n{body['traceback']}")


def raise_for_error(response):
    """Si sanic respondio un error (>= 400) lo relanza como excepcion.

    Sin esto el script escribe el cuerpo del error en stdout, el runner lo toma
    como exito (HTTP 200 / success: true) y el front dice "guardado" sin haber
    guardado nada. Con la excepcion, el traceback termina en stderr como
    `Exception: {"exception": {...}}`, que el runner (y el mini-back) regresan
    como success: false / error.exception, igual que un LKFException de addons.
    """
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {'msg': [str(body)]}
    exception = body.get('exception') if isinstance(body.get('exception'), dict) else body
    # El traceback ya lo volco _print_trace en stdout (llega al log); no se manda
    # al front dentro de la excepcion.
    exception = {k: v for k, v in exception.items() if k not in ('traceback', 'request_id')}
    exception.setdefault('title', 'Error')
    exception.setdefault('msg', [str(exception.get('error') or response.text[:300]
                                     or 'HTTP %s' % response.status_code)])
    exception.setdefault('status_code', response.status_code)
    raise Exception(simplejson.dumps({'exception': exception}))


def dispatch(end_point, module='accesos', params={}, method='get', raise_errors=True, **kwargs):
    """Llama a la ruta /<module>/<end_point> de este mismo sanic.

    Con status >= 400 lanza (raise_for_error): el script termina con error y el
    front recibe success: false. raise_errors=False regresa la respuesta cruda
    para el script que quiera revisar el status por su cuenta.
    """
    headers = {
        'Authorization': kwargs.get('jwt',kwargs.get('Bearer')),
        'Content-Type': 'application/json',
        'X-LKF-Trace': '1',
        # Lo reenvia Sanic en sus peticiones a Linkaform (ver main.py).
        'X-Clave10-Script-Name': os.path.basename(sys.argv[0]),
        'X-Clave10-Script-Option': end_point,
    }
    url = f"http://0.0.0.0:{SANIC_PORT}/{module}/{end_point}"
    print('url', url)
    if method == 'get':
        response = _connection_client.get(url, params=params, headers=headers)
    elif method == 'post':
        response = _connection_client.post(url, json=params, headers=headers)
    elif method == 'put':
        response = _connection_client.put(url, json=params, headers=headers)
    elif method == 'delete':
        response = _connection_client.delete(url, params=params, headers=headers)
    else:
        response = _connection_client.get(url, params=params, headers=headers)
    _print_trace(response)
    if raise_errors:
        raise_for_error(response)
    return response
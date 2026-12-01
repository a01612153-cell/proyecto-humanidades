"""
Servidor web del chatbot. Reutiliza las funciones de Humanidades.py (Pasos 1 a 4)
y entrega la interfaz que está en la carpeta web/.

Para abrirlo:  python servidor.py   (y entrar a http://127.0.0.1:8510)
En Render se publica con render.yaml (ver README.md).
"""

import json
import logging
import os
import queue
import random
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
os.chdir(BASE)  # para que siempre encuentre .env y credenciales.json

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, Response, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from starlette.middleware.trustedhost import TrustedHostMiddleware  # noqa: E402

import Humanidades as h  # noqa: E402

registro = logging.getLogger("uvicorn.error")

RELEER_CADA = 12 * 60 * 60   # segundos: el Sheet y Drive se vuelven a leer cada 12 horas
MAX_CONVERSACIONES = 200     # al pasar el límite se olvida la menos usada
MAX_IMAGENES = 100           # imágenes guardadas en memoria

# Límites para la versión pública (se pueden cambiar con variables de entorno)
LIMITE_POR_PERSONA = int(os.getenv("LIMITE_POR_PERSONA", "20"))  # preguntas por persona al día
LIMITE_DIARIO = int(os.getenv("LIMITE_DIARIO", "300"))           # preguntas de todos al día
CONVERSACIONES_POR_HORA = 30   # partes nuevos por persona en una hora
PREGUNTAS_POR_PARTE = 40       # para que el historial no crezca sin fin
PAUSA_ACTUALIZAR = 5 * 60      # segundos entre dos "Actualizar expedientes"
ZONA = ZoneInfo("America/Mexico_City")

# Render define RENDER=true y el dominio público de la app
EN_RENDER = os.getenv("RENDER") == "true"
HOSTS = ["127.0.0.1", "localhost", "testserver"]
HOSTS += [x.strip() for x in os.getenv("HOSTS_PERMITIDOS", "").split(",") if x.strip()]
if os.getenv("RENDER_EXTERNAL_HOSTNAME"):
    HOSTS.append(os.getenv("RENDER_EXTERNAL_HOSTNAME"))

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=HOSTS)


@app.middleware("http")
async def cabeceras_seguras(peticion, siguiente):
    respuesta = await siguiente(peticion)
    respuesta.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:"
    respuesta.headers["X-Content-Type-Options"] = "nosniff"
    if not peticion.url.path.endswith(".woff2"):
        respuesta.headers.setdefault("Cache-Control", "no-cache")
    return respuesta


# ------------------------------------------------------------
# Límites de uso
# ------------------------------------------------------------
def ip_de(peticion):
    """IP del visitante. En Render las visitas pasan por Cloudflare, que pone la
    IP real en CF-Connecting-IP y borra la que mande el visitante. Si no está,
    se usa el último valor de X-Forwarded-For, que agrega el proxy. En local
    esas cabeceras se ignoran porque cualquiera podría inventarlas."""
    if EN_RENDER or os.getenv("DETRAS_DE_PROXY") == "1":
        cloudflare = peticion.headers.get("cf-connecting-ip", "").strip()
        if cloudflare:
            return cloudflare
        reenviada = peticion.headers.get("x-forwarded-for", "")
        if reenviada.strip():
            return reenviada.split(",")[-1].strip()
    return peticion.client.host if peticion.client else "desconocida"


def hoy():
    return datetime.now(ZONA).date()


class Cupos:
    """Cuenta las preguntas del día, por persona y en total. Vive en memoria:
    si la app se reinicia, la cuenta empieza de nuevo."""

    def __init__(self):
        self.candado = threading.Lock()
        self.dia = None
        self.por_persona = {}
        self.total = 0

    def _al_dia(self):
        if self.dia != hoy():
            self.dia, self.por_persona, self.total = hoy(), {}, 0

    def restantes(self, ip):
        with self.candado:
            self._al_dia()
            return max(0, min(LIMITE_POR_PERSONA - self.por_persona.get(ip, 0),
                              LIMITE_DIARIO - self.total))

    def tomar(self, ip):
        """Aparta una pregunta y regresa cuántas le quedan, o lanza el error 429."""
        with self.candado:
            self._al_dia()
            if self.por_persona.get(ip, 0) >= LIMITE_POR_PERSONA:
                raise HTTPException(429, "Ya hizo todas sus preguntas de hoy. Vuelva mañana, civil.")
            if self.total >= LIMITE_DIARIO:
                raise HTTPException(429, "El archivo cerró por hoy: se alcanzó el límite de preguntas. Vuelva mañana, civil.")
            self.por_persona[ip] = self.por_persona.get(ip, 0) + 1
            self.total += 1
            return min(LIMITE_POR_PERSONA - self.por_persona[ip], LIMITE_DIARIO - self.total)

    def devolver(self, ip, dia):
        """Regresa la pregunta si Gemini falló (solo si sigue siendo el mismo día)."""
        with self.candado:
            if self.dia == dia and self.por_persona.get(ip, 0) > 0:
                self.por_persona[ip] -= 1
                self.total -= 1


cupos = Cupos()
_partes_por_ip = {}  # ip -> horas en que abrió partes nuevos
_candado_partes = threading.Lock()


def registrar_parte(ip):
    ahora = time.monotonic()
    with _candado_partes:
        for clave in [c for c, v in _partes_por_ip.items() if not v or ahora - v[-1] > 3600]:
            del _partes_por_ip[clave]  # olvida a quien no ha vuelto en una hora
        horas = _partes_por_ip.setdefault(ip, deque())
        while horas and ahora - horas[0] > 3600:
            horas.popleft()
        if len(horas) >= CONVERSACIONES_POR_HORA:
            raise HTTPException(429, "Abrió demasiados partes en poco tiempo. Intente en un rato.")
        horas.append(ahora)


# ------------------------------------------------------------
# Datos del Sheet y de Drive (en caché)
# ------------------------------------------------------------
class Archivo:
    """Foto de los datos en un momento. Al actualizar se crea otra completa."""

    def __init__(self):
        h.validar_configuracion()
        self.personaje = h.cargar_personajes(h.NOMBRE_HOJA)[0]  # primera fila del Sheet
        self.fichas = h.cargar_fichas(h.NOMBRE_HOJA)
        self.lugares = h.cargar_lugares(h.NOMBRE_HOJA)
        imagenes = h.cargar_imagenes(h.NOMBRE_HOJA)
        try:
            self.escaneos = h.listar_escaneos()
        except Exception as e:  # sin acceso a la carpeta: funciona igual, sin imágenes
            registro.warning("No se pudo leer la carpeta de escaneos: %s", type(e).__name__)
            self.escaneos = {}
        self.cliente = h.crear_cliente_gemini(h.GEMINI_API_KEY)
        self.imagenes = [h.buscar_imagenes(f, imagenes, self.escaneos) for f in self.fichas]
        self.voz = h.cargar_voz(h.NOMBRE_HOJA)
        self.prompt = h.construir_prompt(self.personaje, self.fichas, self.lugares, self.voz)
        # Si la bala habla como la versión oficial, toda respuesta lleva una nota que la contrasta
        self.con_nota = bool(self.personaje.get("version_oficial"))
        self.numero_por_nombre = {h.normalizar(f["nombre"]): n for n, f in enumerate(self.fichas)}
        self.version = uuid.uuid4().hex[:8]
        self.leido = time.monotonic()

    def ficha_publica(self, n):
        ficha = self.fichas[n]
        return {
            "n": n,
            "nombre": ficha["nombre"],
            "imagenes": [
                {**{c: v for c, v in imagen.items() if c != "id"},
                 "url": f"/api/fichas/{n}/imagenes/{k}?v={self.version}"}
                for k, imagen in enumerate(self.imagenes[n])
            ],
            "datos": datos_visibles(ficha),
        }


def datos_visibles(registro):
    return [[campo.replace("_", " "), valor] for campo, valor in registro.items()
            if campo not in ("nombre", "imagen", "coordenadas")]


def coordenadas(lugar):
    """Convierte "19.4514, -99.1371" en [latitud, longitud], o None si no se entiende."""
    try:
        latitud, longitud = (float(x) for x in lugar.get("coordenadas", "").split(","))
    except ValueError:
        return None
    return [latitud, longitud] if abs(latitud) < 90 and abs(longitud) <= 180 else None


_archivo = None
_candado_archivo = threading.Lock()
_imagenes = OrderedDict()
_candado_imagenes = threading.Lock()


def obtener_archivo(releer=False):
    global _archivo
    with _candado_archivo:
        if releer or _archivo is None or time.monotonic() - _archivo.leido > RELEER_CADA:
            try:
                _archivo = Archivo()
            except SystemExit as e:  # errores de configuración de Humanidades.py
                raise HTTPException(503, str(e))
            except Exception:
                registro.exception("No se pudieron leer los datos")
                raise HTTPException(503, "No se pudo leer la hoja de Google. Revisa la conexión y los permisos.")
            with _candado_imagenes:
                _imagenes.clear()
        return _archivo


def datos_del_parte(archivo):
    return {
        "nombre": archivo.personaje["nombre"],
        "fichas": [archivo.ficha_publica(n) for n in range(len(archivo.fichas))],
        "lugares": [{"nombre": lugar["nombre"], "coordenadas": coordenadas(lugar),
                     "datos": datos_visibles(lugar)} for lugar in archivo.lugares],
    }


def tipo_de_imagen(contenido):
    if contenido.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if contenido.startswith(b"\x89PNG"):
        return "image/png"
    if contenido.startswith(b"GIF8"):
        return "image/gif"
    if contenido[:4] == b"RIFF" and contenido[8:12] == b"WEBP":
        return "image/webp"
    return None


@app.get("/api/parte")
def parte():
    return datos_del_parte(obtener_archivo())


_ultima_actualizacion = None
_candado_actualizar = threading.Lock()


@app.post("/api/actualizar")
def actualizar():
    global _ultima_actualizacion
    with _candado_actualizar:
        ahora = time.monotonic()
        if _ultima_actualizacion is not None and ahora - _ultima_actualizacion < PAUSA_ACTUALIZAR:
            minutos = -(-(PAUSA_ACTUALIZAR - (ahora - _ultima_actualizacion)) // 60)
            raise HTTPException(429, f"Los expedientes se actualizaron hace poco. "
                                     f"Intente en {int(minutos)} min.")
        _ultima_actualizacion = ahora
    return datos_del_parte(obtener_archivo(releer=True))


@app.get("/api/fichas/{n}/imagenes/{k}")
def imagen(n: int, k: int, v: str):
    archivo = obtener_archivo()
    if v != archivo.version:  # los números pudieron cambiar al releer el Sheet
        raise HTTPException(410, "Los expedientes se actualizaron.")
    if not 0 <= n < len(archivo.fichas) or not 0 <= k < len(archivo.imagenes[n]):
        raise HTTPException(404, "Esa imagen no existe.")
    id_archivo = archivo.imagenes[n][k]["id"]
    with _candado_imagenes:
        contenido = _imagenes.get(id_archivo)
    if contenido is None:
        try:
            contenido = h.descargar_de_drive(id_archivo)
        except Exception:
            raise HTTPException(502, "No se pudo descargar la imagen.")
        with _candado_imagenes:
            _imagenes[id_archivo] = contenido
            while len(_imagenes) > MAX_IMAGENES:
                _imagenes.popitem(last=False)
    tipo = tipo_de_imagen(contenido)
    if not tipo:
        raise HTTPException(415, "El formato de la imagen no se puede mostrar.")
    return Response(contenido, media_type=tipo, headers={"Cache-Control": "private, max-age=43200"})


# ------------------------------------------------------------
# Conversaciones
# ------------------------------------------------------------
class Conversacion:
    def __init__(self, archivo):
        self.archivo = archivo      # conserva los datos con los que empezó
        self.historial = []         # lo que Gemini recuerda
        self.preguntas = 0
        self.ocupada = threading.Lock()


_conversaciones = OrderedDict()
_candado_conversaciones = threading.Lock()


@app.post("/api/conversacion")
def nueva_conversacion(peticion: Request):
    ip = ip_de(peticion)
    archivo = obtener_archivo()
    registrar_parte(ip)
    conversacion = Conversacion(archivo)
    clave = uuid.uuid4().hex
    with _candado_conversaciones:
        _conversaciones[clave] = conversacion
        while len(_conversaciones) > MAX_CONVERSACIONES:
            _conversaciones.popitem(last=False)
    return {"id": clave, "folio": f"68-{random.randint(1000, 9999)}", "restantes": cupos.restantes(ip)}


class Mensaje(BaseModel):
    conversacion: str
    texto: str = Field(min_length=1, max_length=4000)


class Cancelado(Exception):
    """La persona cerró la página o empezó otro parte."""


def visible(crudo):
    """Texto que ya se puede enseñar: sin marcas [[ANEXO: ...]] ni [[ARCHIVO: ...]],
    ni completas ni a medias."""
    return h.texto_visible(h.separar_marcas(crudo)[0]).rstrip("[").rstrip()


# Se usa si Gemini no escribe la nota: ninguna respuesta de la versión oficial sale sin contraste
NOTA_FIJA = ("La versión oficial no coincide con el registro documentado: el Ejército y elementos del "
             "Batallón Olimpia dispararon contra la multitud, el número de muertos nunca se ha "
             "establecido y en 2018 el Estado mexicano reconoció la masacre como un crimen de Estado.")


def generar(conversacion, texto, cola, cancelar, ip=None, restantes=None, dia=None):
    """Corre en un hilo: pone los eventos en la cola y termina con None.
    Si Gemini falla, la pregunta se devuelve al cupo de la persona."""
    archivo = conversacion.archivo

    def avisar(aviso):
        if cancelar.is_set():
            raise Cancelado
        cola.put({"tipo": "aviso", "texto": aviso})

    crudo = enviado = ""
    try:
        for pedazo in h.responder(archivo.cliente, archivo.prompt,
                                  conversacion.historial, texto, avisar=avisar):
            if cancelar.is_set():
                raise Cancelado
            if pedazo is h.REINICIAR:
                crudo = enviado = ""
                cola.put({"tipo": "reiniciar"})
                continue
            crudo += pedazo
            ahora = visible(crudo)
            if not ahora.startswith(enviado):
                cola.put({"tipo": "reiniciar"})
                enviado = ""
            if len(ahora) > len(enviado):
                cola.put({"tipo": "texto", "texto": ahora[len(enviado):]})
                enviado = ahora
        limpio, nombres, nota = h.separar_marcas(crudo)
        if archivo.con_nota:
            cola.put({"tipo": "archivo", "texto": nota or NOTA_FIJA})
        numeros = [archivo.numero_por_nombre.get(h.normalizar(nombre)) for nombre in nombres]
        anexos = [archivo.ficha_publica(n) for n in dict.fromkeys(numeros) if n is not None]
        cola.put({"tipo": "anexos", "fichas": anexos})
        cola.put({"tipo": "fin", "texto": limpio, "restantes": restantes})
    except Cancelado:
        pass
    except RuntimeError as e:  # responder() agotó los reintentos
        devolver(conversacion, ip, dia)
        cola.put({"tipo": "error", "texto": str(e), "restantes": cupos.restantes(ip)})
    except Exception as e:
        registro.exception("Error al contactar a Gemini")
        devolver(conversacion, ip, dia)
        codigo = getattr(e, "code", None)
        cola.put({"tipo": "error", "restantes": cupos.restantes(ip),
                  "texto": "No se pudo contactar a Gemini" + (f" (código {codigo})." if codigo else ".")})
    finally:
        conversacion.ocupada.release()
        cola.put(None)


def devolver(conversacion, ip, dia):
    conversacion.preguntas -= 1
    cupos.devolver(ip, dia)


@app.post("/api/mensaje")
def mensaje(datos: Mensaje, peticion: Request):
    ip = ip_de(peticion)
    texto = datos.texto.strip()
    if not texto:
        raise HTTPException(422, "Escribe una pregunta.")
    with _candado_conversaciones:
        conversacion = _conversaciones.get(datos.conversacion)
        if conversacion:
            _conversaciones.move_to_end(datos.conversacion)
    if not conversacion:
        raise HTTPException(404, "Este parte ya no existe. Abre uno nuevo.")
    if not conversacion.ocupada.acquire(blocking=False):
        raise HTTPException(409, "La unidad todavía está declarando.")
    try:
        if conversacion.preguntas >= PREGUNTAS_POR_PARTE:
            raise HTTPException(409, "Este parte ya es muy largo. Archívelo y abra uno nuevo.")
        dia = hoy()
        restantes = cupos.tomar(ip)
    except HTTPException:
        conversacion.ocupada.release()
        raise
    conversacion.preguntas += 1

    cola = queue.Queue()
    cancelar = threading.Event()
    threading.Thread(target=generar, args=(conversacion, texto, cola, cancelar, ip, restantes, dia),
                     daemon=True).start()

    def eventos():
        try:
            while (evento := cola.get()) is not None:
                yield json.dumps(evento, ensure_ascii=False) + "\n"  # un evento por línea
        finally:
            cancelar.set()

    return StreamingResponse(eventos(), media_type="application/x-ndjson")


# ------------------------------------------------------------
# Página
# ------------------------------------------------------------
@app.api_route("/", methods=["GET", "HEAD"])
def pagina():
    return FileResponse(BASE / "web" / "index.html")


app.mount("/web", StaticFiles(directory=BASE / "web"), name="web")


if __name__ == "__main__":
    import uvicorn

    # En Render escucha en todas las interfaces; en tu computadora, solo en ella
    host = os.getenv("HOST", "0.0.0.0" if EN_RENDER else "127.0.0.1")
    uvicorn.run(app, host=host, port=int(os.getenv("PORT", "8510")))

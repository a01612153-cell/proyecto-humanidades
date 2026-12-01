import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import servidor as s  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class Pruebas(unittest.TestCase):
    def setUp(self):
        s._archivo = None
        s._conversaciones.clear()
        s.cupos = s.Cupos()
        s._partes_por_ip.clear()
        s._ultima_actualizacion = None
        reemplazos = {
            "validar_configuracion": lambda: None,
            "cargar_personajes": lambda _: [{"nombre": "La bala", "epoca": "SECRETO"}],
            "cargar_fichas": lambda _: [{"nombre": "Ana Díaz", "rol": "x"}, {"nombre": "Luis"}],
            "listar_escaneos": lambda: {"ana diaz": "idsecreto", "ana diaz - retrato 1": "idsecreto2", "mapa": "idsecreto3"},
            "cargar_lugares": lambda _: [{"nombre": "Plaza", "coordenadas": "19.4, -99.1", "dudas": "una"},
                                         {"nombre": "Otro", "coordenadas": "x"}],
            "cargar_imagenes": lambda _: [
                {"archivo": "Ana Díaz.png", "persona": "Ana Díaz", "tipo": "ficha"},
                {"archivo": "Ana Díaz - retrato 1.png", "persona": "Ana Diaz", "tipo": "retrato"},
                {"archivo": "Mapa.png", "persona": "Ana Díaz", "tipo": "mapa"},
                {"archivo": "No existe.png", "persona": "Luis"}],
            "cargar_voz": lambda _: [],
            "crear_cliente_gemini": lambda _: None,
            "descargar_de_drive": lambda _: b"\xff\xd8\xff123",
        }
        for nombre, f in reemplazos.items():
            p = patch.object(s.h, nombre, f)
            p.start()
            self.addCleanup(p.stop)
        self.c = TestClient(s.app)

    def preguntar(self, responder):
        clave = self.c.post("/api/conversacion").json()["id"]
        with patch.object(s.h, "responder", responder):
            r = self.c.post("/api/mensaje", json={"conversacion": clave, "texto": "hola"})
        return clave, [json.loads(x) for x in r.text.splitlines()]

    def test_marca_partida_y_aviso(self):
        def falso(*a, avisar):
            avisar("espera")
            yield from ["Reporto [", "[ANE", "XO: ana diaz]", "]\nfin [", "[ANEXO: Nadie]]"]
        _, ev = self.preguntar(falso)
        self.assertEqual(ev[0], {"tipo": "aviso", "texto": "espera"})
        texto = "".join(e["texto"] for e in ev if e["tipo"] == "texto")
        self.assertNotIn("[", texto)
        self.assertEqual(ev[-1]["tipo"], "fin")
        self.assertIn("fin", ev[-1]["texto"])
        self.assertEqual([f["nombre"] for f in ev[-2]["fichas"]], ["Ana Díaz"])

    def test_reinicio(self):
        def falso(*a, avisar):
            yield "malo"
            yield s.h.REINICIAR
            yield "bueno"
        _, ev = self.preguntar(falso)
        self.assertEqual([e["tipo"] for e in ev], ["texto", "reiniciar", "texto", "anexos", "fin"])
        self.assertEqual(ev[-1]["texto"], "bueno")

    def test_error_libera_y_no_filtra(self):
        def falso(*a, avisar):
            raise ValueError("clave-privada")
            yield
        clave, ev = self.preguntar(falso)
        self.assertEqual(ev[-1]["tipo"], "error")
        self.assertNotIn("clave-privada", str(ev))
        self.assertFalse(s._conversaciones[clave].ocupada.locked())

    def test_memoria_separada(self):
        def falso(cliente, prompt, historial, mensaje, avisar):
            historial.append(mensaje)
            yield "ok"
        a, _ = self.preguntar(falso)
        b = self.c.post("/api/conversacion").json()["id"]
        self.assertEqual(s._conversaciones[a].historial, ["hola"])
        self.assertEqual(s._conversaciones[b].historial, [])

    def test_ocupada_inexistente_y_limites(self):
        clave = self.c.post("/api/conversacion").json()["id"]
        s._conversaciones[clave].ocupada.acquire()
        enviar = lambda i, t: self.c.post("/api/mensaje", json={"conversacion": i, "texto": t}).status_code
        self.assertEqual(enviar(clave, "x"), 409)
        self.assertEqual(enviar("no", "x"), 404)
        self.assertEqual(enviar(clave, "  "), 422)
        self.assertEqual(enviar(clave, "x" * 4001), 422)

    def test_imagenes_y_privacidad(self):
        r = self.c.get("/api/parte")
        self.assertNotIn("SECRETO", r.text)
        self.assertNotIn("idsecreto", r.text)
        imagenes = r.json()["fichas"][0]["imagenes"]
        self.assertEqual([i["tipo"] for i in imagenes], ["ficha", "retrato"])
        self.assertEqual(r.json()["fichas"][1]["imagenes"], [])
        self.assertEqual([x["coordenadas"] for x in r.json()["lugares"]], [[19.4, -99.1], None])
        ruta = imagenes[1]["url"]
        self.assertEqual(self.c.get(ruta).headers["content-type"], "image/jpeg")
        v = ruta.split("=")[1]
        self.assertEqual(self.c.get(f"/api/fichas/1/imagenes/0?v={v}").status_code, 404)
        self.assertEqual(self.c.get(f"/api/fichas/0/imagenes/-1?v={v}").status_code, 404)
        self.assertEqual(self.c.get("/api/fichas/0/imagenes/0?v=vieja").status_code, 410)
        for ruta in ("/.env", "/web/../.env", "/web/%2e%2e/.env", "/credenciales.json"):
            self.assertEqual(self.c.get(ruta).status_code, 404)

    def test_configuracion_y_fallo_al_actualizar(self):
        self.c.get("/api/parte")
        def falla():
            raise SystemExit("Faltan variables")
        with patch.object(s.h, "validar_configuracion", falla):
            r = self.c.post("/api/actualizar")
        self.assertEqual((r.status_code, r.json()["detail"]), (503, "Faltan variables"))
        self.assertEqual(self.c.get("/api/parte").status_code, 200)

    def activar_voz_oficial(self):
        bala = {"nombre": "La bala", "epoca": "x", "datos_clave": "REGISTRO REAL", "version_oficial": "DEFENSA PROPIA"}
        for nombre, f in (("cargar_personajes", lambda _: [bala]),
                          ("cargar_voz", lambda _: [{"pregunta": "¿Cómo te sientes?", "respuesta": "Orgulloso."}])):
            p = patch.object(s.h, nombre, f)
            p.start()
            self.addCleanup(p.stop)
        s._archivo = None

    def test_prompt_voz_oficial(self):
        self.activar_voz_oficial()
        prompt = s.obtener_archivo().prompt
        self.assertIn("P: ¿Cómo te sientes?\nR: Orgulloso.", prompt)
        self.assertIn("DEFENSA PROPIA", prompt)
        self.assertIn("## Registro documentado (no es tu voz)\nREGISTRO REAL", prompt)
        self.assertIn("[[ARCHIVO:", prompt)
        self.assertIn("No la acuses", prompt)
        self.assertNotIn("Datos clave: REGISTRO REAL", prompt)

    def test_nota_del_archivo(self):
        self.activar_voz_oficial()
        def falso(*a, avisar):
            yield from ["Reporto, civil. [", "[ANEXO: ana diaz]]\n[[ARCH", "IVO: Según el registro,\nfue el Batallón Olimpia.]]"]
        _, ev = self.preguntar(falso)
        tipos = [e["tipo"] for e in ev]
        self.assertEqual(tipos[-3:], ["archivo", "anexos", "fin"])
        self.assertEqual(ev[-3]["texto"], "Según el registro, fue el Batallón Olimpia.")
        self.assertEqual(ev[-1]["texto"], "Reporto, civil.")
        self.assertNotIn("ARCHIVO", "".join(e.get("texto", "") for e in ev if e["tipo"] == "texto"))

    def test_nota_fija_si_falta(self):
        self.activar_voz_oficial()
        def falso(*a, avisar):
            yield "Reporto, civil."
        _, ev = self.preguntar(falso)
        self.assertEqual(next(e for e in ev if e["tipo"] == "archivo")["texto"], s.NOTA_FIJA)

    def test_sin_version_oficial_no_hay_nota(self):
        def falso(*a, avisar):
            yield "hola"
        _, ev = self.preguntar(falso)
        self.assertNotIn("archivo", [e["tipo"] for e in ev])
        self.assertIn("con respeto", s.obtener_archivo().prompt)

    def test_prompt(self):
        prompt = s.obtener_archivo().prompt
        self.assertIn("### Lugar: Plaza", prompt)
        self.assertNotIn("19.4", prompt)
        self.assertIn("no consta qué bala fue", prompt)

    def test_modelo_colgado_pasa_al_siguiente(self):
        usados, avisos = [], []

        class Modelos:
            def generate_content_stream(self, model, **_):
                usados.append(model)
                if len(usados) == 1:
                    raise s.h.httpx.ReadTimeout("lento")
                return iter([SimpleNamespace(text="hola")])
        cliente = SimpleNamespace(models=Modelos())
        self.assertEqual(list(s.h.responder(cliente, "p", [], "x", avisar=avisos.append)), ["hola"])
        self.assertEqual(len(usados), 2)
        self.assertIn("sin respuesta", avisos[0])

    # ---------- Límites de la versión pública ----------
    def enviar(self, clave, ip=None):
        cabeceras = {"X-Forwarded-For": f"9.9.9.9, {ip}"} if ip else {}
        def bien(*a, avisar):
            yield "ok"
        with patch.object(s.h, "responder", bien):
            return self.c.post("/api/mensaje", headers=cabeceras, json={"conversacion": clave, "texto": "hola"})

    def nuevo(self, ip=None):
        cabeceras = {"X-Forwarded-For": ip} if ip else {}
        return self.c.post("/api/conversacion", headers=cabeceras).json()

    def test_limite_por_persona_y_cupo_visible(self):
        with patch.object(s, "LIMITE_POR_PERSONA", 3), patch.object(s, "EN_RENDER", True):
            parte = self.nuevo("1.1.1.1")
            self.assertEqual(parte["restantes"], 3)
            restantes = [json.loads(self.enviar(parte["id"], "1.1.1.1").text.splitlines()[-1])["restantes"]
                         for _ in range(3)]
            self.assertEqual(restantes, [2, 1, 0])
            r = self.enviar(parte["id"], "1.1.1.1")
            self.assertEqual(r.status_code, 429)
            self.assertIn("mañana", r.json()["detail"])
            self.assertFalse(s._conversaciones[parte["id"]].ocupada.locked())
            # Otra persona sí puede; la IP inventada al inicio de la cabecera no cuenta
            self.assertEqual(self.enviar(parte["id"], "2.2.2.2").status_code, 200)

    def test_limite_diario_total(self):
        with patch.object(s, "LIMITE_DIARIO", 2), patch.object(s, "EN_RENDER", True):
            clave = self.nuevo()["id"]
            self.assertEqual(self.enviar(clave, "1.1.1.1").status_code, 200)
            self.assertEqual(self.enviar(clave, "2.2.2.2").status_code, 200)
            r = self.enviar(clave, "3.3.3.3")
            self.assertEqual(r.status_code, 429)
            self.assertIn("cerró por hoy", r.json()["detail"])

    def test_ip_de_cloudflare(self):
        with patch.object(s, "LIMITE_POR_PERSONA", 1), patch.object(s, "EN_RENDER", True):
            clave = self.nuevo()["id"]
            def enviar(cabeceras):
                with patch.object(s.h, "responder", lambda *a, avisar: iter(["ok"])):
                    return self.c.post("/api/mensaje", headers=cabeceras,
                                       json={"conversacion": clave, "texto": "hola"}).status_code
            real = {"CF-Connecting-IP": "5.5.5.5"}
            self.assertEqual(enviar({**real, "X-Forwarded-For": "1.1.1.1"}), 200)
            # Cambiar X-Forwarded-For no sirve si Cloudflare da la misma IP
            self.assertEqual(enviar({**real, "X-Forwarded-For": "2.2.2.2"}), 429)

    def test_error_de_red_httpx2_pasa_al_siguiente(self):
        try:
            import httpx2
        except ImportError:
            self.skipTest("httpx2 no instalado")
        usados = []

        class Modelos:
            def generate_content_stream(self, model, **_):
                usados.append(model)
                if len(usados) == 1:
                    raise httpx2.ReadTimeout("lento")
                return iter([SimpleNamespace(text="hola")])
        cliente = SimpleNamespace(models=Modelos())
        self.assertEqual(list(s.h.responder(cliente, "p", [], "x", avisar=lambda m: None)), ["hola"])

    def test_cabecera_ignorada_en_local(self):
        with patch.object(s, "LIMITE_POR_PERSONA", 1):
            clave = self.nuevo()["id"]
            self.assertEqual(self.enviar(clave, "1.1.1.1").status_code, 200)
            self.assertEqual(self.enviar(clave, "2.2.2.2").status_code, 429)

    def test_error_de_gemini_devuelve_el_cupo(self):
        def falla(*a, avisar):
            raise ValueError("x")
            yield
        with patch.object(s, "LIMITE_POR_PERSONA", 1):
            clave, ev = self.preguntar(falla)
            self.assertEqual(ev[-1]["restantes"], 1)
            self.assertEqual(s._conversaciones[clave].preguntas, 0)
            self.assertEqual(self.enviar(clave).status_code, 200)

    def test_cambio_de_dia_reinicia(self):
        from datetime import date
        with patch.object(s, "LIMITE_POR_PERSONA", 1), patch.object(s, "hoy", lambda: date(2026, 1, 1)):
            clave = self.nuevo()["id"]
            self.assertEqual(self.enviar(clave).status_code, 200)
            self.assertEqual(self.enviar(clave).status_code, 429)
        with patch.object(s, "LIMITE_POR_PERSONA", 1), patch.object(s, "hoy", lambda: date(2026, 1, 2)):
            self.assertEqual(self.enviar(clave).status_code, 200)

    def test_parte_muy_largo(self):
        with patch.object(s, "PREGUNTAS_POR_PARTE", 1):
            clave = self.nuevo()["id"]
            self.assertEqual(self.enviar(clave).status_code, 200)
            self.assertEqual(self.enviar(clave).status_code, 409)
            self.assertEqual(self.enviar(self.nuevo()["id"]).status_code, 200)

    def test_partes_por_hora(self):
        with patch.object(s, "CONVERSACIONES_POR_HORA", 2):
            self.assertEqual(self.c.post("/api/conversacion").status_code, 200)
            self.assertEqual(self.c.post("/api/conversacion").status_code, 200)
            self.assertEqual(self.c.post("/api/conversacion").status_code, 429)

    def test_pausa_al_actualizar(self):
        self.assertEqual(self.c.post("/api/actualizar").status_code, 200)
        r = self.c.post("/api/actualizar")
        self.assertEqual(r.status_code, 429)
        self.assertIn("5 min", r.json()["detail"])
        s._ultima_actualizacion -= s.PAUSA_ACTUALIZAR
        self.assertEqual(self.c.post("/api/actualizar").status_code, 200)

    def test_hosts(self):
        self.assertEqual(self.c.get("/", headers={"host": "otro.com"}).status_code, 400)

    def test_cancelar(self):
        conv = s.Conversacion(s.obtener_archivo())
        conv.ocupada.acquire()
        cola, cancelar = s.queue.Queue(), threading.Event()
        cancelar.set()
        def falso(*a, avisar):
            avisar("x")
            yield "nunca"
        with patch.object(s.h, "responder", falso):
            s.generar(conv, "x", cola, cancelar)
        self.assertIsNone(cola.get())
        self.assertFalse(conv.ocupada.locked())


if __name__ == "__main__":
    unittest.main()

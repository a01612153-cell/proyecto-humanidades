# Habla la bala

Chatbot que da voz a una bala disparada en Tlatelolco el 2 de octubre de 1968.

## Cómo correrlo

1. Instala las dependencias: `python -m pip install -r requirements.txt`
2. Crea un archivo `.env` con `GEMINI_API_KEY`, `NOMBRE_HOJA`, `RUTA_CREDENCIALES` y `CARPETA_ESCANEOS`,
   y coloca el archivo de credenciales de Google. Ninguno se sube a GitHub.
3. Ejecuta `python servidor.py` y abre http://127.0.0.1:8510

## Estructura

- `Humanidades.py`: Google Sheets, Drive, prompt y Gemini.
- `servidor.py`: servidor web.
- `web/`: interfaz. Fuentes Anton y Courier Prime, con licencia SIL Open Font License.
- `fuentes/`: documentos originales (solo local).
- `pruebas/`: `python -m unittest discover pruebas`

## Publicar en Render

La app queda pública con un límite de preguntas: 20 por persona y 300 en total al día.
Se cambian con las variables `LIMITE_POR_PERSONA` y `LIMITE_DIARIO`, sin tocar el código.

1. Entra a [render.com](https://render.com) con tu cuenta de GitHub.
2. Elige **New → Blueprint** y selecciona este repositorio. Render lee `render.yaml`.
3. Cuando lo pida, pega los valores de tu `.env`: `GEMINI_API_KEY`, `NOMBRE_HOJA` y `CARPETA_ESCANEOS`.
4. Al terminar, abre el servicio, ve a **Environment → Secret Files** y agrega un archivo
   llamado `credenciales.json` con el contenido de tu archivo de credenciales.
5. Pulsa **Manual Deploy → Deploy latest commit** y abre el enlace `https://….onrender.com`.

Las claves solo viven en Render y en tu computadora: no están en GitHub ni llegan al navegador.
Como protección extra, pon un límite de uso a tu API key en Google AI Studio.

En el plan gratuito la app se duerme sin visitas y tarda cerca de un minuto en despertar.
Al reiniciarse, la cuenta de preguntas del día empieza de nuevo.

"""Cliente de la pasarela de IA ia-colegio-smart (docs/plan-configuraciones-e-ia.md de app-colegio-smart, fase 3).

La pasarela llama al proveedor del colegio (sin respaldo a otro), seudonimiza y audita en ai_requests. Se usa
/v1/chat/stream aunque no se muestre el texto: la pasarela manda latidos y Cloudflare no corta las llamadas largas."""
import json
import os

import httpx


class PasarelaError(RuntimeError):
    pass


def activa() -> bool:
    """LECTURA_VIA_GATEWAY=1 y el token del servicio: si no, se llama directo al proveedor como antes."""
    return (os.environ.get("LECTURA_VIA_GATEWAY", "").strip().lower() in {"1", "true", "si", "yes"}
            and bool(os.environ.get("IA_SERVICE_TOKEN")))


def chat(cuerpo: dict) -> dict:
    """POST /v1/chat/stream. Devuelve el resumen del evento done con el texto completo en "content"."""
    base = os.environ.get("IA_BASE_URL", "https://ia.colegiosmart.cl").rstrip("/")
    headers = {"X-Service-Token": os.environ.get("IA_SERVICE_TOKEN", ""), "Accept": "text/event-stream"}
    texto: list[str] = []
    # read=60: entre dos líneas nunca pasan más de 15 s (latidos)
    timeout = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
    with httpx.stream("POST", f"{base}/v1/chat/stream", json=cuerpo, headers=headers, timeout=timeout) as r:
        if r.status_code >= 400:
            r.read()
            raise PasarelaError(f"La pasarela respondió {r.status_code}")
        evento = "message"
        for linea in r.iter_lines():
            if linea.startswith("event:"):
                evento = linea[6:].strip()
            elif linea.startswith("data:"):
                datos = json.loads(linea[5:].strip() or "{}")
                if evento == "text":
                    texto.append(datos.get("text", ""))
                elif evento == "done":
                    return datos | {"content": "".join(texto)}
                elif evento == "error":
                    raise PasarelaError(datos.get("message", "Error de la pasarela"))
            elif not linea:
                evento = "message"
    raise PasarelaError("La pasarela cortó la respuesta")

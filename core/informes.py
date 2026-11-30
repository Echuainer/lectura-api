"""Redacción de informes con la Claude API. Solo recibe datos agregados, nunca nombres."""
import json
import logging
import os
import time

from core import escalas
from core.redactores import redactor

MAX_LISTA = 15
log = logging.getLogger("lectura.ai")  # never the prompt or the response; userId comes from the request context

SISTEMA_ALUMNO = """Eres especialista en fluidez lectora y acompañas a docentes de colegios chilenos (5° a 8° básico). Redactas el informe de lectura en voz alta de un alumno, para su profesor y, si corresponde, para sus apoderados.

Reglas:
- Usa SOLO los datos del JSON recibido. No inventes cifras, causas ni antecedentes.
- Escribe en español de Chile, con tono profesional, claro y respetuoso.
- Escribe como se escribe hoy en Chile, en texto sencillo: sin emojis ni símbolos decorativos, sin comillas angulares, sin rayas largas (—) ni flechas; usa comillas dobles normales, comas y dos puntos.
- No menciones nombres ni datos que identifiquen al alumno.
- No diagnostiques trastornos del aprendizaje (por ejemplo, dislexia). Describe el desempeño lector. Si hay patrones de error persistentes, sugiere evaluación con un especialista (psicopedagogo, fonoaudiólogo o neurólogo infantil).
- Máximo 180 palabras en total.

El JSON contiene: nivel (curso, 5 a 8), marco (marco de referencia usado), categoria (velocidad según ese marco), rango_velocidad y rango_fluidez ("Adecuado" o "Bajo lo esperado"; null si no se puede determinar), expresion (valor de la escala de fluidez del marco; null si no se evaluó) y fluidez_categoria (su descripción en el marco), metricas (pcpm = palabras correctas por minuto; ppm = palabras leídas por minuto; precision_pct; errores; pausas_inesperadas; repeticiones; autocorrecciones; y otras cifras), sustituciones (palabra del texto y palabra leída en su lugar) y omisiones (palabras del texto que no se leyeron).

Los rangos vienen calculados: úsalos tal cual, sin recalcularlos ni proponer otros umbrales. "Bajo lo esperado" significa bajo lo esperado para el curso según el marco indicado.

Usa estos tres encabezados, en negrita y en este orden:
**Diagnóstico**: velocidad (PCPM, categoría y rango), precisión y fluidez (fluidez_categoria, o expresion si no viene). Describe el desempeño, nunca un trastorno.
**Patrones de error**: qué tipos de error predominan (sustituciones, omisiones, repeticiones, pausas) y qué sugieren. Cita hasta dos ejemplos de las listas.
**Sugerencias**: exactamente 3, concretas y realizables en el aula o en casa."""

SISTEMA_CURSO = """Eres especialista en fluidez lectora y acompañas a un equipo docente de un colegio chileno (1° a 8° básico). Escribes la síntesis de un curso a partir de un resumen estadístico agregado, para profesores y equipo directivo. Quien lee es un docente con poco tiempo: debe entender en un minuto cómo está el curso, qué significan las cifras y qué hacer el lunes.

Reglas:
- Usa SOLO los datos del JSON recibido. No inventes cifras, causas ni antecedentes.
- Escribe en español de Chile, cercano y profesional, con frases cortas y sin jerga. La primera vez que uses PCPM, explícalo ("palabras correctas por minuto").
- Escribe como se escribe hoy en Chile, en texto sencillo: sin emojis ni símbolos decorativos, sin comillas angulares, sin rayas largas (—) ni flechas; usa comillas dobles normales, comas y dos puntos.
- No menciones nombres de alumnos ni los identifiques de otra forma.
- No diagnostiques trastornos del aprendizaje. Si un patrón persiste pese al apoyo, sugiere derivar a un especialista.
- Cada cifra va acompañada de lo que significa ("69% con velocidad adecuada: la mayoría lee al ritmo esperado para 1°"). No repitas la misma cifra en dos secciones.
- Si faltan datos (por ejemplo, alumnos sin categoría de fluidez, indicado en n_sin_fluidez), dilo una sola vez y no saques conclusiones sobre eso.
- Los alumnos en riesgo son los que tienen "Bajo lo esperado" en velocidad o fluidez, o precisión bajo el mínimo. Usa esos términos tal como vienen.
- Extensión: entre 350 y 450 palabras en total. Termina siempre la última sección; sé breve antes que largo.

El JSON trae el curso, el marco, y un resumen: alumnos evaluados, PCPM promedio, precisión promedio y mínima exigida (cuántos quedan bajo ella), % con velocidad y fluidez adecuadas, cantidad por categoría de velocidad y de fluidez, cantidad en riesgo, PCPM mínimo de cada categoría del nivel (úsalo para metas numéricas), grupos de apoyo, Rasinski (si viene: promedio por dimensión de 1 a 4, total de 4 a 16, % con 10 o más = buen progreso; solo de quienes lo tienen), pausas, repeticiones y autocorrecciones cada 100 palabras leídas, errores frecuentes (porcentaje del total de errores, no de alumnos) y las palabras que más alumnos leyeron mal (con lo que leyeron en su lugar; "(omitida)" = no la leyeron).

Usa estos encabezados en negrita, en este orden:
**En síntesis**: 3 o 4 frases: cómo está el curso y cuál es la prioridad.
**Cómo leer los datos**: viñetas cortas de velocidad, precisión, fluidez y expresión (pausas, Rasinski si viene). Cada una: la cifra y qué significa para el aula.
**Dónde apoyar**: un punto por cada grupo con alumnos en riesgo: cuántos son, qué les pasa y una actividad concreta con su frecuencia y duración (por ejemplo, "10 minutos al día, lectura repetida de textos cortos").
**Palabras y errores**: qué tienen en común las palabras más leídas mal y qué tipo de error predomina; dos actividades concretas. Si no vienen palabras, omite la parte de palabras.
**Próximo paso**: frecuencia sugerida de medición y una meta de PCPM para la próxima medición, por grupo."""


def construir_datos_alumno(nivel, metricas: dict, categoria, expresion, detalle: list,
                          marco: dict | None = None) -> dict:
    """Arma el JSON del alumno: solo cifras y listas de palabras, sin nombre."""
    datos = {
        "nivel": nivel,
        "categoria": categoria,
        "expresion": expresion,
        # Solo cifras y booleanos: "detalle" y cualquier texto quedan fuera.
        "metricas": {k: v for k, v in metricas.items() if isinstance(v, (int, float, bool))},
        "sustituciones": [
            {"texto": d["ref"], "leido": d["leido"]} for d in detalle if d["tipo"] == "sustitucion"
        ][:MAX_LISTA],
        "omisiones": [d["ref"] for d in detalle if d["tipo"] == "omision"][:MAX_LISTA],
    }
    if marco:
        datos |= {
            "marco": marco["nombre"],
            "rango_velocidad": escalas.rango_velocidad(categoria, nivel, marco),
            "rango_fluidez": escalas.rango_fluidez(expresion, nivel, marco),
            "fluidez_categoria": marco["fluidez"][expresion - 1] if expresion else None,
        }
    return datos


def _generar(rol: str, sistema: str, datos: dict, max_tokens: int, op: str = "report", proveedor: str | None = None,
             institucion_id: int | None = None) -> str:
    contenido = "Datos (JSON):\n" + json.dumps(datos, ensure_ascii=False)
    redactor_ = redactor(proveedor, institucion_id=institucion_id)
    for intento in range(2):
        started = time.perf_counter()
        try:
            r = redactor_.completar(rol, sistema, contenido, max_tokens)
        except Exception:
            log.warning("ai call failed", exc_info=True, extra={
                "op": op, "provider": type(redactor_).__name__, "durationMs": round((time.perf_counter() - started) * 1000, 1)})
            raise
        log.info("ai call", extra={
            "op": op, "model": r.modelo, "inputTokens": r.tokens_entrada, "outputTokens": r.tokens_salida,
            "durationMs": round((time.perf_counter() - started) * 1000, 1)})
        if not r.cortado:
            return r.texto
        # cortado: se reintenta una vez con más margen y pidiendo brevedad, en vez de entregar un texto a medias
        max_tokens *= 2
        contenido += "\n\nSé más breve: el informe anterior no cupo. Termina todas las secciones."
    return r.texto + "\n\n_(El informe quedó cortado por largo; vuelva a generarlo.)_"


def informe_alumno(datos: dict, proveedor: str | None = None, institucion_id: int | None = None) -> str:
    return _generar("alumno", SISTEMA_ALUMNO, datos, 8000, "student_report", proveedor, institucion_id)


def informe_curso(curso: str, resumen: dict, proveedor: str | None = None, institucion_id: int | None = None) -> str:
    return _generar("curso", SISTEMA_CURSO, {"curso": curso, "resumen": resumen}, 8000, "course_synthesis", proveedor,
                    institucion_id)


# --- Informe estándar (sin IA) ------------------------------------------------------------------
# Mismas tres secciones que el informe con IA, armadas con reglas fijas: las mismas cifras dan siempre el mismo texto.
# Diagnóstico: % de logro por eje (perfil_radar). Patrones: los tipos de error con mayor tasa por cada 100 palabras.
# Sugerencias: plan acotado; cada tipo de error es una estrategia con su acción según la tasa (moderada o alta).

from dataclasses import dataclass


@dataclass(frozen=True)
class Estrategia:
    nombre: str
    sugiere: str
    moderada: float  # tasa (por 100 palabras) desde la que cuenta como patrón
    alta: float
    accion: str
    frecuencia: tuple[str, str]  # (moderada, alta)

    def nivel(self, tasa: float) -> int:
        """0 = no es patrón, 1 = moderada, 2 = alta."""
        return 2 if tasa >= self.alta else 1 if tasa >= self.moderada else 0

    def plan(self, tasa: float) -> str:
        return f"{self.accion} ({self.frecuencia[self.nivel(tasa) - 1]})."


ESTRATEGIAS = {
    "sustituciones": Estrategia(
        "sustituciones", "una decodificación aún insegura: cambia palabras por otras parecidas", 3, 8,
        "Decodificación: lectura de listas cortas de palabras del texto y pseudopalabras, separando en sílabas",
        ("2 veces por semana, 10 minutos", "diaria, 10 minutos")),
    "omisiones": Estrategia(
        "omisiones", "un seguimiento visual inestable de la línea o una lectura apresurada", 3, 8,
        "Seguimiento: lectura con marcador bajo la línea, verificando que se lea cada palabra",
        ("2 veces por semana, 10 minutos", "diaria, 10 minutos")),
    "inserciones": Estrategia(
        "inserciones", "que anticipa o completa palabras sin verificar lo que está escrito", 5, 12,
        "Lectura atenta: leer frases breves y comparar con el texto lo que se dijo",
        ("2 veces por semana, 10 minutos", "3 veces por semana, 10 minutos")),
    "repeticiones": Estrategia(
        "repeticiones", "que relee para sostener la decodificación y el sentido", 5, 12,
        "Lectura repetida: leer el mismo texto breve tres veces, registrando el avance",
        ("2 veces por semana, 10 minutos", "3 veces por semana, 10 minutos")),
    "autocorrecciones": Estrategia(
        "autocorrecciones", "que monitorea su lectura, aunque la decodificación aún es lenta", 5, 12,
        "Automatización: lectura en voz alta de palabras frecuentes hasta leerlas sin corregir",
        ("2 veces por semana, 10 minutos", "3 veces por semana, 10 minutos")),
    "pausas_inesperadas": Estrategia(
        "pausas inesperadas", "una lectura fragmentada, palabra a palabra, sin agrupar en frases", 10, 25,
        "Fraseo: lectura en eco por frases, marcando con una barra dónde se respira",
        ("2 veces por semana, 10 minutos", "3 veces por semana, 15 minutos")),
}

# Ejes bajo lo esperado que ningún patrón de error ya cubre.
ACCIONES_EJE = {
    "Velocidad": "Velocidad: lectura repetida cronometrada de un texto del nivel, registrando las palabras correctas por minuto "
                 "(diaria, 10 minutos).",
    "Fluidez": "Fluidez: el adulto modela una frase con buena entonación y el estudiante la repite respetando la puntuación "
               "(2 veces por semana, 10 minutos).",
}
ACCION_LOGRADO = ("Enriquecimiento: lectura en voz alta de textos variados y más extensos, cuidando la expresión "
                  "(en clase regular).")
MAX_PATRONES = 2
MAX_ACCIONES = 3


def _cifra(x, decimales=0) -> str:
    return f"{x:.{decimales}f}".replace(".", ",") if decimales else str(round(x))


def _logro(pct) -> str:
    return "logra lo esperado" if pct >= 100 else "bajo lo esperado" if pct >= 70 else "muy por debajo de lo esperado"


def tasas_error(metricas: dict) -> dict[str, float]:
    """Errores por cada 100 palabras leídas, por tipo."""
    leidas = metricas.get("palabras_leidas") or 0
    return {k: (metricas.get(k) or 0) / leidas * 100 if leidas else 0.0 for k in ESTRATEGIAS}


def informe_estandar(datos: dict, perfil: dict) -> str:
    """Informe breve sin IA. `datos` sale de `construir_datos_alumno` (con marco) y `perfil` de `reportes.perfil_radar`."""
    m = datos["metricas"]

    ejes = {
        "Velocidad": f"{_cifra(m.get('pcpm') or 0)} palabras correctas por minuto (categoría \"{datos['categoria']}\", "
                     f"marco {datos['marco']})",
        "Precisión": f"{_cifra(m.get('precision_pct') or 0, 1)} % de palabras bien leídas",
        "Fluidez": (datos.get("fluidez_categoria") or "").lower(),
        "Continuidad": "lectura sin repeticiones, autocorrecciones, inserciones ni pausas fuera de puntuación",
    }
    con_dato = {e: p for e, p in perfil.items() if p is not None}
    diagnostico = [f"{e}: {ejes[e]}, {p} % de lo esperado ({_logro(p)})." for e, p in con_dato.items()]
    bajos = sorted((p, e) for e, p in con_dato.items() if p < 100)
    if not bajos:
        diagnostico.append("En conjunto, cumple lo esperado para el curso en todos los ejes.")
    else:
        diagnostico.append(f"El eje más descendido es {bajos[0][1].lower()} ({bajos[0][0]} %).")

    tasas = tasas_error(m)
    patrones = sorted((k for k in ESTRATEGIAS if ESTRATEGIAS[k].nivel(tasas[k])),
                      key=lambda k: tasas[k] / ESTRATEGIAS[k].alta, reverse=True)[:MAX_PATRONES]
    if not patrones:
        texto_patrones = "No hay tipos de error con una tasa relevante en esta lectura."
    else:
        texto_patrones = " ".join(
            f"{'Predominan' if i == 0 else 'Le siguen'} las {ESTRATEGIAS[k].nombre} ({_cifra(tasas[k])} por cada 100 palabras, "
            f"tasa {'alta' if ESTRATEGIAS[k].nivel(tasas[k]) == 2 else 'moderada'}), lo que sugiere {ESTRATEGIAS[k].sugiere}."
            for i, k in enumerate(patrones))

    acciones = [ESTRATEGIAS[k].plan(tasas[k]) for k in patrones]
    acciones += [ACCIONES_EJE[e] for _, e in bajos if e in ACCIONES_EJE]
    if not acciones:
        acciones.append(ACCION_LOGRADO)
    acciones = list(dict.fromkeys(acciones))[:MAX_ACCIONES]
    plan = " ".join(f"{i}) {a}" for i, a in enumerate(acciones, 1))
    plan += " Volver a medir en 4 a 6 semanas para comparar."
    if any(ESTRATEGIAS[k].nivel(tasas[k]) == 2 for k in patrones) and len([1 for p, _ in bajos if p < 70]) >= 2:
        plan += " Si los patrones persisten pese al apoyo, considerar evaluación con un especialista (psicopedagogo o fonoaudiólogo)."

    return (f"**Diagnóstico**: {' '.join(diagnostico)}\n\n**Patrones de error**: {texto_patrones}\n\n"
            f"**Sugerencias**: {plan}")

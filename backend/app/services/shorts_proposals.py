"""
Propuestas de shorts + transcripción en texto plano para la rama pesada.

Uso (ver app/routers/control.py y bot/telegram_bot.py):

    # Backend (control.py)
    texto = transcripcion_a_texto(segments, texto_completo)
    propuestas = generar_propuestas_shorts(segments, equipo, contexto,
                                           analisis=propuesta_dict, offset_seg=offset_seg)
    # carpeta_source: carpeta source del video en proceso
    guardar_propuestas_shorts(propuestas, carpeta_source, nombre_base)

    # Bot (telegram_bot.py)
    await enviar_transcripcion_y_shorts(context.bot, chat_id, texto, nombre_base, propuestas)

Los tiempos que regresa generar_propuestas_shorts son ABSOLUTOS respecto al video original:
si se transcribió solo un rango, se suma offset_seg (el inicio del rango) a los tiempos de
Whisper, que arrancan en 0 dentro del recorte.

El modelo solo elige ids de segmento; los tiempos se calculan en código a partir de los
segmentos de Whisper, así los cortes siempre caen en límites reales de frase.
"""
import io
import json
import logging
import math
import re
from pathlib import Path

from app.services.classifier import client

logger = logging.getLogger(__name__)

DURACION_MIN_SEG = 40
DURACION_MAX_SEG = 90
MAX_PROPUESTAS = 10
PADDING_SEG = 0.5               # holgura a cada lado del corte (Whisper base es impreciso)
MAX_CHARS_POR_LLAMADA = 150_000  # ~40k tokens; transmisiones más largas se procesan por bloques
LIMITE_TELEGRAM = 4000


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def formatear_tiempo(segundos: float, usar_horas: bool) -> str:
    """MM:SS, o HH:MM:SS cuando el video completo dura 1 hora o más."""
    segundos = max(0, int(round(segundos)))
    horas = segundos // 3600
    minutos = (segundos % 3600) // 60
    segs = segundos % 60
    if usar_horas:
        return f"{horas:02d}:{minutos:02d}:{segs:02d}"
    return f"{minutos:02d}:{segs:02d}"


def _nombre_seguro(nombre_base: str) -> str:
    return re.sub(r"[^\w\-]+", "_", nombre_base or "").strip("_") or "video"


def _dividir_en_bloques(segments: list, max_chars: int) -> list[list[tuple[int, dict]]]:
    """Agrupa (indice, segmento) en bloques que quepan en una llamada al modelo."""
    bloques, actual, chars = [], [], 0
    for idx, seg in enumerate(segments):
        largo = len(seg["text"]) + 20
        if actual and chars + largo > max_chars:
            bloques.append(actual)
            actual, chars = [], 0
        actual.append((idx, seg))
        chars += largo
    if actual:
        bloques.append(actual)
    return bloques


# ---------------------------------------------------------------------------
# Transcripción en texto plano
# ---------------------------------------------------------------------------

def transcripcion_a_texto(segments: list | None, texto_completo: str = "") -> str:
    """Transcripción en texto plano: un segmento por línea, sin timestamps."""
    if segments:
        lineas = [s["text"].strip() for s in segments if s["text"].strip()]
        if lineas:
            return "\n".join(lineas)
    return (texto_completo or "").strip()


def guardar_transcripcion_txt(segments: list | None, texto_completo: str,
                              directorio: str | Path, nombre_base: str) -> Path:
    """Variante que escribe el .txt a disco (por si se quiere conservar una copia local)."""
    ruta = Path(directorio) / f"{_nombre_seguro(nombre_base)}_transcripcion.txt"
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(transcripcion_a_texto(segments, texto_completo) + "\n", encoding="utf-8")
    return ruta


# ---------------------------------------------------------------------------
# Propuestas de shorts
# ---------------------------------------------------------------------------

def _pedir_candidatos(bloque: list[tuple[int, dict]], cantidad: int, equipo: str,
                      contexto: str, analisis: dict | None, usar_horas: bool,
                      dur_min: int, dur_max: int) -> list[dict]:
    """Una llamada al modelo: regresa candidatos crudos con ids de segmento."""
    transcripcion = "\n".join(
        f"[{idx}|{formatear_tiempo(seg['start'], usar_horas)}] {seg['text'].strip()}"
        for idx, seg in bloque
    )

    # Solo título y frases potentes: 'momentos_clave' trae tiempos relativos al recorte y
    # confundiría al modelo cuando los segmentos llevan tiempos absolutos.
    pistas = ""
    if analisis:
        partes = []
        if analisis.get("titulo"):
            partes.append(f"Título propuesto del video: {analisis['titulo']}")
        if analisis.get("frases_potentes"):
            partes.append("Frases potentes ya detectadas: " + " | ".join(analisis["frases_potentes"]))
        pistas = "\n".join(partes)

    system = (
        "Eres editor de shorts de YouTube para un canal de fútbol mexicano "
        f"enfocado en el equipo {equipo}. Recibes la transcripción de una transmisión, donde cada línea tiene "
        "el formato [id|tiempo] texto. Elige los momentos con mayor potencial viral para un short "
        f"vertical de entre {dur_min} y {dur_max} segundos.\n\n"
        "Criterios: gancho en los primeros segundos, emoción (gol, polémica, declaración fuerte, "
        "reacción), que se entienda sin ver el resto del video, y que empiece y termine en una "
        "idea completa (no cortes a media frase). No elijas momentos que se traslapen.\n\n"
        f"Propón entre 1 y {cantidad} shorts según la calidad real del material; no rellenes con "
        "momentos flojos. Usa SOLO los ids que aparecen en la transcripción.\n\n"
        "Reglas para 'gancho': el contexto del usuario y el título propuesto sirven solo para "
        "entender el tema. NO los copies ni los parafrasees cambiando unas cuantas palabras, "
        "aunque el contexto sea muy corto. Crea un título original a partir de lo que se dice "
        "en ese momento: una frase potente, la tensión, la polémica o una pregunta que despierte "
        "curiosidad. No inventes hechos, nombres, marcadores ni declaraciones.\n\n"
        "Responde SOLO en JSON con la clave 'shorts': lista de objetos con 'inicio_id' (id del "
        "primer segmento), 'fin_id' (id del último segmento), 'gancho' (título corto y "
        "atractivo), 'razon' (una frase de por qué funciona) y 'puntaje' (1 a 10)."
    )
    user = (
        f"Contexto del usuario: {contexto or 'N/A'}\n\n"
        + (f"{pistas}\n\n" if pistas else "")
        + f"Transcripción:\n{transcripcion}"
    )

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
    )
    try:
        data = json.loads(response.choices[0].message.content)
        items = data.get("shorts", [])
        return items if isinstance(items, list) else []
    except (json.JSONDecodeError, AttributeError, TypeError):
        logger.warning("Respuesta de shorts no es JSON válido; se ignora este bloque")
        return []


def _resolver_candidato(item: dict, segments: list, dur_min: float, dur_max: float) -> dict | None:
    """Convierte ids de segmento en tiempos reales, ajustando a la duración permitida."""
    try:
        i = int(item["inicio_id"])
        j = int(item["fin_id"])
    except (KeyError, TypeError, ValueError):
        return None

    n = len(segments)
    if not (0 <= i < n and 0 <= j < n):
        return None
    if j < i:
        i, j = j, i

    inicio = segments[i]["start"]

    # Si se pasa de la duración máxima, recorta por el final.
    while j > i and segments[j]["end"] - inicio > dur_max:
        j -= 1
    # Si queda corto, extiende hacia adelante mientras no se pase del máximo.
    while (segments[j]["end"] - inicio < dur_min and j + 1 < n
           and segments[j + 1]["end"] - inicio <= dur_max):
        j += 1

    fin = segments[j]["end"]
    duracion = fin - inicio
    if duracion < dur_min or duracion > dur_max:
        return None

    try:
        puntaje = float(item.get("puntaje", 5))
    except (TypeError, ValueError):
        puntaje = 5.0

    return {
        "inicio": inicio,
        "fin": fin,
        "gancho": str(item.get("gancho", "")).strip() or "Sin título",
        "razon": str(item.get("razon", "")).strip(),
        "puntaje": puntaje,
    }


def _traslapa(a: dict, b: dict) -> bool:
    return a["inicio"] < b["fin"] and a["fin"] > b["inicio"]


def generar_propuestas_shorts(segments: list | None, equipo: str, contexto: str = "",
                              analisis: dict | None = None,
                              offset_seg: float = 0.0,
                              max_propuestas: int = MAX_PROPUESTAS,
                              dur_min: int = DURACION_MIN_SEG,
                              dur_max: int = DURACION_MAX_SEG) -> list[dict]:
    """
    Regresa de 0 a max_propuestas shorts ordenados por tiempo de inicio. Cada uno trae:
    inicio, fin, duracion (segundos), inicio_txt, fin_txt, gancho, razon, puntaje.

    offset_seg: segundo del video original en que empieza el audio transcrito (el 'inicio' del
    rango; 0 si se transcribió completo). Los tiempos regresados son absolutos al video original.
    """
    if not segments:
        return []

    # Pasamos todo a tiempos absolutos una sola vez; el resto del código no necesita saber del offset.
    segs = [{**s, "start": s["start"] + offset_seg, "end": s["end"] + offset_seg} for s in segments]

    total = segs[-1]["end"]
    usar_horas = total >= 3600
    max_propuestas = max(1, min(max_propuestas, MAX_PROPUESTAS))

    bloques = _dividir_en_bloques(segs, MAX_CHARS_POR_LLAMADA)
    por_bloque = min(max_propuestas, math.ceil(max_propuestas / len(bloques)) + 2)

    # El padding se suma después, así que el recorte usa un máximo reducido.
    dur_max_efectivo = dur_max - 2 * PADDING_SEG

    candidatos = []
    for bloque in bloques:
        crudos = _pedir_candidatos(bloque, por_bloque, equipo, contexto, analisis,
                                   usar_horas, dur_min, dur_max)
        for item in crudos:
            resuelto = _resolver_candidato(item, segs, dur_min, dur_max_efectivo)
            if resuelto:
                candidatos.append(resuelto)

    # Mejores primero; descarta los que se traslapen con uno ya aceptado.
    candidatos.sort(key=lambda c: c["puntaje"], reverse=True)
    aceptados: list[dict] = []
    for c in candidatos:
        if len(aceptados) >= max_propuestas:
            break
        if not any(_traslapa(c, a) for a in aceptados):
            aceptados.append(c)

    aceptados.sort(key=lambda c: c["inicio"])

    for c in aceptados:
        c["inicio"] = max(float(offset_seg), c["inicio"] - PADDING_SEG)
        c["fin"] = min(total, c["fin"] + PADDING_SEG)
        c["duracion"] = c["fin"] - c["inicio"]
        c["inicio_txt"] = formatear_tiempo(c["inicio"], usar_horas)
        c["fin_txt"] = formatear_tiempo(c["fin"], usar_horas)

    return aceptados


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def formatear_propuestas_telegram(propuestas: list[dict]) -> str:
    """Texto plano (sin parse_mode) para evitar errores con caracteres especiales."""
    if not propuestas:
        return "🎬 No encontré momentos con suficiente fuerza para un short en esta transmisión."

    lineas = [f"🎬 Propuestas de shorts ({len(propuestas)})", ""]
    for n, p in enumerate(propuestas, start=1):
        lineas.append(f"{n}. {p['inicio_txt']} → {p['fin_txt']} ({int(round(p['duracion']))}s)")
        lineas.append(f"   🎯 {p['gancho']}")
        if p.get("razon"):
            lineas.append(f"   💡 {p['razon']}")
        lineas.append("")
    return "\n".join(lineas).rstrip()


def guardar_propuestas_shorts(propuestas: list[dict], carpeta_source: str | Path,
                              nombre_base: str) -> Path:
    """Guarda las propuestas como .txt en la carpeta source del video en proceso."""
    carpeta = Path(carpeta_source)
    if not carpeta.is_dir():
        # No se crea: una ruta equivocada debe notarse, no generar una carpeta suelta.
        raise FileNotFoundError(f"No existe la carpeta source del video: {carpeta}")
    ruta = carpeta / f"{_nombre_seguro(nombre_base)}_shorts.txt"
    ruta.write_text(formatear_propuestas_telegram(propuestas) + "\n", encoding="utf-8")
    return ruta


def _dividir_mensaje(texto: str, limite: int = LIMITE_TELEGRAM) -> list[str]:
    """Parte el texto por líneas para respetar el límite de 4096 caracteres de Telegram."""
    partes, actual = [], ""
    for linea in texto.split("\n"):
        if actual and len(actual) + len(linea) + 1 > limite:
            partes.append(actual)
            actual = ""
        actual = f"{actual}\n{linea}" if actual else linea
    if actual:
        partes.append(actual)
    return partes


async def enviar_transcripcion_y_shorts(bot, chat_id, texto_transcripcion: str,
                                        nombre_base: str, propuestas: list[dict]) -> None:
    """Manda el .txt (armado en memoria) como documento y, aparte, las propuestas de shorts."""
    if (texto_transcripcion or "").strip():
        archivo = io.BytesIO((texto_transcripcion.strip() + "\n").encode("utf-8"))
        await bot.send_document(
            chat_id=chat_id,
            document=archivo,
            filename=f"{_nombre_seguro(nombre_base)}_transcripcion.txt",
            caption="📄 Transcripción en texto plano",
        )
    else:
        await bot.send_message(chat_id=chat_id, text="📄 La transcripción salió vacía, no hay .txt que enviar.")

    for parte in _dividir_mensaje(formatear_propuestas_telegram(propuestas)):
        await bot.send_message(chat_id=chat_id, text=parte)
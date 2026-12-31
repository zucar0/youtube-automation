"""
Título, descripción, hashtags y etiquetas para cada short propuesto.

Se generan a partir de lo que se dice DENTRO de cada corte (no del video completo).

Uso (control.py), antes de cortar los clips:
    propuestas = agregar_metadata_shorts(propuestas, segments, equipo, contexto, offset_seg)

Cada propuesta queda con 'titulo' (str), 'descripcion' (str), 'hashtags' (list) y
'etiquetas' (list). formatear_metadata() las deja listas para copiar y pegar.
"""
import json
import logging
import re

from app.services.classifier import client

logger = logging.getLogger(__name__)

MAX_TITULO = 100              # límites de YouTube
MAX_CARACTERES_ETIQUETAS = 500
MAX_HASHTAGS = 8
MAX_DESCRIPCION = 1500        # deja margen para que quepa en un mensaje de Telegram


def _texto_del_clip(segments: list, inicio: float, fin: float, offset_seg: float) -> str:
    """Segmentos cuyo punto medio cae dentro del corte (inicio/fin son absolutos)."""
    return " ".join(
        s["text"].strip() for s in segments
        if inicio <= (s["start"] + s["end"]) / 2 + offset_seg <= fin
    )


def _limpiar_hashtags(valores) -> list[str]:
    resultado, vistos = [], set()
    for v in valores if isinstance(valores, list) else []:
        etiqueta = re.sub(r"[^\w]", "", str(v))   # sin #, espacios ni símbolos
        if etiqueta and etiqueta.lower() not in vistos:
            vistos.add(etiqueta.lower())
            resultado.append(f"#{etiqueta}")
    return resultado[:MAX_HASHTAGS]


def _limpiar_etiquetas(valores) -> list[str]:
    resultado, vistos, largo = [], set(), 0
    for v in valores if isinstance(valores, list) else []:
        etiqueta = " ".join(str(v).replace(",", " ").replace("#", "").split())
        if not etiqueta or etiqueta.lower() in vistos:
            continue
        costo = len(etiqueta) + (2 if resultado else 0)   # incluye el separador ", "
        if largo + costo > MAX_CARACTERES_ETIQUETAS:
            break
        vistos.add(etiqueta.lower())
        resultado.append(etiqueta)
        largo += costo
    return resultado


def agregar_metadata_shorts(propuestas: list[dict], segments: list | None, equipo: str,
                            contexto: str = "", offset_seg: float = 0.0) -> list[dict]:
    """Regresa copias de las propuestas con su metadata (una sola llamada al modelo)."""
    if not propuestas:
        return []

    bloques = []
    for n, p in enumerate(propuestas, start=1):
        texto = _texto_del_clip(segments or [], p["inicio"], p["fin"], offset_seg)
        bloques.append(f"[Short {n}]\nIdea: {p.get('gancho', '')}\nTranscripción: {texto}")

    system = (
        "Eres editor de YouTube Shorts para un canal de fútbol mexicano "
        f"enfocado en {equipo}. Para CADA short escribe metadata en español de México, basada "
        "en lo que se dice en su transcripción. No inventes datos, marcadores, nombres ni "
        "declaraciones que no estén en la transcripción o en el contexto. La transcripción es "
        "automática y puede traer nombres mal escritos: si no estás seguro de uno, evítalo.\n\n"
        "Responde SOLO en JSON con la clave 'shorts': lista de objetos con 'numero' (el número "
        f"del short), 'titulo' (atractivo, máximo {MAX_TITULO} caracteres, sin hashtags), "
        "'descripcion' (2 o 3 frases, sin hashtags), "
        f"'hashtags' (lista de 3 a {MAX_HASHTAGS}) y 'etiquetas' (lista de 8 a 15 términos de "
        "búsqueda)."
    )
    user = f"Contexto del usuario: {contexto or 'N/A'}\n\n" + "\n\n".join(bloques)

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
    )
    data = json.loads(response.choices[0].message.content)

    por_numero = {}
    for item in data.get("shorts") or []:
        try:
            por_numero[int(item["numero"])] = item
        except (KeyError, TypeError, ValueError):
            continue

    resultado = []
    for n, p in enumerate(propuestas, start=1):
        item = por_numero.get(n)
        if not item:
            logger.warning(f"El modelo no regresó metadata para el short {n}")
            resultado.append(dict(p))
            continue
        resultado.append({
            **p,
            "titulo": str(item.get("titulo") or p.get("gancho", "")).strip()[:MAX_TITULO],
            "descripcion": str(item.get("descripcion") or "").strip()[:MAX_DESCRIPCION],
            "hashtags": _limpiar_hashtags(item.get("hashtags")),
            "etiquetas": _limpiar_etiquetas(item.get("etiquetas")),
        })
    return resultado


def formatear_metadata(p: dict) -> str:
    """Texto plano listo para copiar. Regresa '' si la propuesta no trae metadata."""
    if not p.get("titulo"):
        return ""
    return (
        f"📌 Título:\n{p['titulo']}\n\n"
        f"📝 Descripción:\n{p.get('descripcion', '')}\n\n"
        f"🏷️ Hashtags:\n{', '.join(p.get('hashtags', []))}\n\n"
        f"🔑 Etiquetas:\n{', '.join(p.get('etiquetas', []))}"
    )

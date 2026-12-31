import re
import json
import uuid
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.downloader import download_video as svc_download
from app.services.transcriber import transcribe_video
from app.services.classifier import clasificar_tema, generar_propuesta_contenido
from app.services.youtube_metadata import obtener_metadata_youtube
from app.services.databricks_uploader import guardar_en_volume
from app.services.news_search import buscar_notas_similares
from app.services.shorts_proposals import (
    generar_propuestas_shorts, guardar_propuestas_shorts, transcripcion_a_texto,
    guardar_transcripcion_txt,
)
from app.services.clips import generar_clips
from app.services.shorts_metadata import agregar_metadata_shorts

router = APIRouter()

class ControlRequest(BaseModel):
    url: str
    equipo: str
    texto_referencia: str
    tipo_contenido: str = "short"
    usuario: str = "toño"
    inicio: str | None = None
    fin: str | None = None

def extraer_youtube_id(url: str) -> str | None:
    if "youtube.com" not in url and "youtu.be" not in url:
        return None
    match = re.search(r"(?:v=|youtu\.be\/)([0-9A-Za-z_-]{11})", url)
    return match.group(1) if match else None


def _tiempo_a_segundos(cadena: str) -> int:
    """Convierte 'MM:SS' o 'HH:MM:SS' a segundos totales."""
    partes = [int(p) for p in cadena.strip().split(":")]
    while len(partes) < 3:
        partes.insert(0, 0)
    h, m, s = partes[-3:]
    return h * 3600 + m * 60 + s

@router.post("/")
async def registrar_url(request: ControlRequest):
    registro_id = str(uuid.uuid4())
    registro = {
        "id": registro_id,
        "url": request.url,
        "equipo": request.equipo,
        "texto_referencia": request.texto_referencia,
        "tipo_contenido": request.tipo_contenido,   # <-- nuevo
        "fecha_ingreso": datetime.now(timezone.utc).isoformat(),
        "usuario": request.usuario,
        "estatus": "pendiente",
        "video_id": None,
        "error": None
    }
    guardar_en_volume(registro, registro_id, tipo="control")

    youtube_id = extraer_youtube_id(request.url)
    video_id = youtube_id or registro_id

    try:
        registro["estatus"] = "descargando"
        guardar_en_volume(registro, registro_id, tipo="control")
        resultado_descarga = svc_download(request.url)
        file_path = resultado_descarga["file_path"]

        registro["estatus"] = "transcribiendo"
        guardar_en_volume(registro, registro_id, tipo="control")
        resultado_transcripcion = transcribe_video(file_path, inicio=request.inicio, fin=request.fin)

        # Carpeta del video original y nombre base para los dos .txt.
        carpeta_video = os.path.dirname(os.path.abspath(file_path))
        nombre_txt = (resultado_descarga.get("title") or video_id)[:100]
        if request.inicio or request.fin:
            # Evita que dos rangos del mismo video se sobrescriban.
            nombre_txt += f"_{request.inicio or 'inicio'}_{request.fin or 'final'}"

        # Se guarda desde ahora para conservarla aunque falle un paso posterior.
        transcripcion_txt_path = None
        try:
            transcripcion_txt_path = str(guardar_transcripcion_txt(
                resultado_transcripcion.get("segments"), resultado_transcripcion["text"],
                carpeta_video, nombre_txt,
            ))
            print(f"💾 Transcripción guardada en: {transcripcion_txt_path}")
        except Exception as e:
            print(f"❌ Error guardando la transcripción: {e}")

        tema_data = clasificar_tema(resultado_transcripcion["text"])
        notas_similares = await buscar_notas_similares(request.equipo, request.texto_referencia)


        propuesta_raw = generar_propuesta_contenido(
            resultado_transcripcion["text"],
            request.equipo,
            request.texto_referencia,
            request.tipo_contenido,
            notas_similares=notas_similares,
            segments=resultado_transcripcion.get("segments"),
        )

        propuesta_dict = json.loads(propuesta_raw)
        capitulos = propuesta_dict.get("capitulos") or []
        if capitulos:
            capitulos_texto = "\n".join(
                f"{c.get('tiempo', '00:00')} {c.get('titulo', '')}" for c in capitulos
            )
            propuesta_dict["descripcion"] = (
                f"{propuesta_dict.get('descripcion', '')}\n\nCapítulos:\n{capitulos_texto}"
            )

        # Si se usó recorte de rango, los timestamps de Whisper (y los que regresa GPT) son
        # relativos al segmento recortado — hay que sumar el offset para ubicarlos en el
        # video ORIGINAL (file_path sigue siendo el archivo completo).
        offset_seg = _tiempo_a_segundos(request.inicio) if request.inicio else 0

        thumbnails = []
        momentos = propuesta_dict.get("momentos_clave") or []
        print(f"🔍 momentos_clave recibidos de GPT: {momentos}")
        if momentos:
            thumb_dir = tempfile.mkdtemp(prefix="thumbnails_")
            for i, m in enumerate(momentos):
                try:
                    absoluto = offset_seg + _tiempo_a_segundos(m.get("tiempo", "00:00"))
                    frame_path = os.path.join(thumb_dir, f"frame_{i}.jpg")
                    subprocess.run(
                        ["ffmpeg", "-y", "-ss", str(absoluto), "-i", file_path,
                         "-frames:v", "1", "-q:v", "2", frame_path],
                        check=True, capture_output=True,
                    )
                    thumbnails.append({
                        "tiempo": m.get("tiempo"),
                        "frase": m.get("frase"),
                        "path": frame_path,
                    })
                except Exception as e:
                    print(f"❌ Error extrayendo frame {i} para thumbnail: {e}")
                    continue  # si un frame falla, no bloquea el resto de la propuesta

        else:
            print("⚠️ GPT no regresó momentos_clave — no se generarán thumbnails.")

        # Propuestas de shorts (1 a 10) con tiempos de inicio/fin ABSOLUTOS al video original.
        # Si falla, no bloquea el resto de la propuesta.
        propuestas_shorts = []
        try:
            propuestas_shorts = generar_propuestas_shorts(
                resultado_transcripcion.get("segments"),
                request.equipo,
                request.texto_referencia,
                analisis=propuesta_dict,
                offset_seg=offset_seg,
            )
            print(f"🎬 Shorts propuestos: {len(propuestas_shorts)}")
        except Exception as e:
            print(f"❌ Error generando propuestas de shorts: {e}")

        # Título, descripción, hashtags y etiquetas de cada short. Si falla, se cortan igual.
        try:
            propuestas_shorts = agregar_metadata_shorts(
                propuestas_shorts,
                resultado_transcripcion.get("segments"),
                request.equipo,
                request.texto_referencia,
                offset_seg=offset_seg,
            )
            con_metadata = sum(1 for p in propuestas_shorts if p.get("titulo"))
            print(f"📝 Metadata generada: {con_metadata}/{len(propuestas_shorts)}")
        except Exception as e:
            print(f"❌ Error generando metadata de los shorts: {e}")

        # Corte de los clips en formato original. Si falla, se entregan solo los tiempos.
        try:
            propuestas_shorts = generar_clips(
                file_path, propuestas_shorts, resultado_descarga.get("title") or video_id
            )
            cortados = sum(1 for p in propuestas_shorts if p.get("clip_path"))
            print(f"✂️ Clips cortados: {cortados}/{len(propuestas_shorts)}")
        except Exception as e:
            print(f"❌ Error cortando los clips: {e}")

        # Guarda las propuestas junto al video original. Si falla, no bloquea el proceso.
        shorts_txt_path = None
        try:
            shorts_txt_path = str(guardar_propuestas_shorts(
                propuestas_shorts, carpeta_video, nombre_txt
            ))
            print(f"💾 Propuestas guardadas en: {shorts_txt_path}")
        except Exception as e:
            print(f"❌ Error guardando las propuestas de shorts: {e}")

        propuesta = json.dumps(propuesta_dict, ensure_ascii=False)
        payload_transcripcion = {
            "video_id": video_id,
            "text": resultado_transcripcion["text"],
            "segments": resultado_transcripcion["segments"],
            "language": resultado_transcripcion["language"],
            "clasificacion": tema_data,
            "propuesta_contenido": propuesta,
        }
        guardar_en_volume(payload_transcripcion, video_id, tipo="transcripts")

        if youtube_id:
            registro["estatus"] = "obteniendo_metadata"
            guardar_en_volume(registro, registro_id, tipo="control")
            metadata = obtener_metadata_youtube(youtube_id)
            guardar_en_volume(metadata, youtube_id, tipo="metadata")

        registro["estatus"] = "completado"
        registro["video_id"] = video_id
        registro["propuesta_contenido"] = propuesta
        registro["transcripcion"] = resultado_transcripcion["text"]
        registro["transcripcion_txt"] = transcripcion_a_texto(
            resultado_transcripcion.get("segments"), resultado_transcripcion["text"]
        )
        registro["thumbnails"] = thumbnails
        guardar_en_volume(registro, registro_id, tipo="control")
        # Se agrega después de guardar: los shorts se entregan solo por Telegram, no a Databricks.
        registro["shorts_propuestos"] = propuestas_shorts
        registro["shorts_txt_path"] = shorts_txt_path
        registro["transcripcion_txt_path"] = transcripcion_txt_path

    except Exception as e:
        registro["estatus"] = "error"
        registro["error"] = str(e)
        guardar_en_volume(registro, registro_id, tipo="control")
        raise HTTPException(status_code=500, detail=str(e))

    return registro
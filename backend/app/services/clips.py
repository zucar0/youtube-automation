"""
Corte de los shorts propuestos (formato original) con ffmpeg y envío por Telegram.

Uso:
    # Backend (control.py): agrega 'clip_path' / 'clip_telegram_path' / 'clip_error' a cada propuesta
    propuestas = generar_clips(file_path, propuestas, video_id)

    # Bot (telegram_bot.py)
    await enviar_clips(context.bot, chat_id, propuestas)

Se recodifica (en vez de usar -c copy) para que el corte caiga en el tiempo exacto y no en el
keyframe más cercano. Se conserva la resolución y proporción del video original.
"""
import logging
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from app.config import settings
from app.services.shorts_metadata import formatear_metadata

logger = logging.getLogger(__name__)

LIMITE_VIDEO_BYTES = 49_000_000   # la Bot API estándar acepta hasta 50 MB; dejamos margen
AUDIO_KBPS = 128
TIMEOUT_FFMPEG_SEG = 900


def _duracion_seg(ruta: Path) -> float:
    salida = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(ruta)],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.strip()
    try:
        return float(salida)
    except ValueError:      # ffprobe regresa 'N/A' en archivos sin contenido
        return 0.0


def _slug(texto: str, largo: int) -> str:
    """Texto apto para nombre de archivo: sin acentos ni símbolos, y recortado."""
    sin_acentos = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", sin_acentos).strip("-").lower()[:largo].strip("-")


def _ruta_libre(directorio: Path, base: str) -> Path:
    """Agrega _2, _3... si el nombre ya existe, para no sobrescribir clips anteriores."""
    ruta, n = directorio / f"{base}.mp4", 2
    while ruta.exists():
        ruta, n = directorio / f"{base}_{n}.mp4", n + 1
    return ruta


def _avisar(mensaje: str) -> None:
    """print con flush para que el avance se vea en la terminal al momento."""
    print(mensaje, flush=True)


def _correr_con_avance(cmd: list[str], duracion: float, etiqueta: str) -> None:
    """Corre ffmpeg y muestra el porcentaje, leyendo lo que reporta con -progress."""
    # stderr va a un archivo temporal para que no se llene el pipe y se trabe ffmpeg
    with tempfile.TemporaryFile() as errores:
        proceso = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errores, text=True)
        limite = threading.Timer(TIMEOUT_FFMPEG_SEG, proceso.kill)
        limite.start()
        siguiente = 10
        try:
            for linea in proceso.stdout:
                clave, _, valor = linea.strip().partition("=")
                if clave != "out_time_us" or not valor.isdigit():
                    continue
                porcentaje = min(100, int(int(valor) / 1_000_000 / duracion * 100))
                if porcentaje >= siguiente:
                    _avisar(f"   ⏳ {etiqueta}: {porcentaje}%")
                    siguiente = (porcentaje // 10 + 1) * 10
            proceso.wait()
        finally:
            limite.cancel()
            if proceso.poll() is None:
                proceso.kill()
                proceso.wait()

        if proceso.returncode != 0:
            errores.seek(0)
            raise subprocess.CalledProcessError(proceso.returncode, cmd, stderr=errores.read())


def _ejecutar_ffmpeg(origen: str, destino: Path, inicio: float, duracion: float,
                     opciones_video: list[str], etiqueta: str) -> None:
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
        "-nostats", "-progress", "pipe:1",
        "-ss", f"{inicio:.3f}", "-i", origen, "-t", f"{duracion:.3f}",
        "-map", "0:v:0", "-map", "0:a:0?",       # primer video y primer audio (si hay)
        "-c:v", "libx264", "-preset", "veryfast", *opciones_video,
        "-pix_fmt", "yuv420p",                   # compatibilidad con celulares
        # libx264 con yuv420p exige ancho y alto pares
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
        "-movflags", "+faststart",
        str(destino),
    ]
    _correr_con_avance(cmd, duracion, etiqueta)

    # Si el tiempo cae fuera del video, ffmpeg termina "bien" pero deja un .mp4 vacío
    if not destino.is_file() or _duracion_seg(destino) < 1:
        destino.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg no generó el clip (¿el tiempo está fuera del video?)")


def _comprimir_para_telegram(origen: str, destino: Path, inicio: float, duracion: float,
                             etiqueta: str) -> bool:
    """Genera una copia que quepa en Telegram. Regresa False si aun así se pasa del límite."""
    # 90% del presupuesto total, para dejar margen al contenedor y a los picos de bitrate
    total_kbps = LIMITE_VIDEO_BYTES * 8 * 0.90 / duracion / 1000
    video_kbps = int(total_kbps - AUDIO_KBPS)
    _ejecutar_ffmpeg(origen, destino, inicio, duracion, [
        "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps}k",
    ], etiqueta)
    return destino.stat().st_size <= LIMITE_VIDEO_BYTES


def generar_clips(video_path: str, propuestas: list[dict], nombre_video: str) -> list[dict]:
    """
    Corta un .mp4 por cada propuesta en <downloads_path>/clips/<AAAA-MM-DD>/, una carpeta por
    día compartida entre todos los videos. Nombre de cada archivo:
      <hora>_<número>_<gancho>__<video>.mp4
    Si la propuesta trae metadata, deja junto al clip un .txt con el mismo nombre.
    Regresa copias de las propuestas con:
      clip_path           ruta del clip en buena calidad (para editar/publicar)
      clip_telegram_path  ruta del archivo a enviar (None si no cabe en Telegram)
      clip_error          mensaje de error, si falló ese corte
    Un clip que falle no detiene a los demás.
    """
    if not propuestas:
        return []

    ahora = datetime.now()          # hora local de la máquina que corre el backend
    video = _slug(nombre_video, 40) or "video"
    # Ruta absoluta: el bot corre en otro proceso y puede tener otro directorio de trabajo
    directorio = (Path(settings.downloads_path) / "clips" / ahora.strftime("%Y-%m-%d")).resolve()
    directorio.mkdir(parents=True, exist_ok=True)
    total = len(propuestas)
    _avisar(f"✂️ Cortando {total} clips en: {directorio}")

    resultado = []
    for n, propuesta in enumerate(propuestas, start=1):
        p = {**propuesta, "clip_path": None, "clip_telegram_path": None, "clip_error": None}
        try:
            inicio = float(p["inicio"])
            duracion = float(p["fin"]) - inicio
            gancho = _slug(p.get("gancho", ""), 60) or "short"
            # La hora agrupa y ordena los clips de una misma corrida
            clip = _ruta_libre(directorio, f"{ahora:%H%M}_{n:02d}_{gancho}__{video}")
            etiqueta = f"Clip {n}/{total}"
            _avisar(f"▶️ {etiqueta} ({duracion:.0f}s de video)")
            reloj = time.monotonic()
            _ejecutar_ffmpeg(video_path, clip, inicio, duracion, ["-crf", "21"], etiqueta)
            p["clip_path"] = str(clip)

            metadata = formatear_metadata(p)
            if metadata:
                try:
                    clip.with_suffix(".txt").write_text(metadata + "\n", encoding="utf-8")
                except OSError as e:     # no debe impedir que el clip se entregue
                    logger.warning(f"No pude guardar el .txt del short {n}: {e}")

            if clip.stat().st_size <= LIMITE_VIDEO_BYTES:
                p["clip_telegram_path"] = str(clip)
            else:
                ligero = clip.with_name(f"{clip.stem}_telegram.mp4")
                _avisar(f"🗜️ {etiqueta}: pesa mucho para Telegram, comprimiendo copia...")
                if _comprimir_para_telegram(video_path, ligero, inicio, duracion,
                                            f"{etiqueta} (copia)"):
                    p["clip_telegram_path"] = str(ligero)
            _avisar(f"✅ {etiqueta} listo en {time.monotonic() - reloj:.0f}s")
        except subprocess.CalledProcessError as e:
            detalle = e.stderr.decode("utf-8", errors="replace").strip()[-300:]
            p["clip_error"] = detalle or "ffmpeg falló"
            logger.error(f"Error cortando el short {n}: {detalle}")
            _avisar(f"❌ Falló el clip {n}/{total}")
        except Exception as e:
            p["clip_error"] = str(e)
            logger.exception(f"Error cortando el short {n}")
            _avisar(f"❌ Falló el clip {n}/{total}: {e}")
        resultado.append(p)

    return resultado


async def _enviar_metadata(bot, chat_id, numero: int, propuesta: dict) -> None:
    """Va en mensaje aparte (el caption solo admite 1024 caracteres), en texto plano."""
    metadata = formatear_metadata(propuesta)
    if metadata:
        await bot.send_message(chat_id=chat_id, text=f"Short {numero}\n\n{metadata}"[:4096])


async def enviar_clips(bot, chat_id, propuestas: list[dict]) -> None:
    """Manda cada clip como video y enseguida su metadata. Si uno falla, sigue con los demás."""
    for n, p in enumerate(propuestas, start=1):
        ruta = p.get("clip_telegram_path")
        encabezado = f"✂️ Short {n}: {p.get('inicio_txt', '')} → {p.get('fin_txt', '')}"

        if not ruta or not Path(ruta).is_file():
            if p.get("clip_path"):
                aviso = f"{encabezado}\n⚠️ No pude enviarlo por Telegram. Está en: {p['clip_path']}"
            else:
                aviso = f"{encabezado}\n⚠️ No se pudo cortar. Revisa la terminal del backend."
            await bot.send_message(chat_id=chat_id, text=aviso)
            await _enviar_metadata(bot, chat_id, n, p)
            continue

        try:
            with open(ruta, "rb") as video:
                await bot.send_video(
                    chat_id=chat_id,
                    video=video,
                    caption=f"{encabezado}\n🎯 {p.get('gancho', '')}"[:1024],
                    supports_streaming=True,
                    # Los timeouts por defecto son muy cortos para subir video
                    read_timeout=300,
                    write_timeout=300,
                    connect_timeout=60,
                )
        except Exception as e:
            logger.exception(f"Error enviando el short {n}")
            await bot.send_message(
                chat_id=chat_id,
                text=f"{encabezado}\n⚠️ Error al enviarlo ({e}). Está en: {p.get('clip_path')}",
            )

        await _enviar_metadata(bot, chat_id, n, p)

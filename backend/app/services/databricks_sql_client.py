import logging
import time
import uuid
import json
from datetime import datetime, timezone

from databricks import sql
from databricks.sql.exc import Error as DatabricksSqlError

from app.config import settings
from app.models.schemas import PendingDownload

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
BASE_DELAY_SECONDS = 2  # 2, 4, 8, 16, 32 -> ~62s de espera total máxima


def _get_connection():
    """
    Abre conexión al SQL Warehouse con retry-with-backoff.

    El warehouse serverless se auto-apaga tras inactividad y tarda unos
    segundos/minutos en despertar cuando llega una query nueva. Mientras
    despierta, la conexión puede fallar (BAD_REQUEST u otros errores
    transitorios). Reintentamos con espera creciente en vez de tronar
    en el primer intento.
    """
    last_error = None
    for intento in range(1, MAX_RETRIES + 1):
        try:
            return sql.connect(
                server_hostname=settings.databricks_host,
                http_path=settings.databricks_http_path,
                access_token=settings.databricks_token,
            )
        except DatabricksSqlError as e:
            last_error = e
            if intento == MAX_RETRIES:
                break
            delay = BASE_DELAY_SECONDS * (2 ** (intento - 1))
            logger.warning(
                "Fallo al conectar a Databricks (intento %d/%d): %s. "
                "Reintentando en %ds (el warehouse podría estar despertando)...",
                intento, MAX_RETRIES, e, delay,
            )
            time.sleep(delay)

    logger.error("No se pudo conectar a Databricks tras %d intentos", MAX_RETRIES)
    raise last_error


async def guardar_en_cola_pendiente(data: PendingDownload) -> str:
    registro_id = str(uuid.uuid4())
    with _get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO workspace.youtube_automation.bronze_pending_download
                (id, url, fuente, equipo, contexto, chat_id, metadata_liviana, estado, fecha_creacion)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pendiente', ?)
            """, (
                registro_id, data.url, data.fuente, data.equipo, data.contexto,
                data.chat_id, json.dumps(data.metadata_liviana),
                datetime.now(timezone.utc)
            ))
    return registro_id


async def actualizar_propuesta_generada(registro_id: str, propuesta: dict):
    with _get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE workspace.youtube_automation.bronze_pending_download
                SET propuesta_generada = ?
                WHERE id = ?
            """, (
                json.dumps(propuesta),
                registro_id,
            ))
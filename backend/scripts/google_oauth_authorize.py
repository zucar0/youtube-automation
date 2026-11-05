"""
Corre esto UNA SOLA VEZ, en tu máquina local (no en Railway):

    cd backend
    python scripts/google_oauth_authorize.py

Abre el navegador, entras con la cuenta de Google que va a ser dueña
del Drive/Sheet, autorizas, y se guarda token.json (con refresh_token)
en la ruta configurada en GOOGLE_OAUTH_TOKEN_PATH (por defecto token.json).

Requisitos antes de correr esto:
  1. En Google Cloud Console: crear proyecto, habilitar Drive API y
     Sheets API, crear credencial OAuth "Desktop app", descargar el JSON
     y guardarlo en la ruta de GOOGLE_CREDENTIALS_PATH (por defecto
     credentials.json).
  2. Que ese token.json y credentials.json NO se suban a git
     (ya deberían estar en .gitignore).
"""
import sys
from pathlib import Path

# Permite correr el script desde backend/ sin instalar el paquete
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.google_auth import run_local_authorization_flow  # noqa: E402

if __name__ == "__main__":
    run_local_authorization_flow()
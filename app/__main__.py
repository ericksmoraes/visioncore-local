"""Inicia o VisionCore lendo endereço e porta do .env:  python -m app"""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

import uvicorn

host = os.getenv("VISIONCORE_HOST", "127.0.0.1")
port = int(os.getenv("VISIONCORE_PORT", "8000"))
print(f"VisionCore: interface em http://127.0.0.1:{port}")
if host not in ("127.0.0.1", "localhost"):
    print(f"Acesso pela rede ativo ({host}:{port}): só a API /api/v1 responde a outros computadores.")
uvicorn.run("app.main:app", host=host, port=port, log_level="info")

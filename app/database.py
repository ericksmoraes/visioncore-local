import os
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Carrega o .env da pasta do projeto, se existir (antes era ignorado).
try:
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:  # python-dotenv é opcional
    pass

DATABASE_URL = os.getenv("VISIONCORE_DB", "sqlite:///./visioncore.db")
IS_SQLITE = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False, "timeout": 30} if IS_SQLITE else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)

if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        # WAL permite que o worker grave eventos enquanto a interface lê.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


MIGRATIONS = {
    "cameras": {
        "roi": "TEXT",
        "detection_types": "VARCHAR(80) NOT NULL DEFAULT 'plate'",
        "analysis_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "alert_unauthorized": "BOOLEAN NOT NULL DEFAULT 1",
        "plate_absence_s": "INTEGER NOT NULL DEFAULT 30",
        "plate_repeat_s": "INTEGER NOT NULL DEFAULT 0",
        "trigger_mode": "VARCHAR(12) NOT NULL DEFAULT 'continuous'",
        "trigger_window_s": "INTEGER NOT NULL DEFAULT 10",
        "motion_threshold": "FLOAT NOT NULL DEFAULT 0.02",
        "plate_strict": "BOOLEAN NOT NULL DEFAULT 1",
        "analysis_zoom": "FLOAT NOT NULL DEFAULT 1.0",
        "native_resolution": "BOOLEAN NOT NULL DEFAULT 0",
    },
    "plate_events": {
        "access_status": "VARCHAR(20) NOT NULL DEFAULT 'unknown'",
        "authorized_id": "INTEGER",
        "alert": "BOOLEAN NOT NULL DEFAULT 0",
        "alert_ack": "BOOLEAN NOT NULL DEFAULT 0",
        "last_seen_at": "DATETIME",
        "sightings": "INTEGER NOT NULL DEFAULT 1",
    },
}


def run_migrations():
    """Adiciona colunas novas em bancos criados por versões anteriores."""
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    with engine.begin() as conn:
        for table, columns in MIGRATIONS.items():
            if table not in tables:
                continue
            existing = {col["name"] for col in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))

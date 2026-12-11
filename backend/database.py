import os
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv(Path(__file__).resolve().parent / ".env")

MYSQL_USER = os.getenv("MYSQL_USER", "root").strip()
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "").strip()
MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1").strip()
MYSQL_PORT = os.getenv("MYSQL_PORT", "3306").strip()
MYSQL_DB = os.getenv("MYSQL_DB", "OriginX_db").strip()

# Auto-create the MySQL database if it does not exist yet
try:
    _bootstrap_url = (
        f"mysql+pymysql://{MYSQL_USER}:{quote_plus(MYSQL_PASSWORD)}@{MYSQL_HOST}:{MYSQL_PORT}/?charset=utf8mb4"
    )
    _bootstrap_engine = create_engine(_bootstrap_url)
    with _bootstrap_engine.connect() as conn:
        conn.execute(
            text(
                f"CREATE DATABASE IF NOT EXISTS `{MYSQL_DB}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        )
        conn.commit()
    _bootstrap_engine.dispose()
except Exception as _boot_exc:
    print(f"[WARN] Could not auto-create MySQL database '{MYSQL_DB}': {_boot_exc}")

SQLALCHEMY_DATABASE_URL = (
    f"mysql+pymysql://{MYSQL_USER}:{quote_plus(MYSQL_PASSWORD)}@{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DB}?charset=utf8mb4"
)

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=3600,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def check_db_connection() -> dict:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {
            "connected": True,
            "dialect": "mysql",
            "host": f"{MYSQL_HOST}:{MYSQL_PORT}",
            "database": MYSQL_DB,
        }
    except Exception as exc:
        return {
            "connected": False,
            "dialect": "mysql",
            "host": f"{MYSQL_HOST}:{MYSQL_PORT}",
            "database": MYSQL_DB,
            "error": str(exc),
        }


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
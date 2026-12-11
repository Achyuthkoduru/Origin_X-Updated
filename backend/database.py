import os
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv(Path(__file__).resolve().parent / ".env")

BASE_DIR = Path(__file__).resolve().parent
SQLITE_FALLBACK_URL = f"sqlite:///{BASE_DIR / 'originx.db'}"

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
MYSQL_USER = os.getenv("MYSQL_USER", "root").strip()
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "").strip()
MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1").strip()
MYSQL_PORT = os.getenv("MYSQL_PORT", "3306").strip()
MYSQL_DB = os.getenv("MYSQL_DB", "OriginX_db").strip()

ACTIVE_DIALECT = "sqlite"
ACTIVE_HOST = "local"
ACTIVE_DB = "originx.db"


def _build_engine():
    global ACTIVE_DIALECT, ACTIVE_HOST, ACTIVE_DB

    # 1. Use explicit DATABASE_URL if provided (e.g., cloud MySQL/Postgres on Render)
    if DATABASE_URL:
        connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
        eng = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
        ACTIVE_DIALECT = eng.dialect.name
        ACTIVE_HOST = "configured-url"
        ACTIVE_DB = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
        return eng

    # 2. Try MySQL (auto-create DB if reachable)
    try:
        bootstrap_url = (
            f"mysql+pymysql://{MYSQL_USER}:{quote_plus(MYSQL_PASSWORD)}@{MYSQL_HOST}:{MYSQL_PORT}/?charset=utf8mb4"
        )
        bootstrap_engine = create_engine(bootstrap_url, connect_args={"connect_timeout": 3})
        with bootstrap_engine.connect() as conn:
            conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{MYSQL_DB}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )
            conn.commit()
        bootstrap_engine.dispose()

        mysql_url = (
            f"mysql+pymysql://{MYSQL_USER}:{quote_plus(MYSQL_PASSWORD)}@{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DB}?charset=utf8mb4"
        )
        eng = create_engine(
            mysql_url,
            pool_pre_ping=True,
            pool_recycle=3600,
            connect_args={"connect_timeout": 5},
        )
        ACTIVE_DIALECT = "mysql"
        ACTIVE_HOST = f"{MYSQL_HOST}:{MYSQL_PORT}"
        ACTIVE_DB = MYSQL_DB
        return eng
    except Exception as exc:
        print(f"[INFO] MySQL unavailable ({MYSQL_HOST}:{MYSQL_PORT}), falling back to SQLite: {exc}")
        ACTIVE_DIALECT = "sqlite"
        ACTIVE_HOST = "local"
        ACTIVE_DB = "originx.db"
        return create_engine(
            SQLITE_FALLBACK_URL,
            connect_args={"check_same_thread": False},
        )


engine = _build_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def check_db_connection() -> dict:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {
            "connected": True,
            "dialect": ACTIVE_DIALECT,
            "host": ACTIVE_HOST,
            "database": ACTIVE_DB,
        }
    except Exception as exc:
        return {
            "connected": False,
            "dialect": ACTIVE_DIALECT,
            "host": ACTIVE_HOST,
            "database": ACTIVE_DB,
            "error": str(exc),
        }


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

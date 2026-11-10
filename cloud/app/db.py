from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATA_DIR, DB_PATH, DEBUG_DIR, MEDIA_DIR


class Base(DeclarativeBase):
    pass


engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    from app import models  # noqa: F401

    Base.metadata.create_all(engine)
    _add_missing_columns()


# 老库补列：create_all 不会给已有表加列。type, default
_NEW_COLUMNS: dict[str, list[tuple[str, str, str | None]]] = {
    "tasks": [
        ("title", "VARCHAR(512)", None),
        ("params_json", "TEXT", None),
        ("prices_json", "TEXT", None),
        ("user_id", "INTEGER", None),
        ("account_id", "INTEGER", None),
        ("worker_id", "INTEGER", None),
        ("last_worker_id", "INTEGER", None),
        ("attempts", "INTEGER", "0"),
        ("max_attempts", "INTEGER", "3"),
        ("claimed_at", "DATETIME", None),
        ("lease_expires_at", "DATETIME", None),
        ("borrowed", "BOOLEAN", "0"),
    ],
}


def _add_missing_columns() -> None:
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table, columns in _NEW_COLUMNS.items():
            if table not in tables:
                continue
            have = {col["name"] for col in inspector.get_columns(table)}
            for name, sql_type, default in columns:
                if name in have:
                    continue
                clause = f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"
                if default is not None:
                    clause += f" NOT NULL DEFAULT {default}"
                conn.execute(text(clause))

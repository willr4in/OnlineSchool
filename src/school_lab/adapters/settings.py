"""Параметры подключения к PostgreSQL для API и Alembic."""

import os

from sqlalchemy.engine import URL


def database_url() -> str | URL:
    if url := os.environ.get("SCHOOL_LAB_DATABASE_URL"):
        return url
    return URL.create(
        "postgresql+asyncpg",
        username=os.environ["SCHOOL_LAB_DB_USER"],
        password=os.environ["SCHOOL_LAB_DB_PASSWORD"],
        host=os.environ["SCHOOL_LAB_DB_HOST"],
        port=int(os.environ.get("SCHOOL_LAB_DB_PORT", "5432")),
        database=os.environ["SCHOOL_LAB_DB_NAME"],
    )

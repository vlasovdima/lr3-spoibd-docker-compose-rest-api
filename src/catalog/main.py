"""Сервис каталога оборудования с хранением записей в PostgreSQL."""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
import psycopg
from psycopg.rows import dict_row

# Параметры подключения берём из окружения, чтобы не зашивать пароль в исходный код
DB_URL = os.environ["DATABASE_URL"]
MAX_PG_INT = 2_147_483_647


class ItemIn(BaseModel):
    """Схема для создания новой позиции оборудования."""

    name: str = Field(min_length=3, max_length=100)
    quantity: int = Field(ge=0, le=MAX_PG_INT)

    @field_validator("name")
    @classmethod
    def check_name_not_blank(cls, value: str) -> str:
        # Отсекаем строки из одних пробелов, которые формально проходят min_length
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Название должно содержать не менее 3 символов без учёта пробелов")
        return cleaned


class ItemQuantityPatch(BaseModel):
    """Схема для обновления количества оборудования на складе."""

    quantity: int = Field(ge=0, le=MAX_PG_INT)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Создаём таблицу при первом старте сервиса, чтобы чистая БД сразу принимала запросы
    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity >= 0)
            )
            """
        )
    yield


app = FastAPI(title="Catalog Service", lifespan=lifespan)


@app.get("/healthz")
def healthz():
    """Проверяет не только работу процесса Python, но и соединение с PostgreSQL."""
    try:
        with psycopg.connect(DB_URL, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="База данных временно недоступна")


@app.get("/items")
def list_items(min_quantity: int | None = Query(default=None, ge=0, le=MAX_PG_INT)):
    """Возвращает позиции оборудования; при задании min_quantity фильтрует на уровне SQL."""
    try:
        with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
            if min_quantity is not None:
                return conn.execute(
                    "SELECT id, name, quantity FROM items WHERE quantity >= %s ORDER BY id",
                    (min_quantity,),
                ).fetchall()
            return conn.execute(
                "SELECT id, name, quantity FROM items ORDER BY id"
            ).fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Не удалось получить список оборудования")


@app.post("/items", status_code=201)
def create_item(item: ItemIn):
    """Сохраняет новую позицию оборудования в таблице items."""
    try:
        with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
            return conn.execute(
                "INSERT INTO items (name, quantity) VALUES (%s, %s) "
                "RETURNING id, name, quantity",
                (item.name, item.quantity),
            ).fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Не удалось сохранить запись в базу данных")


@app.patch("/items/{item_id}")
def update_item_quantity(item_id: int, patch: ItemQuantityPatch):
    """Обновляет количество существующего оборудования в PostgreSQL."""
    # Защищаемся от выхода идентификатора за диапазон 32-битного INTEGER в PostgreSQL
    if item_id < 1 or item_id > MAX_PG_INT:
        raise HTTPException(status_code=404, detail="Позиция оборудования не найдена")

    try:
        with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
            updated = conn.execute(
                "UPDATE items SET quantity = %s WHERE id = %s "
                "RETURNING id, name, quantity",
                (patch.quantity, item_id),
            ).fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Ошибка при обновлении записи в базе данных")

    if updated is None:
        raise HTTPException(status_code=404, detail="Позиция оборудования не найдена")
    return updated

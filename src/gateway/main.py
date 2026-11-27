"""Публичный шлюз REST API: принимает запросы клиента и обращается к catalog."""

import logging
import os

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

# Имя catalog внутри сети Docker Compose разрешается встроенным DNS
CATALOG_URL = os.getenv("CATALOG_URL", "http://catalog:8000")
REQUEST_TIMEOUT = httpx.Timeout(connect=2.0, read=5.0, write=5.0, pool=5.0)
MAX_PG_INT = 2_147_483_647

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gateway")

app = FastAPI(title="Equipment Gateway API")


class ItemIn(BaseModel):
    """Схема входных данных при добавлении оборудования через шлюз."""

    name: str = Field(min_length=3, max_length=100)
    quantity: int = Field(ge=0, le=MAX_PG_INT)

    @field_validator("name")
    @classmethod
    def check_name_not_blank(cls, value: str) -> str:
        # Проверяем, что после удаления пробелов осталось хотя бы 3 символа
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Название должно содержать не менее 3 символов без учёта пробелов")
        return cleaned


class ItemQuantityPatch(BaseModel):
    """Схема для изменения количества оборудования."""

    quantity: int = Field(ge=0, le=MAX_PG_INT)


async def forward(method: str, path: str, payload=None, params=None) -> JSONResponse:
    """Передаёт запрос в сервис каталога и скрывает внутренние сетевые детали."""
    url = f"{CATALOG_URL}{path}"
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.request(method, url, json=payload, params=params)
    except httpx.ConnectTimeout as exc:
        # При остановке контейнера сеть Docker может держать SYN до тайм-аута — считаем сервис недоступным
        logger.error("Тайм-аут подключения к каталогу (%s %s): %s", method, path, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Сервис каталога временно недоступен")
    except httpx.TimeoutException as exc:
        logger.warning("Превышен тайм-аут ответа от каталога (%s %s): %s", method, path, type(exc).__name__)
        raise HTTPException(status_code=504, detail="Сервис каталога не успел ответить за отведённое время")
    except httpx.RequestError as exc:
        logger.error("Ошибка соединения с каталогом (%s %s): %s", method, path, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Сервис каталога временно недоступен")

    try:
        content = response.json()
    except ValueError:
        logger.error("Некорректный JSON от каталога (%s %s, HTTP %s)", method, path, response.status_code)
        raise HTTPException(status_code=502, detail="Внутренний сервис каталога вернул некорректный ответ")

    return JSONResponse(status_code=response.status_code, content=content)


@app.get("/healthz")
def healthz():
    """Проверяет только факт работы самого процесса gateway."""
    return {"status": "ok"}


@app.get("/api/status")
async def full_status():
    """Проверяет всю цепочку gateway -> catalog -> PostgreSQL без раскрытия секретов."""
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.get(f"{CATALOG_URL}/healthz")
        data = response.json()
        catalog_ok = response.status_code == 200 and data.get("status") == "ok"
    except httpx.TimeoutException:
        logger.warning("Проверка /api/status: тайм-аут при опросе каталога")
        catalog_ok = False
    except (httpx.RequestError, ValueError) as exc:
        logger.warning("Проверка /api/status: каталог недоступен (%s)", type(exc).__name__)
        catalog_ok = False

    if not catalog_ok:
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "gateway": "ok", "catalog": "unavailable"},
        )

    return {"status": "ok", "gateway": "ok", "catalog": "ok"}


@app.get("/api/items")
async def items(min_quantity: int | None = Query(default=None, ge=0, le=MAX_PG_INT)):
    """Возвращает список оборудования с необязательным фильтром min_quantity."""
    params = {"min_quantity": min_quantity} if min_quantity is not None else None
    return await forward("GET", "/items", params=params)


@app.post("/api/items")
async def add_item(item: ItemIn):
    """Создаёт новую запись оборудования через сервис каталога."""
    return await forward("POST", "/items", payload=item.model_dump())


@app.patch("/api/items/{item_id}")
async def update_item(item_id: int, patch: ItemQuantityPatch):
    """Обновляет количество оборудования по идентификатору."""
    return await forward("PATCH", f"/items/{item_id}", payload=patch.model_dump())

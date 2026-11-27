"""Автотесты ЛР №3: проверка структуры Compose, REST API каталога, шлюза и отказоустойчивости."""

import importlib.util
import os
import re
from pathlib import Path

import httpx
import psycopg
import pytest
import yaml
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"


def load_module(module_name: str, file_path: Path):
    """Загружает модуль по пути, чтобы оба файла main.py не конфликтовали в sys.modules."""
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


os.environ.setdefault("DATABASE_URL", "postgresql://labuser:testpass@db:5432/equipment")
catalog_mod = load_module("catalog_main", SRC_DIR / "catalog" / "main.py")
gateway_mod = load_module("gateway_main", SRC_DIR / "gateway" / "main.py")


class FakeCursor:
    """Минимальная имитация результата SQL-запроса PostgreSQL для изолированных тестов."""

    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConnection:
    """Хранит таблицу items в памяти и исполняет параметризованные SQL-запросы каталога."""

    def __init__(self, store: dict):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql: str, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith("CREATE TABLE IF NOT EXISTS items"):
            return FakeCursor([])
        if normalized == "SELECT 1":
            return FakeCursor([(1,)])
        if normalized == "SELECT id, name, quantity FROM items WHERE quantity >= %s ORDER BY id":
            min_qty = params[0]
            rows = [dict(r) for r in self.store["rows"] if r["quantity"] >= min_qty]
            return FakeCursor(sorted(rows, key=lambda r: r["id"]))
        if normalized == "SELECT id, name, quantity FROM items ORDER BY id":
            rows = [dict(r) for r in self.store["rows"]]
            return FakeCursor(sorted(rows, key=lambda r: r["id"]))
        if normalized.startswith("INSERT INTO items (name, quantity) VALUES (%s, %s)"):
            name, qty = params
            if qty < 0:
                raise psycopg.errors.CheckViolation("items_quantity_check")
            self.store["seq"] += 1
            row = {"id": self.store["seq"], "name": name, "quantity": qty}
            self.store["rows"].append(row)
            return FakeCursor([dict(row)])
        if normalized.startswith("UPDATE items SET quantity = %s WHERE id = %s"):
            qty, item_id = params
            if qty < 0:
                raise psycopg.errors.CheckViolation("items_quantity_check")
            for row in self.store["rows"]:
                if row["id"] == item_id:
                    row["quantity"] = qty
                    return FakeCursor([dict(row)])
            return FakeCursor([])
        raise AssertionError(f"Неожиданный SQL-запрос в тесте: {normalized}")


@pytest.fixture()
def fake_db(monkeypatch):
    """Подменяет psycopg.connect на хранилище в памяти для автономного запуска pytest."""
    store = {"seq": 0, "rows": []}

    def _connect(dsn, **kwargs):
        if store.get("broken"):
            raise psycopg.OperationalError("connection refused")
        return FakeConnection(store)

    monkeypatch.setattr(catalog_mod.psycopg, "connect", _connect)
    return store


@pytest.fixture()
def wired_gateway(fake_db, monkeypatch):
    """Связывает gateway с catalog через ASGI-транспорт httpx без реальной сети."""
    transport = httpx.ASGITransport(app=catalog_mod.app)
    real_async_client = httpx.AsyncClient

    def _make_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.httpx, "AsyncClient", _make_client)
    return TestClient(gateway_mod.app)


def test_compose_and_repo_hygiene():
    """Проверяет compose.yaml, .env.example, Dockerfile и защиту .gitignore."""
    compose = yaml.safe_load((SRC_DIR / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]

    assert set(services.keys()) == {"db", "catalog", "gateway"}
    assert "ports" not in services["db"]
    assert "pgdata" in compose["volumes"]
    assert services["gateway"]["ports"] == ["127.0.0.1:8000:8000"]
    assert services["gateway"]["environment"]["CATALOG_URL"] == "http://catalog:8000"
    assert "@db:5432/" in services["catalog"]["environment"]["DATABASE_URL"]
    assert services["catalog"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert services["gateway"]["depends_on"]["catalog"]["condition"] == "service_healthy"

    env_example = (SRC_DIR / ".env.example").read_text(encoding="utf-8")
    assert "POSTGRES_DB=" in env_example
    assert "POSTGRES_USER=" in env_example
    assert "POSTGRES_PASSWORD=" in env_example

    root_gitignore = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in root_gitignore
    assert "defense_prep/" in root_gitignore

    for svc in ("catalog", "gateway"):
        dockerfile = (SRC_DIR / svc / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM python:3.12-slim" in dockerfile
        assert "EXPOSE 8000" in dockerfile
        assert "--host" in dockerfile and "0.0.0.0" in dockerfile


def test_catalog_crud_and_validation(fake_db):
    """Проверяет CRUD, граничные значения и SQL-валидацию на стороне catalog."""
    with TestClient(catalog_mod.app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/items").json() == []

        # Позитивное создание и граничное количество 0
        r1 = client.post("/items", json={"name": "Проектор", "quantity": 3})
        assert r1.status_code == 201
        assert r1.json() == {"id": 1, "name": "Проектор", "quantity": 3}

        r2 = client.post("/items", json={"name": "  Монитор  ", "quantity": 0})
        assert r2.status_code == 201
        assert r2.json() == {"id": 2, "name": "Монитор", "quantity": 0}

        # SQL-инъекция в имени сохраняется как обычная строка за счёт параметризации
        r_sqli = client.post("/items", json={"name": "Сканер'; DROP TABLE items; --", "quantity": 7})
        assert r_sqli.status_code == 201
        assert len(fake_db["rows"]) == 3

        # Ошибочные входные данные
        assert client.post("/items", json={"name": "Негатив", "quantity": -1}).status_code == 422
        assert client.post("/items", json={"name": "   ", "quantity": 2}).status_code == 422
        assert client.post("/items", json={"name": "АБ", "quantity": 2}).status_code == 422
        assert client.post("/items", json={"name": "Переполнение", "quantity": 9999999999}).status_code == 422

        # Фильтрация в SQL по min_quantity
        filtered = client.get("/items", params={"min_quantity": 3})
        assert filtered.status_code == 200
        assert [row["id"] for row in filtered.json()] == [1, 3]
        assert client.get("/items", params={"min_quantity": -1}).status_code == 422

        # Редактирование количества (PATCH) и 404 для отсутствующих ID
        patched = client.patch("/items/1", json={"quantity": 12})
        assert patched.status_code == 200
        assert patched.json()["quantity"] == 12
        assert client.patch("/items/999", json={"quantity": 5}).status_code == 404
        assert client.patch("/items/-1", json={"quantity": 5}).status_code == 404
        assert client.patch("/items/1", json={"quantity": -3}).status_code == 422


def test_gateway_end_to_end_and_status(wired_gateway, fake_db):
    """Проверяет полный проход запросов gateway -> catalog -> БД и /api/status."""
    assert wired_gateway.get("/healthz").json() == {"status": "ok"}
    st = wired_gateway.get("/api/status")
    assert st.status_code == 200
    assert st.json() == {"status": "ok", "gateway": "ok", "catalog": "ok"}

    created = wired_gateway.post("/api/items", json={"name": "Осциллограф", "quantity": 4})
    assert created.status_code == 201
    item_id = created.json()["id"]

    wired_gateway.post("/api/items", json={"name": "Паяльник", "quantity": 1})

    patched = wired_gateway.patch(f"/api/items/{item_id}", json={"quantity": 9})
    assert patched.status_code == 200
    assert patched.json() == {"id": item_id, "name": "Осциллограф", "quantity": 9}

    filtered = wired_gateway.get("/api/items", params={"min_quantity": 5})
    assert filtered.status_code == 200
    assert filtered.json() == [{"id": item_id, "name": "Осциллограф", "quantity": 9}]

    # Проверка недоступности БД в цепочке: /healthz шлюза жив, а /api/status возвращает 503
    fake_db["broken"] = True
    assert wired_gateway.get("/healthz").status_code == 200
    degraded = wired_gateway.get("/api/status")
    assert degraded.status_code == 503
    assert degraded.json() == {"status": "degraded", "gateway": "ok", "catalog": "unavailable"}


def test_gateway_resilience_without_secret_leaks(monkeypatch):
    """Проверяет 503, 504 и 502 на шлюзе без утечки внутренних адресов и секретов."""

    def _patch_client(exc_or_response):
        class StubClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

            async def request(self, *args, **kwargs):
                if isinstance(exc_or_response, Exception):
                    raise exc_or_response
                return exc_or_response

            async def get(self, *args, **kwargs):
                if isinstance(exc_or_response, Exception):
                    raise exc_or_response
                return exc_or_response

        monkeypatch.setattr(gateway_mod.httpx, "AsyncClient", StubClient)

    client = TestClient(gateway_mod.app)

    # 1. Каталог остановлен / недоступен (ConnectError и ConnectTimeout) -> 503
    for exc in (
        httpx.ConnectError("All connection attempts failed"),
        httpx.ConnectTimeout("connect timed out"),
    ):
        _patch_client(exc)
        r_down = client.get("/api/items")
        assert r_down.status_code == 503
        assert "catalog:8000" not in r_down.text
        assert "postgresql" not in r_down.text.lower()

    r_status_down = client.get("/api/status")
    assert r_status_down.status_code == 503
    assert r_status_down.json() == {"status": "degraded", "gateway": "ok", "catalog": "unavailable"}

    # 2. Тайм-аут чтения ответа при живом соединении с каталогом -> 504
    _patch_client(httpx.ReadTimeout("timed out"))
    r_timeout = client.get("/api/items")
    assert r_timeout.status_code == 504
    assert "catalog:8000" not in r_timeout.text

    # 3. Некорректный не-JSON ответ от внутреннего сервиса -> 502
    bad_resp = httpx.Response(status_code=500, text="<html>broken</html>")
    _patch_client(bad_resp)
    r_bad = client.get("/api/items")
    assert r_bad.status_code == 502
    assert not re.search(r"http://|postgresql://|traceback", r_bad.text, re.IGNORECASE)

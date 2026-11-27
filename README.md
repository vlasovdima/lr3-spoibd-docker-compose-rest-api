# ЛР №3: Контейнеризация многосервисного Python-приложения с REST API, PostgreSQL и Docker Compose

- **Дисциплина:** Структуры программного обеспечения и базы данных
- **Выполнил:** Власов Дмитрий (гр. М3О-236БВ-25)

## Архитектура системы

Система учёта оборудования состоит из трёх контейнеров в общей внутренней сети Docker Compose:

```text
Клиент (браузер / curl / PowerShell)
   │  http://127.0.0.1:8000
   ▼
gateway (FastAPI, порт 8000 наружу)
   │  http://catalog:8000 (внутренний DNS Docker Compose)
   ▼
catalog (FastAPI, порт 8000 только внутри сети)
   │  postgresql://...@db:5432/equipment
   ▼
db (PostgreSQL 17 + том pgdata)
```

## Структура проекта

- `src/compose.yaml` — описание трёх сервисов (`db`, `catalog`, `gateway`), проверок готовности и тома `pgdata`
- `src/.env.example` — шаблон переменных окружения без настоящих паролей
- `src/catalog/` — сервис каталога оборудования (`Dockerfile`, `requirements.txt`, `main.py`)
- `src/gateway/` — публичный API-шлюз (`Dockerfile`, `requirements.txt`, `main.py`)
- `tests/` — автотесты API, валидации, граничных случаев и сценариев отказоустойчивости
- `docs/` — отчёт по ГОСТ 7.32-2017
- `screenshots/` — скриншоты работы контейнеров и запросов

## Быстрый запуск через Docker Compose

1. Перейдите в папку `src/` и создайте локальный файл `.env` на основе шаблона:

```powershell
cd src
Copy-Item .env.example .env
```

При желании измените `POSTGRES_PASSWORD` в `.env` (без спецсимволов URL вроде `@`, `/`, `:`, `#`, `%`). Файл `.env` добавлен в `.gitignore` и не публикуется в Git.

2. Проверьте конфигурацию и поднимите все три сервиса:

```bash
docker compose config
docker compose up --build -d
docker compose ps
```

3. Остановка без потери данных в базе:

```bash
docker compose down
```

(Ключ `-v` удаляет том `pgdata`, поэтому при проверке сохранности данных его использовать нельзя.)

## Основные маршруты шлюза (`http://localhost:8000`)

- `GET /healthz` — проверка готовности самого процесса `gateway`
- `GET /api/status` — сквозная проверка цепочки `gateway -> catalog -> db`
- `GET /api/items` — список оборудования (поддерживает `?min_quantity=N` с фильтрацией в PostgreSQL)
- `POST /api/items` — добавление позиции (`{"name": "Проектор", "quantity": 3}`)
- `PATCH /api/items/{id}` — изменение количества (`{"quantity": 5}`)

## Запуск автотестов

```bash
pytest -v tests/
```

## Репозиторий

Исходный код проекта доступен на GitHub: https://github.com/vlasovdima/lr3-spoibd-docker-compose-rest-api

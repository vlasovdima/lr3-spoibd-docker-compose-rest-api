"""Сквозная проверка всех 12 требований ЛР №3 на реальных контейнерах Docker Compose."""

import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
BASE_URL = "http://127.0.0.1:8000"


def run_compose(*args: str, check: bool = True) -> str:
    """Выполняет docker compose в папке src и возвращает stdout."""
    cmd = ["docker", "compose", *args]
    res = subprocess.run(
        cmd,
        cwd=str(SRC_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (res.stdout + "\n" + res.stderr).strip()
    if check and res.returncode != 0:
        raise RuntimeError(f"Ошибка команды {' '.join(cmd)} (код {res.returncode}):\n{out}")
    return out


def wait_until_ready(url: str, expected_status: int = 200, timeout_sec: float = 45.0) -> httpx.Response:
    """Ждёт готовности HTTP-эндпоинта после старта или перезапуска контейнеров."""
    deadline = time.time() + timeout_sec
    last_err = None
    while time.time() < deadline:
        try:
            resp = httpx.get(url, timeout=3.0)
            if resp.status_code == expected_status:
                return resp
            last_err = f"HTTP {resp.status_code}: {resp.text}"
        except httpx.RequestError as exc:
            last_err = str(exc)
        time.sleep(1.0)
    raise TimeoutError(f"Не дождались HTTP {expected_status} от {url}: {last_err}")


def main():
    report_lines = []

    def record(num: int, title: str, result: str):
        line = f"[{num:02d}] {title}: {result}"
        print(line)
        report_lines.append(line)

    # Чистый старт с нуля: удаляем прошлые тестовые контейнеры и том перед прогоном
    run_compose("down", "-v", check=False)

    # Проверка 1: docker compose config
    run_compose("config", "-q")
    record(1, "docker compose config", "OK (конфигурация валидна)")

    # Сборка и запуск всех 3 сервисов
    up_out = run_compose("up", "--build", "-d")
    wait_until_ready(f"{BASE_URL}/api/status", expected_status=200, timeout_sec=60.0)

    # Проверка 2: docker compose ps
    ps_out = run_compose("ps")
    for svc in ("db", "catalog", "gateway"):
        assert svc in ps_out, f"Сервис {svc} не найден в docker compose ps"
    record(2, "docker compose ps", "OK (все три сервиса запущены)")

    # Проверка 3: GET /healthz и GET /api/status
    r_hz = httpx.get(f"{BASE_URL}/healthz", timeout=5.0)
    r_st = httpx.get(f"{BASE_URL}/api/status", timeout=5.0)
    assert r_hz.status_code == 200 and r_hz.json() == {"status": "ok"}
    assert r_st.status_code == 200 and r_st.json() == {"status": "ok", "gateway": "ok", "catalog": "ok"}
    record(3, "GET /healthz и /api/status", f"OK (HTTP 200: {r_st.json()})")

    # Проверка 4: GET /api/items на пустой БД
    r_empty = httpx.get(f"{BASE_URL}/api/items", timeout=5.0)
    assert r_empty.status_code == 200 and r_empty.json() == []
    record(4, "GET /api/items (чистая БД)", f"OK (HTTP 200: {r_empty.json()})")

    # Проверка 5: POST /api/items
    r_p1 = httpx.post(f"{BASE_URL}/api/items", json={"name": "Проектор", "quantity": 3}, timeout=5.0)
    r_p2 = httpx.post(f"{BASE_URL}/api/items", json={"name": "Осциллограф", "quantity": 10}, timeout=5.0)
    assert r_p1.status_code == 201 and r_p2.status_code == 201
    created_id = r_p1.json()["id"]
    record(5, "POST /api/items", f"OK (HTTP 201: {r_p1.json()})")

    # Проверка 6: POST с отрицательным количеством и пустой строкой
    r_neg = httpx.post(f"{BASE_URL}/api/items", json={"name": "Ошибка", "quantity": -1}, timeout=5.0)
    r_blank = httpx.post(f"{BASE_URL}/api/items", json={"name": "   ", "quantity": 2}, timeout=5.0)
    assert r_neg.status_code == 422 and r_blank.status_code == 422
    items_after_bad = httpx.get(f"{BASE_URL}/api/items", timeout=5.0).json()
    assert len(items_after_bad) == 2
    record(6, "POST с отрицательным количеством", "OK (HTTP 422, в БД по-прежнему 2 записи)")

    # Проверка 7: PATCH существующего объекта
    r_patch = httpx.patch(f"{BASE_URL}/api/items/{created_id}", json={"quantity": 8}, timeout=5.0)
    assert r_patch.status_code == 200 and r_patch.json()["quantity"] == 8
    record(7, "PATCH существующего объекта", f"OK (HTTP 200: {r_patch.json()})")

    # Проверка 8: PATCH неизвестного id и невалидный quantity
    r_404 = httpx.patch(f"{BASE_URL}/api/items/9999", json={"quantity": 5}, timeout=5.0)
    r_422_patch = httpx.patch(f"{BASE_URL}/api/items/{created_id}", json={"quantity": -5}, timeout=5.0)
    assert r_404.status_code == 404 and r_422_patch.status_code == 422
    record(8, "PATCH неизвестного id", f"OK (HTTP 404: {r_404.json()})")

    # Проверка 9: min_quantity (SQL-фильтрация на PostgreSQL) + неверный параметр
    r_filt = httpx.get(f"{BASE_URL}/api/items", params={"min_quantity": 9}, timeout=5.0)
    r_filt_bad = httpx.get(f"{BASE_URL}/api/items", params={"min_quantity": -1}, timeout=5.0)
    assert r_filt.status_code == 200
    assert [x["name"] for x in r_filt.json()] == ["Осциллограф"]
    assert r_filt_bad.status_code == 422
    record(9, "GET /api/items?min_quantity=9", f"OK (HTTP 200: {r_filt.json()}, -1 -> HTTP 422)")

    # Доп. проверка внутреннего DNS из контейнера gateway -> http://catalog:8000/items
    dns_out = run_compose(
        "exec", "-T", "gateway",
        "python", "-c",
        "import urllib.request; print(urllib.request.urlopen('http://catalog:8000/items').status)",
    )
    assert dns_out.strip().endswith("200"), f"Неожиданный ответ внутреннего DNS: {dns_out}"
    print(f"[DNS] Внутренний запрос gateway -> http://catalog:8000/items: статус {dns_out.strip()}")

    # Проверка 10: остановка catalog -> gateway возвращает 503 без утечки секретов
    run_compose("stop", "catalog")
    r_503 = httpx.get(f"{BASE_URL}/api/items", timeout=10.0)
    r_st_down = httpx.get(f"{BASE_URL}/api/status", timeout=10.0)
    assert r_503.status_code == 503, f"Ожидали 503, получили {r_503.status_code}: {r_503.text}"
    assert "catalog:8000" not in r_503.text
    assert r_st_down.status_code == 503 and r_st_down.json()["catalog"] == "unavailable"
    gw_logs_503 = run_compose("logs", "--tail=15", "gateway")
    record(10, "Остановка catalog -> gateway 503", f"OK (HTTP 503: {r_503.json()})")

    # Проверка 11: повторный запуск catalog -> восстановление работы
    run_compose("start", "catalog")
    wait_until_ready(f"{BASE_URL}/api/status", expected_status=200, timeout_sec=45.0)
    r_rec = httpx.get(f"{BASE_URL}/api/items", timeout=5.0)
    assert r_rec.status_code == 200 and len(r_rec.json()) == 2
    record(11, "Повторный запуск catalog", "OK (доступ к данным восстановлен, HTTP 200)")

    # Проверка 12: docker compose down / up -d БЕЗ -v -> сохранность созданных и изменённых записей
    run_compose("down")
    run_compose("up", "-d")
    wait_until_ready(f"{BASE_URL}/api/status", expected_status=200, timeout_sec=45.0)
    r_persist = httpx.get(f"{BASE_URL}/api/items", timeout=5.0)
    assert r_persist.status_code == 200
    saved = r_persist.json()
    assert len(saved) == 2
    assert saved[0]["name"] == "Проектор" and saved[0]["quantity"] == 8
    assert saved[1]["name"] == "Осциллограф" and saved[1]["quantity"] == 10
    record(12, "down / up без -v (сохранность в томе pgdata)", f"OK ({saved})")

    # Сохраняем протокол живого прогона в tests/docker_e2e_output.txt для отчёта и сверки фактов
    e2e_log = ROOT_DIR / "tests" / "docker_e2e_output.txt"
    e2e_log.write_text(
        "\n".join(report_lines)
        + "\n\n=== docker compose ps ===\n"
        + ps_out
        + "\n\n=== gateway logs (during 503) ===\n"
        + gw_logs_503
        + "\n\n=== final items JSON ===\n"
        + json.dumps(saved, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print(f"\n[E2E SUCCESS] Все 12 проверок пройдены! Лог сохранён: {e2e_log}")


if __name__ == "__main__":
    main()

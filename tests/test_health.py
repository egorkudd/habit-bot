"""Проверка здоровья (раздел 7.3): БД, миграции на версии кода, отметка «бот жив», getMe, диск, память."""

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestServer

from habit_bot import health
from habit_bot.app import write_heartbeat
from habit_bot.kernel import migrations
from scripts.fake_bot_api import create_app


def test_light_check_ok(migrated_env: dict[str, str], clock: Any) -> None:
    """Здоровый бот: база открывается, схема на версии кода, свежая отметка."""
    write_heartbeat(Path(migrated_env["DATA_DIR"]), clock.now())
    result = health.run_checks(migrated_env, full=False)
    assert result["ok"] is True
    assert set(result["checks"]) == {"database", "migrations", "heartbeat"}


def test_docker_probe_skips_full_check_dependencies(migrated_env: dict[str, str]) -> None:
    """Запуск healthcheck без флагов пропускает импорты для CLI и Telegram."""
    data_dir = Path(migrated_env["DATA_DIR"])
    write_heartbeat(data_dir, datetime.now(UTC))
    marker = data_dir / ".head"
    marker.write_text(migrations.head_revision(), encoding="ascii")
    code = """
import sys
from pathlib import Path
from habit_bot.kernel import migrations

migrations.MIGRATIONS_DIR = Path(sys.argv.pop())
before = set(sys.modules)
from habit_bot.health import main

status = main()
assert not (set(sys.modules) - before) & {"argparse", "asyncio"}
sys.exit(status)
"""
    run = subprocess.run(
        [sys.executable, "-c", code, str(marker.parent)],
        env={**os.environ, **migrated_env}, capture_output=True, text=True, check=True,
    )
    assert run.stdout.startswith("✅ здоров")


def test_no_database(base_env: dict[str, str]) -> None:
    """Нет базы — проверка не пройдена, миграции пропущены."""
    result = health.run_checks(base_env, full=False)
    assert result["ok"] is False
    assert result["checks"]["database"]["ok"] is False
    assert result["checks"]["migrations"]["detail"] == "пропущено: нет базы"


def test_image_migration_head(migrated_env: dict[str, str], tmp_path: Path, monkeypatch: Any) -> None:
    """В образе быстрая проверка сравнивает ревизию БД с файлом, созданным при сборке."""
    db_path = Path(migrated_env["DATA_DIR"]) / "bot.db"
    head = migrations.head_revision()
    marker = tmp_path / ".head"
    monkeypatch.setattr(migrations, "MIGRATIONS_DIR", tmp_path)
    marker.write_text(f"{head}\n", encoding="ascii")
    assert health.check_migrations(db_path)["ok"] is True
    marker.write_text("other_revision\n", encoding="ascii")
    assert health.check_migrations(db_path)["code"] == "DB-MIGRATION"


def test_stale_or_missing_heartbeat(migrated_env: dict[str, str], clock: Any) -> None:
    """Бот завис или не запустился: отметки нет или она старше 90 секунд."""
    assert health.run_checks(migrated_env, full=False)["checks"]["heartbeat"]["detail"] == "бот ещё не отметился"
    data_dir = Path(migrated_env["DATA_DIR"])
    write_heartbeat(data_dir, clock.now())
    old = time.time() - 600
    os.utime(data_dir / "tmp" / "heartbeat", (old, old))
    assert health.run_checks(migrated_env, full=False)["ok"] is False


def test_migrations_mismatch(migrated_env: dict[str, str]) -> None:
    """Схема не на версии кода — код DB-MIGRATION."""
    import sqlite3

    con = sqlite3.connect(Path(migrated_env["DATA_DIR"]) / "bot.db")
    con.execute("UPDATE alembic_version SET version_num='0000_old'")
    con.commit()
    con.close()
    check = health.run_checks(migrated_env, full=False)["checks"]["migrations"]
    assert check["ok"] is False
    assert check["code"] == "DB-MIGRATION"


def test_broken_database_file(base_env: dict[str, str]) -> None:
    """Повреждённый файл базы — понятная ошибка."""
    data_dir = Path(base_env["DATA_DIR"])
    data_dir.mkdir(parents=True)
    (data_dir / "bot.db").write_bytes(b"not a database at all, just text" * 10)
    assert health.check_database(data_dir / "bot.db")["ok"] is False


def test_config_error(base_env: dict[str, str]) -> None:
    """С ошибками в настройках проверка сразу не пройдена и показывает список."""
    result = health.run_checks({**base_env, "BOT_TOKEN": ""}, full=True)
    assert result["ok"] is False
    assert "CFG-TOKEN" in result["checks"]["config"]["detail"]


async def test_full_check_with_fake_telegram(migrated_env: dict[str, str], clock: Any, no_network: None) -> None:
    """Полная проверка: getMe отвечает (поддельный Bot API на localhost — без реального Telegram)."""
    write_heartbeat(Path(migrated_env["DATA_DIR"]), clock.now())
    server = TestServer(create_app(poll_delay=0))
    await server.start_server()
    try:
        env = {**migrated_env, "BOT_API_BASE": f"http://127.0.0.1:{server.port}"}
        import asyncio

        result = await asyncio.to_thread(health.run_checks, env, full=True)
    finally:
        await server.close()
    assert result["checks"]["telegram"] == {
        "ok": True, "detail": "getMe отвечает: @habit_test_bot", "critical": True,
    }
    assert {"disk", "memory"} <= set(result["checks"])


def test_telegram_unreachable(migrated_env: dict[str, str], no_network: None) -> None:
    """Telegram не отвечает — код TG-NET."""
    env = {**migrated_env, "BOT_API_BASE": "http://127.0.0.1:9"}
    check = health.check_telegram(health.load_settings(env, health.KNOWN_MODULES))
    assert check["ok"] is False
    assert check["code"] == "TG-NET"


def test_disk_and_memory(tmp_path: Path) -> None:
    """Диск и память — предупреждения, а не причина перезапуска."""
    disk = health.check_disk(tmp_path / "missing")
    assert disk["critical"] is False and 0 <= disk["percent"] <= 100
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1000000 kB\nMemAvailable: 51200 kB\n", encoding="utf-8")
    memory = health.check_memory(meminfo)
    assert memory["free_mb"] == 50
    assert memory["ok"] is False
    assert health.check_memory(tmp_path / "нет")["ok"] is True


def test_main_output(migrated_env: dict[str, str], clock: Any, capsys: Any) -> None:
    """Код выхода 0 — здоров; JSON для сценариев, текст для людей."""
    write_heartbeat(Path(migrated_env["DATA_DIR"]), clock.now())
    assert health.main(["--json"], env=migrated_env) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert health.main([], env={**migrated_env, "BOT_TOKEN": ""}) == 1
    assert capsys.readouterr().out.startswith("❌ не здоров")
    text = health.format_text({"ok": True, "checks": {
        "disk": {"ok": False, "detail": "диск занят на 85%", "critical": False}}})
    assert text == "✅ здоров\n⚠️ disk: диск занят на 85%"

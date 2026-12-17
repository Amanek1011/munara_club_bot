"""Резервная копия базы: все таблицы в одном файле .json.gz.

Бот сам присылает копию владельцам бота (ADMIN_ID) раз в день и по команде /backup.
Восстановить в ПУСТУЮ базу (например, новую в Neon):

    set DATABASE_URL=postgresql://…           (в PowerShell: $env:DATABASE_URL = "postgresql://…")
    python backup.py restore backup_2026-12-17.json.gz

Таблицы создаются как при обычном запуске бота, затем в них копируются строки и
счётчики id выставляются после самых больших id из копии.
"""
import asyncio
import gzip
import json
import re
import sys
from datetime import date, datetime, time
from decimal import Decimal

import asyncpg

import db as db_module

FORMAT = 1


def tables() -> list[str]:
    """Таблицы в порядке создания: так ссылки (REFERENCES) всегда указывают на уже заполненные."""
    return re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", db_module.SCHEMA)


def _encode(value):
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}
    if isinstance(value, date):
        return {"$d": value.isoformat()}
    if isinstance(value, time):
        return {"$t": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$n": str(value)}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    return value


def _decode(value):
    if isinstance(value, dict):
        if "$dt" in value:
            return datetime.fromisoformat(value["$dt"])
        if "$d" in value:
            return date.fromisoformat(value["$d"])
        if "$t" in value:
            return time.fromisoformat(value["$t"])
        if "$n" in value:
            return Decimal(value["$n"])
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


async def _existing(conn) -> set[str]:
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    return {r["tablename"] for r in rows}


async def dump(pool: asyncpg.Pool) -> bytes:
    """Снимок всех таблиц бота в одной транзакции (согласованный на один момент)."""
    data = {"format": FORMAT, "created_at": datetime.now().astimezone().isoformat(), "tables": {}}
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        existing = await _existing(conn)
        for table in tables():
            if table not in existing:
                continue
            rows = await conn.fetch(f'SELECT * FROM "{table}"')
            data["tables"][table] = [{k: _encode(v) for k, v in r.items()} for r in rows]
    return gzip.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"))


def summary(raw: bytes) -> str:
    data = json.loads(gzip.decompress(raw))
    t = data["tables"]
    return (f"залов: {len(t.get('gyms', []))}, спортсменов: {len(t.get('athletes', []))}, "
            f"оплат: {len(t.get('payments', []))}")


async def restore(pool: asyncpg.Pool, raw: bytes) -> dict[str, int]:
    """Заливает копию в пустую базу. Таблицы уже должны быть созданы (Database.create_tables)."""
    data = json.loads(gzip.decompress(raw))
    if data.get("format") != FORMAT:
        raise ValueError("Неизвестный формат копии")
    counts = {}
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM gyms)"):
            raise RuntimeError("В базе уже есть залы — восстанавливать можно только в пустую базу")
        existing = await _existing(conn)
        for table in tables():
            rows = data["tables"].get(table) or []
            if table not in existing or not rows:
                continue
            columns = [r["attname"] for r in await conn.fetch(
                """SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass
                   AND attnum > 0 AND NOT attisdropped""", table)]
            cols = [c for c in rows[0] if c in columns]
            await conn.execute(f'DELETE FROM "{table}"')  # служебные строки, созданные при запуске
            await conn.copy_records_to_table(
                table, columns=cols, records=[tuple(_decode(r.get(c)) for c in cols) for r in rows])
            counts[table] = len(rows)
            seq = await conn.fetchval("SELECT pg_get_serial_sequence($1, 'id')", table) if "id" in cols else None
            if seq:
                await conn.execute(f'SELECT setval($1, (SELECT COALESCE(MAX(id), 1) FROM "{table}"))', seq)
    return counts


async def _restore_cli(path: str) -> None:
    from config import config  # здесь: восстановлению нужны только DATABASE_URL и настройки по умолчанию

    with open(path, "rb") as f:
        raw = f.read()
    database = db_module.Database(**config.db_params)
    await database.connect()
    try:
        await database.create_tables(
            defaults=db_module.GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days))))
        counts = await restore(database.pool, raw)
    finally:
        await database.disconnect()
    print("Восстановлено:", ", ".join(f"{t} — {n}" for t, n in counts.items()))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "restore":
        print(__doc__)
        sys.exit(1)
    asyncio.run(_restore_cli(sys.argv[2]))

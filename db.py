"""Работа с PostgreSQL.

ID спортсменов стабильны и никогда не перенумеровываются. Порядковые номера
для показа считаются на стороне интерфейса.
Каждая оплата — отдельная запись в таблице payments (история). Поле
athletes.last_payment — кэш «последней оплаты», его всегда пересчитывает
_sync_last_payment() в той же транзакции.
"""
from datetime import date
from decimal import Decimal

import asyncpg

SCHEMA = """
CREATE TABLE IF NOT EXISTS athletes (
    id           SERIAL PRIMARY KEY,
    full_name    VARCHAR(100) NOT NULL,
    birth_date   DATE,
    last_payment DATE,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE athletes ALTER COLUMN last_payment DROP NOT NULL;
ALTER TABLE athletes ALTER COLUMN birth_date DROP NOT NULL;

CREATE TABLE IF NOT EXISTS payments (
    id          SERIAL PRIMARY KEY,
    athlete_id  INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    paid_on     DATE NOT NULL,
    amount      NUMERIC(10, 2) CHECK (amount IS NULL OR amount >= 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payments_athlete_idx ON payments (athlete_id, paid_on DESC);

-- Служебные значения бота (например, дата последнего напоминания)
CREATE TABLE IF NOT EXISTS bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Перенос старых данных: последняя оплата из athletes становится первой записью истории
INSERT INTO payments (athlete_id, paid_on)
SELECT a.id, a.last_payment
FROM athletes a
WHERE a.last_payment IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.athlete_id = a.id);
"""


class Database:
    def __init__(self, **connect_params):
        """connect_params — то, что принимает asyncpg: dsn=… или user/password/database/host/port."""
        self._params = connect_params
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(**self._params, min_size=1, max_size=5)

    async def disconnect(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def create_tables(self) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(SCHEMA)

    # ---------- спортсмены ----------
    async def list_athletes(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT id, full_name, birth_date, last_payment FROM athletes ORDER BY full_name, id"
        )

    async def get_athlete(self, athlete_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            "SELECT id, full_name, birth_date, last_payment FROM athletes WHERE id = $1",
            athlete_id,
        )

    async def add_athlete(
        self,
        full_name: str,
        birth_date: date | None,
        paid_on: date | None,
        amount: Decimal | None,
    ) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                "INSERT INTO athletes (full_name, birth_date) VALUES ($1, $2) RETURNING id",
                full_name, birth_date,
            )
            if paid_on is not None:
                await conn.execute(
                    "INSERT INTO payments (athlete_id, paid_on, amount) VALUES ($1, $2, $3)",
                    athlete_id, paid_on, amount,
                )
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    async def update_athlete(self, athlete_id: int, full_name: str, birth_date: date | None) -> bool:
        result = await self.pool.execute(
            "UPDATE athletes SET full_name = $1, birth_date = $2 WHERE id = $3",
            full_name, birth_date, athlete_id,
        )
        return result != "UPDATE 0"

    async def delete_athlete(self, athlete_id: int) -> bool:
        # История оплат удаляется каскадно (ON DELETE CASCADE)
        result = await self.pool.execute("DELETE FROM athletes WHERE id = $1", athlete_id)
        return result != "DELETE 0"

    # ---------- оплаты ----------
    async def list_payments(self, athlete_id: int, limit: int = 100) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT id, paid_on, amount FROM payments
               WHERE athlete_id = $1 ORDER BY paid_on DESC, id DESC LIMIT $2""",
            athlete_id, limit,
        )

    async def add_payment(self, athlete_id: int, paid_on: date, amount: Decimal | None) -> int | None:
        """Возвращает id оплаты или None, если спортсмена нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            # FOR UPDATE — чтобы спортсмена не удалили посреди транзакции
            exists = await conn.fetchval("SELECT 1 FROM athletes WHERE id = $1 FOR UPDATE", athlete_id)
            if not exists:
                return None
            payment_id = await conn.fetchval(
                "INSERT INTO payments (athlete_id, paid_on, amount) VALUES ($1, $2, $3) RETURNING id",
                athlete_id, paid_on, amount,
            )
            await self._sync_last_payment(conn, athlete_id)
        return payment_id

    async def delete_payment(self, payment_id: int) -> int | None:
        """Удаляет оплату. Возвращает athlete_id или None, если оплаты не было."""
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                "DELETE FROM payments WHERE id = $1 RETURNING athlete_id", payment_id
            )
            if athlete_id is not None:
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    async def month_income(self, first_day: date, last_day: date) -> Decimal:
        return await self.pool.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE paid_on BETWEEN $1 AND $2",
            first_day, last_day,
        )

    async def claim_reminder(self, day: date) -> bool:
        """Атомарно помечает, что напоминание за day отправляется.

        True — этот вызов первый за день и должен отправить напоминание; False — уже отправлено.
        Отметка хранится в базе, поэтому переживает перезапуски и сон хостинга.
        """
        claimed = await self.pool.fetchval(
            """INSERT INTO bot_state (key, value) VALUES ('last_reminder', $1)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
               WHERE bot_state.value <> EXCLUDED.value
               RETURNING key""",
            day.isoformat(),
        )
        return claimed is not None

    @staticmethod
    async def _sync_last_payment(conn: asyncpg.Connection, athlete_id: int) -> None:
        await conn.execute(
            """UPDATE athletes
               SET last_payment = (SELECT MAX(paid_on) FROM payments WHERE athlete_id = $1)
               WHERE id = $1""",
            athlete_id,
        )

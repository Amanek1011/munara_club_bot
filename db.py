"""Работа с PostgreSQL.

ID спортсменов стабильны и никогда не перенумеровываются.
Каждая оплата — отдельная запись в payments (история):
  * paid_on      — когда деньги фактически внесены (для дохода за месяц);
  * period_start — с какого дня начинается оплаченный месяц.
Поле athletes.last_payment — кэш MAX(period_start), его всегда пересчитывает
_sync_last_payment() в той же транзакции. Срок «оплачено до» = last_payment + 1 месяц
+ дни заморозок этого месяца (таблица freezes, расчёт в service.paid_until).
"""
from datetime import date
from decimal import Decimal

import asyncpg

import service
from service import Freeze

SCHEMA = """
-- Группы. Таблица могла остаться от прошлой версии бота — приводим её к нужному виду
CREATE TABLE IF NOT EXISTS groups (
    group_id   SERIAL PRIMARY KEY,
    group_name VARCHAR(50) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
UPDATE groups SET group_name = 'Группа ' || group_id WHERE group_name IS NULL;
ALTER TABLE groups ALTER COLUMN group_name SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS groups_name_uq ON groups (lower(group_name));

CREATE TABLE IF NOT EXISTS athletes (
    id           SERIAL PRIMARY KEY,
    full_name    VARCHAR(100) NOT NULL,
    birth_date   DATE,
    last_payment DATE,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE athletes ALTER COLUMN last_payment DROP NOT NULL;
ALTER TABLE athletes ALTER COLUMN birth_date DROP NOT NULL;
ALTER TABLE athletes ADD COLUMN IF NOT EXISTS group_id INTEGER;
-- При удалении группы спортсмены остаются, просто без группы (раньше было CASCADE — удаляло людей)
ALTER TABLE athletes DROP CONSTRAINT IF EXISTS athletes_group_id_fkey;
ALTER TABLE athletes ADD CONSTRAINT athletes_group_id_fkey
    FOREIGN KEY (group_id) REFERENCES groups(group_id) ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS payments (
    id           SERIAL PRIMARY KEY,
    athlete_id   INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    paid_on      DATE NOT NULL,
    period_start DATE,
    amount       NUMERIC(10, 2) CHECK (amount IS NULL OR amount >= 0),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS period_start DATE;
UPDATE payments SET period_start = paid_on WHERE period_start IS NULL;
ALTER TABLE payments ALTER COLUMN period_start SET NOT NULL;
CREATE INDEX IF NOT EXISTS payments_period_idx ON payments (athlete_id, period_start DESC);

-- Заморозки абонемента: end_date — день возвращения (не включительно), NULL — «до возвращения»
CREATE TABLE IF NOT EXISTS freezes (
    id         SERIAL PRIMARY KEY,
    athlete_id INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    start_date DATE NOT NULL,
    end_date   DATE CHECK (end_date IS NULL OR end_date > start_date),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS freezes_athlete_idx ON freezes (athlete_id, start_date);

-- Служебные значения бота (например, дата последнего напоминания)
CREATE TABLE IF NOT EXISTS bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Перенос данных самой первой версии: last_payment становится первой записью истории
INSERT INTO payments (athlete_id, paid_on, period_start)
SELECT a.id, a.last_payment, a.last_payment
FROM athletes a
WHERE a.last_payment IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.athlete_id = a.id);

UPDATE athletes a
SET last_payment = (SELECT MAX(period_start) FROM payments p WHERE p.athlete_id = a.id);
"""

ATHLETE_COLUMNS = """
    a.id, a.full_name, a.birth_date, a.last_payment, a.group_id, g.group_name
    FROM athletes a LEFT JOIN groups g ON g.group_id = a.group_id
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

    # ---------- группы ----------
    async def list_groups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT g.group_id AS id, g.group_name AS name, COUNT(a.id) AS athletes
               FROM groups g LEFT JOIN athletes a ON a.group_id = g.group_id
               GROUP BY g.group_id ORDER BY lower(g.group_name)"""
        )

    async def group_exists(self, group_id: int) -> bool:
        return bool(await self.pool.fetchval("SELECT 1 FROM groups WHERE group_id = $1", group_id))

    async def add_group(self, name: str) -> int | None:
        """None — группа с таким названием уже есть."""
        try:
            return await self.pool.fetchval(
                "INSERT INTO groups (group_name) VALUES ($1) RETURNING group_id", name
            )
        except asyncpg.UniqueViolationError:
            return None

    async def rename_group(self, group_id: int, name: str) -> bool | None:
        """True — переименовано, False — группы нет, None — название занято."""
        try:
            result = await self.pool.execute(
                "UPDATE groups SET group_name = $1 WHERE group_id = $2", name, group_id
            )
        except asyncpg.UniqueViolationError:
            return None
        return result != "UPDATE 0"

    async def delete_group(self, group_id: int) -> bool:
        # Спортсмены группы не удаляются: group_id станет NULL (ON DELETE SET NULL)
        result = await self.pool.execute("DELETE FROM groups WHERE group_id = $1", group_id)
        return result != "DELETE 0"

    # ---------- спортсмены ----------
    async def list_athletes(self) -> list[dict]:
        """Спортсмены с заморозками текущего периода (ключ 'freezes')."""
        rows = await self.pool.fetch(f"SELECT {ATHLETE_COLUMNS} ORDER BY a.full_name, a.id")
        freezes = await self._current_freezes(self.pool)
        return [{**r, "freezes": freezes.get(r["id"], [])} for r in rows]

    async def get_athlete(self, athlete_id: int) -> dict | None:
        row = await self.pool.fetchrow(f"SELECT {ATHLETE_COLUMNS} WHERE a.id = $1", athlete_id)
        if row is None:
            return None
        freezes = await self._current_freezes(self.pool, athlete_id)
        return {**row, "freezes": freezes.get(athlete_id, [])}

    @staticmethod
    async def _current_freezes(conn, athlete_id: int | None = None) -> dict[int, list[Freeze]]:
        """Заморозки, начатые в текущем оплаченном периоде (start_date >= last_payment)."""
        rows = await conn.fetch(
            """SELECT f.id, f.athlete_id, f.start_date, f.end_date
               FROM freezes f JOIN athletes a ON a.id = f.athlete_id
               WHERE f.start_date >= a.last_payment AND ($1::int IS NULL OR f.athlete_id = $1)
               ORDER BY f.start_date""",
            athlete_id,
        )
        result: dict[int, list[Freeze]] = {}
        for r in rows:
            result.setdefault(r["athlete_id"], []).append(Freeze(r["id"], r["start_date"], r["end_date"]))
        return result

    async def add_athlete(
        self,
        full_name: str,
        birth_date: date | None,
        group_id: int | None,
        paid_on: date | None,
        amount: Decimal | None,
    ) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                "INSERT INTO athletes (full_name, birth_date, group_id) VALUES ($1, $2, $3) RETURNING id",
                full_name, birth_date, group_id,
            )
            if paid_on is not None:
                await conn.execute(
                    """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                       VALUES ($1, $2, $2, $3)""",
                    athlete_id, paid_on, amount,
                )
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    async def update_athlete(
        self, athlete_id: int, full_name: str, birth_date: date | None, group_id: int | None
    ) -> bool:
        result = await self.pool.execute(
            "UPDATE athletes SET full_name = $1, birth_date = $2, group_id = $3 WHERE id = $4",
            full_name, birth_date, group_id, athlete_id,
        )
        return result != "UPDATE 0"

    async def delete_athlete(self, athlete_id: int) -> bool:
        # История оплат удаляется каскадно (ON DELETE CASCADE)
        result = await self.pool.execute("DELETE FROM athletes WHERE id = $1", athlete_id)
        return result != "DELETE 0"

    # ---------- оплаты ----------
    async def list_payments(self, athlete_id: int, limit: int = 100) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT id, paid_on, period_start, amount FROM payments
               WHERE athlete_id = $1 ORDER BY period_start DESC, id DESC LIMIT $2""",
            athlete_id, limit,
        )

    async def add_payment(
        self, athlete_id: int, paid_on: date, period_start: date, amount: Decimal | None
    ) -> int | None:
        """Оплата за период с period_start. Возвращает id оплаты или None, если спортсмена нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            # FOR UPDATE — чтобы спортсмена не удалили посреди транзакции
            exists = await conn.fetchval("SELECT 1 FROM athletes WHERE id = $1 FOR UPDATE", athlete_id)
            if not exists:
                return None
            payment_id = await conn.fetchval(
                """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                athlete_id, paid_on, period_start, amount,
            )
            await self._sync_last_payment(conn, athlete_id)
        return payment_id

    async def renew(self, athlete_id: int, today: date, amount: Decimal | None) -> tuple[int, date] | None:
        """Продлевает оплату на месяц, не сбивая дату: новый период начинается там,
        где закончился прошлый. Если оплат не было — с сегодняшнего дня.

        Возвращает (id оплаты, начало нового периода) или None, если спортсмена нет.
        Блокировка строки спортсмена не даёт двум одновременным нажатиям получить один период.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT last_payment FROM athletes WHERE id = $1 FOR UPDATE", athlete_id
            )
            if row is None:
                return None
            last = row["last_payment"]
            if last is None:
                period_start = today
            else:
                freezes = (await self._current_freezes(conn, athlete_id)).get(athlete_id, [])
                if any(f.is_active(today) for f in freezes):
                    raise service.ValidationError("Абонемент заморожен — сначала разморозьте его")
                # Новый месяц начинается там, где кончился прошлый (с учётом заморозок)
                period_start = service.paid_until(last, freezes, today)
            payment_id = await conn.fetchval(
                """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                athlete_id, today, period_start, amount,
            )
            await self._sync_last_payment(conn, athlete_id)
        return payment_id, period_start

    async def last_amount(self, athlete_id: int) -> Decimal | None:
        return await self.pool.fetchval(
            """SELECT amount FROM payments WHERE athlete_id = $1 AND amount IS NOT NULL
               ORDER BY period_start DESC, id DESC LIMIT 1""",
            athlete_id,
        )

    async def delete_payment(self, payment_id: int) -> int | None:
        """Удаляет оплату. Возвращает athlete_id или None, если оплаты не было."""
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                "DELETE FROM payments WHERE id = $1 RETURNING athlete_id", payment_id
            )
            if athlete_id is not None:
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    # ---------- заморозки ----------
    async def add_freeze(self, athlete_id: int, start: date, end: date | None, today: date) -> int | None:
        """Добавляет заморозку. None — спортсмена нет; ValidationError — заморозить нельзя."""
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT last_payment FROM athletes WHERE id = $1 FOR UPDATE", athlete_id
            )
            if row is None:
                return None
            freezes = (await self._current_freezes(conn, athlete_id)).get(athlete_id, [])
            service.check_new_freeze(start, end, row["last_payment"], freezes, today)
            return await conn.fetchval(
                "INSERT INTO freezes (athlete_id, start_date, end_date) VALUES ($1, $2, $3) RETURNING id",
                athlete_id, start, end,
            )

    async def stop_freeze(self, freeze_id: int, today: date) -> int | None:
        """«Разморозить»: заморозка заканчивается сегодня. Если она ещё не началась — удаляется.
        Возвращает athlete_id или None, если заморозки нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            f = await conn.fetchrow(
                "SELECT athlete_id, start_date, end_date FROM freezes WHERE id = $1 FOR UPDATE", freeze_id
            )
            if f is None:
                return None
            if f["start_date"] >= today:
                await conn.execute("DELETE FROM freezes WHERE id = $1", freeze_id)
            elif f["end_date"] is None or f["end_date"] > today:
                await conn.execute("UPDATE freezes SET end_date = $1 WHERE id = $2", today, freeze_id)
            return f["athlete_id"]

    async def delete_freeze(self, freeze_id: int) -> int | None:
        """Удаляет заморозку целиком (если её добавили по ошибке)."""
        return await self.pool.fetchval("DELETE FROM freezes WHERE id = $1 RETURNING athlete_id", freeze_id)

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
               SET last_payment = (SELECT MAX(period_start) FROM payments WHERE athlete_id = $1)
               WHERE id = $1""",
            athlete_id,
        )

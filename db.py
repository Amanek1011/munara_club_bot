"""Работа с PostgreSQL.

Бот обслуживает много залов. Каждый зал (gyms) видит только свои данные:
группы и спортсмены хранят gym_id, а оплаты и заморозки принадлежат залу через спортсмена.
Поэтому КАЖДЫЙ метод, работающий с данными зала, принимает gym_id и фильтрует по нему —
так один зал не может ни увидеть, ни изменить данные другого, даже подобрав чужой id.

Сотрудники (staff) — пользователи Telegram, привязанные к залу. Пока один пользователь
работает в одном зале. Роли:
  * owner   — владелец: всё, включая доход, настройки, сотрудников и журнал;
  * admin   — администратор: спортсмены, оплаты, заморозки, группы;
  * trainer — тренер: только спортсмены своих групп (staff.group_ids).
Новые сотрудники приходят по одноразовым ссылкам-приглашениям (invites).
Важные действия записываются в журнал (audit_log).

ID спортсменов стабильны и никогда не перенумеровываются.
Каждая оплата — отдельная запись в payments (история):
  * paid_on      — когда деньги фактически внесены (для дохода за месяц);
  * period_start — с какого дня начинается оплаченный месяц.
Поле athletes.last_payment — кэш MAX(period_start), его всегда пересчитывает
_sync_last_payment() в той же транзакции. Срок «оплачено до» = last_payment + 1 месяц
+ дни заморозок этого месяца (таблица freezes, расчёт в service.paid_until).
"""
import functools
import logging
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import asyncpg

import service
from service import Freeze

log = logging.getLogger(__name__)

SCHEMA = """
-- Залы и их настройки
CREATE TABLE IF NOT EXISTS gyms (
    id            SERIAL PRIMARY KEY,
    name          VARCHAR(80) NOT NULL,
    currency      VARCHAR(10) NOT NULL DEFAULT 'сом',
    reminder_time TIME NOT NULL DEFAULT '18:00',
    reminder_days SMALLINT[] NOT NULL DEFAULT '{0,2,4}',
    created_by    BIGINT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Сотрудники залов. Один человек может работать в нескольких залах
CREATE TABLE IF NOT EXISTS staff (
    user_id    BIGINT NOT NULL,
    gym_id     INTEGER NOT NULL REFERENCES gyms(id) ON DELETE CASCADE,
    role       VARCHAR(10) NOT NULL DEFAULT 'owner',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (gym_id, user_id)
);
-- Раньше ключом был только user_id (один человек — один зал)
DO $$
BEGIN
    IF (SELECT array_length(conkey, 1) FROM pg_constraint
        WHERE conrelid = 'staff'::regclass AND contype = 'p') = 1 THEN
        ALTER TABLE staff DROP CONSTRAINT staff_pkey;
        ALTER TABLE staff ADD PRIMARY KEY (gym_id, user_id);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS staff_user_idx ON staff (user_id);
-- Какой из своих залов пользователь открыл последним
CREATE TABLE IF NOT EXISTS user_gym (
    user_id BIGINT PRIMARY KEY,
    gym_id  INTEGER NOT NULL REFERENCES gyms(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS staff_gym_idx ON staff (gym_id);
ALTER TABLE staff ADD COLUMN IF NOT EXISTS name VARCHAR(100);
-- Группы тренера (для остальных ролей не используется)
ALTER TABLE staff ADD COLUMN IF NOT EXISTS group_ids INTEGER[] NOT NULL DEFAULT '{}';
ALTER TABLE staff DROP CONSTRAINT IF EXISTS staff_role_check;
ALTER TABLE staff ADD CONSTRAINT staff_role_check CHECK (role IN ('owner', 'admin', 'trainer'));

-- Одноразовые ссылки-приглашения сотрудников
CREATE TABLE IF NOT EXISTS invites (
    token      VARCHAR(32) PRIMARY KEY,
    gym_id     INTEGER NOT NULL REFERENCES gyms(id) ON DELETE CASCADE,
    role       VARCHAR(10) NOT NULL CHECK (role IN ('admin', 'trainer')),
    group_ids  INTEGER[] NOT NULL DEFAULT '{}',
    created_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_by    BIGINT,
    used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS invites_gym_idx ON invites (gym_id);

-- Журнал действий: кто и что сделал
CREATE TABLE IF NOT EXISTS audit_log (
    id         BIGSERIAL PRIMARY KEY,
    gym_id     INTEGER NOT NULL REFERENCES gyms(id) ON DELETE CASCADE,
    user_id    BIGINT,
    actor      VARCHAR(100),
    action     TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_gym_idx ON audit_log (gym_id, id DESC);

-- Группы. Таблица могла остаться от прошлой версии бота — приводим её к нужному виду
CREATE TABLE IF NOT EXISTS groups (
    group_id   SERIAL PRIMARY KEY,
    group_name VARCHAR(50) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
UPDATE groups SET group_name = 'Группа ' || group_id WHERE group_name IS NULL;
ALTER TABLE groups ALTER COLUMN group_name SET NOT NULL;
ALTER TABLE groups ADD COLUMN IF NOT EXISTS gym_id INTEGER REFERENCES gyms(id) ON DELETE CASCADE;
-- Название группы уникально внутри зала (раньше было уникально глобально)
DROP INDEX IF EXISTS groups_name_uq;
-- Группы, созданные тренером, ждут подтверждения владельца (status 'pending')
ALTER TABLE groups ADD COLUMN IF NOT EXISTS status VARCHAR(10) NOT NULL DEFAULT 'active';
ALTER TABLE groups ADD COLUMN IF NOT EXISTS requested_by BIGINT;
-- Название уникально только среди подтверждённых групп: заявка тренера его не занимает
DROP INDEX IF EXISTS groups_gym_name_uq;
CREATE UNIQUE INDEX IF NOT EXISTS groups_gym_active_name_uq ON groups (gym_id, lower(group_name))
    WHERE status = 'active';
-- У каждой группы свои время и дни напоминаний о должниках. Сначала копируем настройки зала
ALTER TABLE groups ADD COLUMN IF NOT EXISTS reminder_time TIME;
ALTER TABLE groups ADD COLUMN IF NOT EXISTS reminder_days SMALLINT[];
UPDATE groups g SET reminder_time = z.reminder_time, reminder_days = z.reminder_days
FROM gyms z WHERE z.id = g.gym_id AND (g.reminder_time IS NULL OR g.reminder_days IS NULL);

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
ALTER TABLE athletes ADD COLUMN IF NOT EXISTS gym_id INTEGER REFERENCES gyms(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS athletes_gym_idx ON athletes (gym_id);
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

-- Тарифы, число занятий и посещения больше не используются: таблицы и столбцы оставлены,
-- чтобы не потерять уже внесённые данные.
-- Тарифы зала: абонемент на месяц (с ограничением занятий или без) или разовое занятие
CREATE TABLE IF NOT EXISTS tariffs (
    id         SERIAL PRIMARY KEY,
    gym_id     INTEGER NOT NULL REFERENCES gyms(id) ON DELETE CASCADE,
    name       VARCHAR(60) NOT NULL,
    kind       VARCHAR(10) NOT NULL DEFAULT 'month' CHECK (kind IN ('month', 'single')),
    visits     INTEGER CHECK (visits IS NULL OR visits BETWEEN 1 AND 100),
    price      NUMERIC(10, 2) CHECK (price IS NULL OR price >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tariffs_gym_idx ON tariffs (gym_id);

-- Оплата: kind='month' — абонемент (продлевает срок), 'single' — разовое занятие (срок не меняет);
-- visits — сколько занятий входит в абонемент (NULL — без ограничений)
ALTER TABLE payments ADD COLUMN IF NOT EXISTS kind VARCHAR(10) NOT NULL DEFAULT 'month';
ALTER TABLE payments ADD COLUMN IF NOT EXISTS visits INTEGER;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS tariff_id INTEGER REFERENCES tariffs(id) ON DELETE SET NULL;

-- Посещения: один спортсмен — одна отметка в день
CREATE TABLE IF NOT EXISTS attendance (
    athlete_id INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    day        DATE NOT NULL,
    marked_by  BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (athlete_id, day)
);

-- Спортсмены и родители, подписанные на напоминания в Telegram
CREATE TABLE IF NOT EXISTS clients (
    user_id    BIGINT NOT NULL,
    athlete_id INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    name       VARCHAR(100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, athlete_id)
);
CREATE INDEX IF NOT EXISTS clients_athlete_idx ON clients (athlete_id);
-- Ссылка для подписки (можно отправить и спортсмену, и обоим родителям)
CREATE TABLE IF NOT EXISTS client_links (
    token      VARCHAR(32) PRIMARY KEY,
    athlete_id INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Какие напоминания спортсмену уже отправлены (чтобы не повторять)
CREATE TABLE IF NOT EXISTS client_notices (
    athlete_id INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
    notice     VARCHAR(40) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (athlete_id, notice)
);
ALTER TABLE gyms ADD COLUMN IF NOT EXISTS client_reminders BOOLEAN NOT NULL DEFAULT TRUE;

-- Подписка зала: plan_until — до какого дня оплачено (включительно), free_forever — без ограничений
-- (залы, созданные до появления подписки, и залы владельцев бота)
ALTER TABLE gyms ADD COLUMN IF NOT EXISTS plan_until DATE;
ALTER TABLE gyms ADD COLUMN IF NOT EXISTS free_forever BOOLEAN;
UPDATE gyms SET free_forever = TRUE WHERE free_forever IS NULL;
ALTER TABLE gyms ALTER COLUMN free_forever SET DEFAULT FALSE;
ALTER TABLE gyms ALTER COLUMN free_forever SET NOT NULL;
-- Когда владелец подтвердил согласие спортсменов на обработку данных и принял политику
ALTER TABLE gyms ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ;

-- История продлений подписки (Telegram Stars или вручную владельцем бота)
CREATE TABLE IF NOT EXISTS gym_plan_payments (
    id         SERIAL PRIMARY KEY,
    gym_id     INTEGER REFERENCES gyms(id) ON DELETE SET NULL,
    user_id    BIGINT,
    source     VARCHAR(10) NOT NULL CHECK (source IN ('stars', 'manual')),
    stars      INTEGER,
    days       INTEGER NOT NULL,
    charge_id  VARCHAR(255) UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Служебные значения бота (например, дата последнего напоминания зала)
CREATE TABLE IF NOT EXISTS bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Сотрудник, которого добавил или пригласил владелец, ждёт подтверждения разработчика (status 'pending')
ALTER TABLE staff ADD COLUMN IF NOT EXISTS status VARCHAR(10) NOT NULL DEFAULT 'active';
ALTER TABLE staff ADD COLUMN IF NOT EXISTS added_by BIGINT;
-- Разработчик может временно отключить зал
ALTER TABLE gyms ADD COLUMN IF NOT EXISTS blocked BOOLEAN NOT NULL DEFAULT FALSE;
-- Тренер попросил удалить свою группу — ждёт подтверждения владельца
ALTER TABLE groups ADD COLUMN IF NOT EXISTS delete_requested_by BIGINT;
-- «Напоминать спортсменам и родителям» — у каждой группы свой переключатель (сначала как у зала)
ALTER TABLE groups ADD COLUMN IF NOT EXISTS client_reminders BOOLEAN;
UPDATE groups g SET client_reminders = z.client_reminders
FROM gyms z WHERE z.id = g.gym_id AND g.client_reminders IS NULL;
ALTER TABLE groups ALTER COLUMN client_reminders SET DEFAULT TRUE;
-- К какой группе относится действие в журнале (тренер видит журнал своих групп)
ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS group_id INTEGER;
-- Язык интерфейса и сообщений бота: ru или ky
CREATE TABLE IF NOT EXISTS user_settings (
    user_id BIGINT PRIMARY KEY,
    lang    VARCHAR(2) NOT NULL DEFAULT 'ru' CHECK (lang IN ('ru', 'ky'))
);

-- Перенос данных самой первой версии: last_payment становится первой записью истории
INSERT INTO payments (athlete_id, paid_on, period_start)
SELECT a.id, a.last_payment, a.last_payment
FROM athletes a
WHERE a.last_payment IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.athlete_id = a.id);

UPDATE athletes a
SET last_payment = (SELECT MAX(period_start) FROM payments p WHERE p.athlete_id = a.id AND p.kind = 'month');
"""

ATHLETE_COLUMNS = """
    a.id, a.full_name, a.birth_date, a.last_payment, a.group_id, g.group_name,
    (SELECT COUNT(*) FROM clients c WHERE c.athlete_id = a.id) AS clients
    FROM athletes a LEFT JOIN groups g ON g.group_id = a.group_id
"""

GYM_COLUMNS = """g.id, g.name, g.currency, g.reminder_time, g.reminder_days, g.client_reminders,
    g.plan_until, g.free_forever, g.blocked,
    (SELECT COUNT(*) FROM athletes x WHERE x.gym_id = g.id) AS athletes_count"""


@dataclass(frozen=True)
class GymSettings:
    """Настройки нового зала (по умолчанию берутся из .env)."""
    currency: str = "сом"
    reminder_time: time = time(18, 0)
    reminder_days: tuple[int, ...] = (0, 2, 4)


def _changes_schedule(method):
    """Метод меняет залы, группы или их напоминания — цикл напоминаний перечитает расписание."""
    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        finally:
            self.schedule_changed = True
    return wrapper



class Database:
    def __init__(self, **connect_params):
        """connect_params — то, что принимает asyncpg: dsn=… или user/password/database/host/port."""
        self._params = connect_params
        self.pool: asyncpg.Pool | None = None
        # Напоминания держат расписание залов и групп в памяти, чтобы не опрашивать базу
        # каждую минуту (бесплатный Neon засыпает через 5 минут тишины и считает часы работы).
        # Методы, меняющие расписание, поднимают этот флаг — цикл напоминаний перечитает базу.
        self.schedule_changed = True

    async def connect(self) -> None:
        # min_size=0 и короткая жизнь простаивающих соединений: открытое соединение не мешает
        # базе уснуть, но после сна его всё равно оборвут — лучше закрыть самим и открыть новое
        self.pool = await asyncpg.create_pool(**self._params, min_size=0, max_size=5,
                                              max_inactive_connection_lifetime=60)

    async def disconnect(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def create_tables(
        self, legacy_admins=(), defaults: GymSettings = GymSettings(), legacy_gym_name: str = "Мой зал"
    ) -> None:
        """Создаёт/обновляет схему. Данные версии «один зал» (без gym_id) переносятся в зал
        legacy_gym_name, а пользователи из legacy_admins (бывший ADMIN_ID) становятся его владельцами."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(SCHEMA)
            orphans = await conn.fetchval(
                """SELECT EXISTS (SELECT 1 FROM athletes WHERE gym_id IS NULL)
                       OR EXISTS (SELECT 1 FROM groups WHERE gym_id IS NULL)"""
            )
            if not orphans:
                return
            if not legacy_admins:
                log.warning("Есть данные без зала, но ADMIN_ID не задан — не знаю, кому их отдать")
                return
            # Зал, работавший до появления подписки, остаётся бесплатным
            gym_id = await self._insert_gym(conn, legacy_gym_name, defaults, min(legacy_admins), free_forever=True)
            await conn.execute("UPDATE groups SET gym_id = $1 WHERE gym_id IS NULL", gym_id)
            await conn.execute("UPDATE athletes SET gym_id = $1 WHERE gym_id IS NULL", gym_id)
            for user_id in legacy_admins:
                await conn.execute(
                    "INSERT INTO staff (user_id, gym_id, role) VALUES ($1, $2, 'owner') ON CONFLICT DO NOTHING",
                    user_id, gym_id,
                )
            log.info("Данные прежней версии перенесены в зал «%s» (id %s)", legacy_gym_name, gym_id)

    # ---------- залы и сотрудники ----------
    @staticmethod
    async def _insert_gym(conn, name: str, s: GymSettings, created_by: int | None,
                          free_forever: bool = False, terms: bool = False) -> int:
        return await conn.fetchval(
            """INSERT INTO gyms (name, currency, reminder_time, reminder_days, created_by, free_forever,
                                 terms_accepted_at)
               VALUES ($1, $2, $3, $4, $5, $6, CASE WHEN $7 THEN now() END) RETURNING id""",
            name, s.currency, s.reminder_time, list(s.reminder_days), created_by, free_forever, terms,
        )

    async def get_membership(self, user_id: int, developer: bool = False) -> asyncpg.Record | None:
        """Текущий зал пользователя (последний открытый), его роль и группы (для тренера),
        или None, если он ни в одном зале. Сотрудник, ещё не подтверждённый разработчиком, — не в зале.

        Разработчик открывает любой зал (из кабинета разработчика) и работает в нём как владелец."""
        if developer:
            row = await self.pool.fetchrow(
                f"""SELECT {GYM_COLUMNS}, 'owner' AS role, '{{}}'::integer[] AS group_ids,
                           COALESCE(NULLIF(s.name, ''), 'Разработчик') AS staff_name
                    FROM user_gym u JOIN gyms g ON g.id = u.gym_id
                    LEFT JOIN staff s ON s.gym_id = g.id AND s.user_id = u.user_id
                    WHERE u.user_id = $1""",
                user_id,
            )
            if row is not None:
                return row
        return await self.pool.fetchrow(
            f"""SELECT {GYM_COLUMNS}, s.role, s.group_ids, s.name AS staff_name
                FROM staff s JOIN gyms g ON g.id = s.gym_id
                LEFT JOIN user_gym u ON u.user_id = s.user_id AND u.gym_id = s.gym_id
                WHERE s.user_id = $1 AND s.status = 'active'
                ORDER BY (u.gym_id IS NOT NULL) DESC, s.created_at, g.id LIMIT 1""",
            user_id,
        )

    async def list_memberships(self, user_id: int) -> list[asyncpg.Record]:
        """Все залы пользователя — для переключателя залов."""
        return await self.pool.fetch(
            """SELECT g.id, g.name, s.role FROM staff s JOIN gyms g ON g.id = s.gym_id
               WHERE s.user_id = $1 AND s.status = 'active' ORDER BY lower(g.name), g.id""",
            user_id,
        )

    async def active_staff_gyms(self, user_id: int) -> list[asyncpg.Record]:
        """Все залы, где человек работает, с ролью и группами — для напоминания по команде."""
        return await self.pool.fetch(
            """SELECT g.id, g.name, g.blocked, s.role, s.group_ids FROM staff s JOIN gyms g ON g.id = s.gym_id
               WHERE s.user_id = $1 AND s.status = 'active' ORDER BY lower(g.name), g.id""",
            user_id,
        )

    async def pending_memberships(self, user_id: int) -> list[asyncpg.Record]:
        """Залы, куда человека добавили, но разработчик ещё не подтвердил."""
        return await self.pool.fetch(
            """SELECT g.id, g.name, s.role FROM staff s JOIN gyms g ON g.id = s.gym_id
               WHERE s.user_id = $1 AND s.status = 'pending' ORDER BY s.created_at""",
            user_id,
        )

    async def set_active_gym(self, user_id: int, gym_id: int, developer: bool = False) -> bool:
        """Переключиться на другой свой зал. False — пользователь в нём не работает
        (разработчик может открыть любой существующий зал)."""
        row = await self.pool.fetchval(
            """INSERT INTO user_gym (user_id, gym_id)
               SELECT $1, $2 WHERE EXISTS (SELECT 1 FROM staff WHERE user_id = $1 AND gym_id = $2
                                                                  AND status = 'active')
                                OR ($3 AND EXISTS (SELECT 1 FROM gyms WHERE id = $2))
               ON CONFLICT (user_id) DO UPDATE SET gym_id = EXCLUDED.gym_id RETURNING gym_id""",
            user_id, gym_id, developer,
        )
        return row is not None

    @staticmethod
    async def _set_active(conn, user_id: int, gym_id: int) -> None:
        await conn.execute(
            """INSERT INTO user_gym (user_id, gym_id) VALUES ($1, $2)
               ON CONFLICT (user_id) DO UPDATE SET gym_id = EXCLUDED.gym_id""",
            user_id, gym_id,
        )

    @_changes_schedule
    async def create_gym(self, user_id: int, name: str, settings: GymSettings,
                         staff_name: str | None = None, free_forever: bool = False) -> int:
        """Создаёт зал, пользователь становится владельцем, и зал сразу становится текущим."""
        async with self.pool.acquire() as conn, conn.transaction():
            gym_id = await self._insert_gym(conn, name, settings, user_id, free_forever, terms=True)
            await conn.execute(
                "INSERT INTO staff (user_id, gym_id, role, name) VALUES ($1, $2, 'owner', $3)",
                user_id, gym_id, staff_name,
            )
            await self._set_active(conn, user_id, gym_id)
            return gym_id

    @_changes_schedule
    async def update_gym(self, gym_id: int, name: str, currency: str, reminder_time: time,
                         reminder_days: list[int], client_reminders: bool = True) -> None:
        await self.pool.execute(
            """UPDATE gyms SET name = $2, currency = $3, reminder_time = $4, reminder_days = $5,
                              client_reminders = $6
               WHERE id = $1""",
            gym_id, name, currency, reminder_time, reminder_days, client_reminders,
        )

    async def list_gyms(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(f"SELECT {GYM_COLUMNS} FROM gyms g ORDER BY g.id")

    async def staff_ids(self, gym_id: int) -> list[int]:
        rows = await self.pool.fetch("SELECT user_id FROM staff WHERE gym_id = $1 AND status = 'active'", gym_id)
        return [r["user_id"] for r in rows]

    async def set_staff_name(self, user_id: int, name: str) -> None:
        # Только там, где владелец не задал имя сам
        await self.pool.execute(
            "UPDATE staff SET name = $2 WHERE user_id = $1 AND (name IS NULL OR name = '')", user_id, name
        )

    async def owner_ids(self, gym_id: int) -> list[int]:
        rows = await self.pool.fetch(
            "SELECT user_id FROM staff WHERE gym_id = $1 AND role = 'owner' AND status = 'active'", gym_id)
        return [r["user_id"] for r in rows]

    async def list_staff(self, gym_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT user_id, name, role, group_ids, status, created_at FROM staff WHERE gym_id = $1
               ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, created_at""",
            gym_id,
        )

    async def _owner_guard(self, conn, gym_id: int, user_id: int, new_role: str | None) -> str | None:
        """Проверка «не остаться без владельца». new_role=None — сотрудника удаляют."""
        row = await conn.fetchrow(
            "SELECT role FROM staff WHERE gym_id = $1 AND user_id = $2 FOR UPDATE", gym_id, user_id
        )
        if row is None:
            return "not_found"
        if row["role"] == "owner" and new_role != "owner":
            owners = await conn.fetchval(
                "SELECT COUNT(*) FROM staff WHERE gym_id = $1 AND role = 'owner' AND status = 'active'", gym_id
            )
            if owners <= 1:
                return "last_owner"
        return None

    async def add_staff(self, gym_id: int, user_id: int, role: str, group_ids: list[int], name: str,
                        added_by: int, pending: bool = False) -> str:
        """Сотрудник по Telegram ID: 'ok' | 'member' (уже работает в зале или уже ждёт подтверждения).
        pending — добавил владелец: доступ появится после подтверждения разработчиком."""
        async with self.pool.acquire() as conn, conn.transaction():
            added = await conn.fetchval(
                """INSERT INTO staff (user_id, gym_id, role, group_ids, name, status, added_by)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)
                   ON CONFLICT (gym_id, user_id) DO NOTHING RETURNING user_id""",
                user_id, gym_id, role, group_ids if role == "trainer" else [], name,
                "pending" if pending else "active", added_by,
            )
            if added is not None and not pending and not await conn.fetchval(
                    "SELECT 1 FROM user_gym WHERE user_id = $1", user_id):
                await self._set_active(conn, user_id, gym_id)
            return "ok" if added is not None else "member"

    async def get_staff(self, gym_id: int, user_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            "SELECT user_id, name, role, group_ids, status, added_by FROM staff WHERE gym_id = $1 AND user_id = $2",
            gym_id, user_id,
        )

    async def list_pending_staff(self) -> list[asyncpg.Record]:
        """Сотрудники всех залов, которых ещё не подтвердил разработчик."""
        return await self.pool.fetch(
            """SELECT s.gym_id, g.name AS gym_name, s.user_id, s.name, s.role, s.group_ids, s.created_at,
                      s.added_by, a.name AS added_by_name,
                      (SELECT string_agg(x.group_name, ', ' ORDER BY x.group_name) FROM groups x
                       WHERE x.group_id = ANY(s.group_ids)) AS group_names
               FROM staff s JOIN gyms g ON g.id = s.gym_id
               LEFT JOIN staff a ON a.gym_id = s.gym_id AND a.user_id = s.added_by
               WHERE s.status = 'pending' ORDER BY s.created_at""",
        )

    async def approve_staff(self, gym_id: int, user_id: int) -> asyncpg.Record | None:
        """Разработчик подтвердил сотрудника. None — такой заявки нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """UPDATE staff SET status = 'active' WHERE gym_id = $1 AND user_id = $2 AND status = 'pending'
                   RETURNING user_id, name, role, added_by""",
                gym_id, user_id,
            )
            if row is not None:
                await self._set_active(conn, user_id, gym_id)
            return row

    async def reject_staff(self, gym_id: int, user_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            """DELETE FROM staff WHERE gym_id = $1 AND user_id = $2 AND status = 'pending'
               RETURNING user_id, name, role, added_by""",
            gym_id, user_id,
        )

    async def update_staff(self, gym_id: int, user_id: int, role: str, group_ids: list[int],
                           name: str | None = None) -> str:
        """'ok' | 'not_found' | 'last_owner' (нельзя разжаловать единственного владельца)."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM gyms WHERE id = $1 FOR UPDATE", gym_id)  # по очереди
            problem = await self._owner_guard(conn, gym_id, user_id, role)
            if problem:
                return problem
            await conn.execute(
                """UPDATE staff SET role = $3, group_ids = $4, name = COALESCE($5, name)
                   WHERE gym_id = $1 AND user_id = $2""",
                gym_id, user_id, role, group_ids if role == "trainer" else [], name,
            )
            return "ok"

    async def remove_staff(self, gym_id: int, user_id: int) -> str:
        """'ok' | 'not_found' | 'last_owner'."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM gyms WHERE id = $1 FOR UPDATE", gym_id)
            problem = await self._owner_guard(conn, gym_id, user_id, None)
            if problem:
                return problem
            await conn.execute("DELETE FROM staff WHERE gym_id = $1 AND user_id = $2", gym_id, user_id)
            return "ok"

    # ---------- приглашения ----------
    async def create_invite(self, gym_id: int, role: str, group_ids: list[int], created_by: int,
                            days: int = 7) -> str:
        token = secrets.token_urlsafe(12)  # 16 символов: годится для ссылки t.me/бот?start=…
        await self.pool.execute(
            """INSERT INTO invites (token, gym_id, role, group_ids, created_by, expires_at)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            token, gym_id, role, group_ids if role == "trainer" else [], created_by,
            datetime.now(timezone.utc) + timedelta(days=days),
        )
        return token

    async def list_invites(self, gym_id: int) -> list[asyncpg.Record]:
        """Действующие приглашения: не использованы и не истекли."""
        return await self.pool.fetch(
            """SELECT token, role, group_ids, expires_at FROM invites
               WHERE gym_id = $1 AND used_at IS NULL AND expires_at > now() ORDER BY created_at DESC""",
            gym_id,
        )

    async def revoke_invite(self, gym_id: int, token: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM invites WHERE gym_id = $1 AND token = $2 AND used_at IS NULL", gym_id, token
        )
        return result != "DELETE 0"

    async def accept_invite(self, token: str, user_id: int, name: str,
                            developers=frozenset()) -> tuple[str, dict | None]:
        """Сотрудник открыл ссылку. Возвращает (статус, данные):
        'ok' — добавлен (данные: gym_id, gym_name, role, pending — ждёт подтверждения разработчика:
               так бывает, если ссылку создал не разработчик);
        'member' — уже работает в этом зале (данные: зал);
        'invalid' — ссылки нет, она использована или истекла."""
        async with self.pool.acquire() as conn, conn.transaction():
            inv = await conn.fetchrow(
                """SELECT i.gym_id, i.role, i.group_ids, i.created_by, g.name AS gym_name
                   FROM invites i JOIN gyms g ON g.id = i.gym_id
                   WHERE i.token = $1 AND i.used_at IS NULL AND i.expires_at > now()
                   FOR UPDATE OF i""",
                token,
            )
            if inv is None:
                return "invalid", None
            current = await conn.fetchrow(
                """SELECT g.id AS gym_id, g.name AS gym_name, s.role FROM staff s
                   JOIN gyms g ON g.id = s.gym_id WHERE s.user_id = $1 AND s.gym_id = $2""",
                user_id, inv["gym_id"],
            )
            if current is not None:
                return "member", current  # ссылка остаётся неиспользованной
            pending = inv["created_by"] not in developers
            await conn.execute(
                """INSERT INTO staff (user_id, gym_id, role, group_ids, name, status, added_by)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                user_id, inv["gym_id"], inv["role"], inv["group_ids"], name,
                "pending" if pending else "active", inv["created_by"],
            )
            if not pending:
                await self._set_active(conn, user_id, inv["gym_id"])
            await conn.execute(
                "UPDATE invites SET used_by = $2, used_at = now() WHERE token = $1", token, user_id
            )
            await self._add_audit(conn, inv["gym_id"], user_id, name,
                                  f"Присоединился как {service.ROLE_NAMES[inv['role']]}"
                                  + (" (ждёт подтверждения разработчика)" if pending else ""))
            return "ok", {**inv, "pending": pending}

    # ---------- журнал ----------
    @staticmethod
    async def _add_audit(conn, gym_id: int, user_id: int | None, actor: str | None, action: str,
                         group_id: int | None = None) -> None:
        await conn.execute(
            "INSERT INTO audit_log (gym_id, user_id, actor, action, group_id) VALUES ($1, $2, $3, $4, $5)",
            gym_id, user_id, actor, action, group_id,
        )

    async def add_audit(self, gym_id: int, user_id: int | None, actor: str | None, action: str,
                        group_id: int | None = None) -> None:
        await self._add_audit(self.pool, gym_id, user_id, actor, action, group_id)

    async def list_audit(self, gym_id: int, limit: int = 200, group_ids: list[int] | None = None,
                         user_id: int | None = None) -> list[asyncpg.Record]:
        """Журнал зала. group_ids — только действия по этим группам и действия самого user_id (тренер)."""
        return await self.pool.fetch(
            """SELECT id, user_id, actor, action, created_at FROM audit_log
               WHERE gym_id = $1 AND ($3::integer[] IS NULL OR group_id = ANY($3) OR user_id = $4)
               ORDER BY id DESC LIMIT $2""",
            gym_id, limit, group_ids, user_id,
        )

    async def list_all_audit(self, limit: int = 300, gym_id: int | None = None) -> list[asyncpg.Record]:
        """Журнал всех залов — для разработчика."""
        return await self.pool.fetch(
            """SELECT l.id, l.gym_id, g.name AS gym_name, l.user_id, l.actor, l.action, l.created_at
               FROM audit_log l JOIN gyms g ON g.id = l.gym_id
               WHERE $2::integer IS NULL OR l.gym_id = $2
               ORDER BY l.id DESC LIMIT $1""",
            limit, gym_id,
        )

    # ---------- подписка зала ----------
    @_changes_schedule
    async def extend_plan(self, gym_id: int, days: int, today: date, *, source: str, user_id: int | None,
                          stars: int | None = None, charge_id: str | None = None) -> date | None:
        """Продлевает подписку на days дней от сегодня или от конца текущей. None — зала нет
        или этот платёж (charge_id) уже учтён (Telegram может прислать его повторно)."""
        async with self.pool.acquire() as conn, conn.transaction():
            current = await conn.fetchrow("SELECT plan_until FROM gyms WHERE id = $1 FOR UPDATE", gym_id)
            if current is None:
                return None
            logged = await conn.fetchval(
                """INSERT INTO gym_plan_payments (gym_id, user_id, source, stars, days, charge_id)
                   VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (charge_id) DO NOTHING RETURNING id""",
                gym_id, user_id, source, stars, days, charge_id,
            )
            if logged is None:
                return None
            # plan_until — последний оплаченный день: 30 дней с сегодня = по today + 29
            last_paid = today - timedelta(days=1)
            if current["plan_until"] is not None:
                last_paid = max(last_paid, current["plan_until"])
            start = last_paid
            until = start + timedelta(days=days)
            await conn.execute("UPDATE gyms SET plan_until = $2 WHERE id = $1", gym_id, until)
            return until

    @_changes_schedule
    async def set_free_forever(self, gym_id: int, value: bool) -> bool:
        result = await self.pool.execute("UPDATE gyms SET free_forever = $2 WHERE id = $1", gym_id, value)
        return result != "UPDATE 0"

    async def get_gym(self, gym_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(f"SELECT {GYM_COLUMNS} FROM gyms g WHERE g.id = $1", gym_id)

    @_changes_schedule
    async def delete_gym(self, gym_id: int) -> bool:
        """Удаляет зал со всеми данными: спортсменами, оплатами, сотрудниками, журналом."""
        result = await self.pool.execute("DELETE FROM gyms WHERE id = $1", gym_id)
        return result != "DELETE 0"

    async def stats(self) -> asyncpg.Record:
        """Сводка для владельца бота."""
        return await self.pool.fetchrow(
            """SELECT (SELECT COUNT(*) FROM gyms) AS gyms,
                      (SELECT COUNT(*) FROM athletes WHERE gym_id IS NOT NULL) AS athletes,
                      (SELECT COUNT(*) FROM payments WHERE paid_on >= date_trunc('month', now())) AS payments"""
        )

    # ---------- группы ----------
    async def list_groups(self, gym_id: int) -> list[asyncpg.Record]:
        """Подтверждённые группы зала."""
        return await self.pool.fetch(
            """SELECT g.group_id AS id, g.group_name AS name, COUNT(a.id) AS athletes,
                      COALESCE(g.reminder_time, z.reminder_time) AS reminder_time,
                      COALESCE(g.reminder_days, z.reminder_days) AS reminder_days,
                      COALESCE(g.client_reminders, z.client_reminders) AS client_reminders,
                      g.delete_requested_by
               FROM groups g JOIN gyms z ON z.id = g.gym_id
               LEFT JOIN athletes a ON a.group_id = g.group_id
               WHERE g.gym_id = $1 AND g.status = 'active'
               GROUP BY g.group_id, z.id ORDER BY lower(g.group_name)""",
            gym_id,
        )

    async def list_pending_groups(self, gym_id: int | None, requested_by: int | None = None) -> list[asyncpg.Record]:
        """Заявки тренеров: создать группу (kind 'create') или удалить свою (kind 'delete').
        gym_id=None — заявки всех залов (кабинет разработчика)."""
        return await self.pool.fetch(
            """SELECT g.group_id AS id, g.group_name AS name, g.gym_id, z.name AS gym_name,
                      CASE WHEN g.status = 'pending' THEN 'create' ELSE 'delete' END AS kind,
                      CASE WHEN g.status = 'pending' THEN g.requested_by ELSE g.delete_requested_by END AS requested_by,
                      s.name AS trainer_name
               FROM groups g JOIN gyms z ON z.id = g.gym_id
               LEFT JOIN staff s ON s.gym_id = g.gym_id
                    AND s.user_id = CASE WHEN g.status = 'pending' THEN g.requested_by ELSE g.delete_requested_by END
               WHERE ($1::integer IS NULL OR g.gym_id = $1)
                 AND (g.status = 'pending' OR g.delete_requested_by IS NOT NULL)
                 AND ($2::bigint IS NULL OR g.requested_by = $2 OR g.delete_requested_by = $2)
               ORDER BY g.created_at""",
            gym_id, requested_by,
        )

    @_changes_schedule
    async def request_group_delete(self, gym_id: int, group_id: int, user_id: int) -> bool:
        result = await self.pool.execute(
            """UPDATE groups SET delete_requested_by = $3
               WHERE group_id = $1 AND gym_id = $2 AND status = 'active'""",
            group_id, gym_id, user_id,
        )
        return result != "UPDATE 0"

    async def group_exists(self, gym_id: int, group_id: int) -> bool:
        return bool(await self.pool.fetchval(
            "SELECT 1 FROM groups WHERE group_id = $1 AND gym_id = $2 AND status = 'active'", group_id, gym_id
        ))

    @_changes_schedule
    async def add_group(self, gym_id: int, name: str, requested_by: int | None = None,
                        reminder_time: time | None = None, reminder_days: list[int] | None = None) -> int | None:
        """None — группа с таким названием уже есть. requested_by — тренер: группа ждёт подтверждения
        (заявка не занимает название, пока её не подтвердили)."""
        if requested_by and await self.pool.fetchval(
            """SELECT 1 FROM groups WHERE gym_id = $1 AND lower(group_name) = lower($2)
               AND (status = 'active' OR requested_by = $3)""",
            gym_id, name, requested_by,
        ):
            return None
        try:
            return await self.pool.fetchval(
                """INSERT INTO groups (gym_id, group_name, status, requested_by, reminder_time, reminder_days)
                   SELECT $1, $2, $3, $4, COALESCE($5, z.reminder_time), COALESCE($6, z.reminder_days)
                   FROM gyms z WHERE z.id = $1
                   RETURNING group_id""",
                gym_id, name, "pending" if requested_by else "active", requested_by, reminder_time, reminder_days,
            )
        except asyncpg.UniqueViolationError:
            return None

    @_changes_schedule
    async def approve_group(self, gym_id: int, group_id: int) -> dict | str | None:
        """Подтверждает заявку тренера: новую группу (закрепляет за ним) или удаление его группы.
        Возвращает {id, name, requested_by, kind}; None — такой заявки нет;
        'exists' — группа с таким названием уже есть."""
        group = await self.get_group(gym_id, group_id)
        if group is None:
            return None
        if group["status"] == "active":
            if group["delete_requested_by"] is None or not await self.delete_group(gym_id, group_id):
                return None
            return {"id": group_id, "name": group["name"], "requested_by": group["delete_requested_by"],
                    "kind": "delete"}
        try:
            row = await self._approve_group(gym_id, group_id)
        except asyncpg.UniqueViolationError:
            return "exists"
        return None if row is None else {**row, "kind": "create"}

    @_changes_schedule
    async def reject_group(self, gym_id: int, group_id: int) -> dict | None:
        """Отклоняет заявку: новая группа удаляется, просьба удалить группу снимается."""
        group = await self.get_group(gym_id, group_id)
        if group is None:
            return None
        if group["status"] == "pending":
            await self.delete_group(gym_id, group_id)
            return {"id": group_id, "name": group["name"], "requested_by": group["requested_by"], "kind": "create"}
        if group["delete_requested_by"] is None:
            return None
        await self.pool.execute("UPDATE groups SET delete_requested_by = NULL WHERE group_id = $1", group_id)
        return {"id": group_id, "name": group["name"], "requested_by": group["delete_requested_by"], "kind": "delete"}

    async def _approve_group(self, gym_id: int, group_id: int) -> asyncpg.Record | None:
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """UPDATE groups SET status = 'active' WHERE group_id = $1 AND gym_id = $2 AND status = 'pending'
                   RETURNING group_id AS id, group_name AS name, requested_by""",
                group_id, gym_id,
            )
            if row is None:
                return None
            await conn.execute(
                """UPDATE staff SET group_ids = array_append(group_ids, $3)
                   WHERE gym_id = $1 AND user_id = $2 AND role = 'trainer' AND NOT ($3 = ANY(group_ids))""",
                gym_id, row["requested_by"], group_id,
            )
            return row

    async def get_group(self, gym_id: int, group_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            """SELECT group_id AS id, group_name AS name, status, requested_by, delete_requested_by FROM groups
               WHERE group_id = $1 AND gym_id = $2""",
            group_id, gym_id,
        )

    @_changes_schedule
    async def rename_group(self, gym_id: int, group_id: int, name: str) -> bool | None:
        """True — переименовано, False — группы нет, None — название занято."""
        try:
            result = await self.pool.execute(
                "UPDATE groups SET group_name = $1 WHERE group_id = $2 AND gym_id = $3", name, group_id, gym_id
            )
        except asyncpg.UniqueViolationError:
            return None
        return result != "UPDATE 0"

    @_changes_schedule
    async def set_group_reminders(self, gym_id: int, group_id: int, reminder_time: time,
                                  reminder_days: list[int], client_reminders: bool | None = None) -> bool:
        result = await self.pool.execute(
            """UPDATE groups SET reminder_time = $3, reminder_days = $4,
                                 client_reminders = COALESCE($5, client_reminders)
               WHERE group_id = $1 AND gym_id = $2 AND status = 'active'""",
            group_id, gym_id, reminder_time, reminder_days, client_reminders,
        )
        return result != "UPDATE 0"

    @_changes_schedule
    async def delete_group(self, gym_id: int, group_id: int) -> bool:
        # Спортсмены группы не удаляются: group_id станет NULL (ON DELETE SET NULL)
        async with self.pool.acquire() as conn, conn.transaction():
            result = await conn.execute(
                "DELETE FROM groups WHERE group_id = $1 AND gym_id = $2", group_id, gym_id
            )
            # Убираем группу из списков тренеров и приглашений
            await conn.execute(
                "UPDATE staff SET group_ids = array_remove(group_ids, $2) WHERE gym_id = $1", gym_id, group_id
            )
            await conn.execute(
                "UPDATE invites SET group_ids = array_remove(group_ids, $2) WHERE gym_id = $1", gym_id, group_id
            )
        return result != "DELETE 0"

    # ---------- спортсмены ----------
    async def list_athletes(self, gym_id: int) -> list[dict]:
        """Спортсмены зала с заморозками текущего периода (ключ 'freezes')."""
        rows = await self.pool.fetch(
            f"SELECT {ATHLETE_COLUMNS} WHERE a.gym_id = $1 ORDER BY a.full_name, a.id", gym_id
        )
        freezes = await self._current_freezes(self.pool, gym_id)
        return [{**r, "freezes": freezes.get(r["id"], [])} for r in rows]

    async def get_athlete(self, gym_id: int, athlete_id: int) -> dict | None:
        row = await self.pool.fetchrow(
            f"SELECT {ATHLETE_COLUMNS} WHERE a.id = $1 AND a.gym_id = $2", athlete_id, gym_id
        )
        if row is None:
            return None
        freezes = await self._current_freezes(self.pool, gym_id, athlete_id)
        return {**row, "freezes": freezes.get(athlete_id, [])}

    @staticmethod
    async def _current_freezes(conn, gym_id: int, athlete_id: int | None = None) -> dict[int, list[Freeze]]:
        """Заморозки, начатые в текущем оплаченном периоде (start_date >= last_payment)."""
        rows = await conn.fetch(
            """SELECT f.id, f.athlete_id, f.start_date, f.end_date
               FROM freezes f JOIN athletes a ON a.id = f.athlete_id
               WHERE a.gym_id = $1 AND f.start_date >= a.last_payment
                 AND ($2::int IS NULL OR f.athlete_id = $2)
               ORDER BY f.start_date""",
            gym_id, athlete_id,
        )
        result: dict[int, list[Freeze]] = {}
        for r in rows:
            result.setdefault(r["athlete_id"], []).append(Freeze(r["id"], r["start_date"], r["end_date"]))
        return result

    @staticmethod
    async def _lock_athlete(conn, gym_id: int, athlete_id: int) -> asyncpg.Record | None:
        """Блокирует строку спортсмена этого зала до конца транзакции (None — нет такого в зале)."""
        return await conn.fetchrow(
            "SELECT last_payment FROM athletes WHERE id = $1 AND gym_id = $2 FOR UPDATE", athlete_id, gym_id
        )

    async def add_athlete(
        self,
        gym_id: int,
        full_name: str,
        birth_date: date | None,
        group_id: int | None,
        paid_on: date | None,
        amount: Decimal | None,
    ) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                """INSERT INTO athletes (gym_id, full_name, birth_date, group_id)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                gym_id, full_name, birth_date, group_id,
            )
            if paid_on is not None:
                await conn.execute(
                    """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                       VALUES ($1, $2, $2, $3)""",
                    athlete_id, paid_on, amount,
                )
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    async def same_name(self, gym_id: int, full_name: str, exclude_id: int | None = None) -> asyncpg.Record | None:
        """Спортсмен зала с таким же ФИО (без учёта регистра) — чтобы не завести двойника."""
        return await self.pool.fetchrow(
            """SELECT a.id, a.full_name, a.group_id, g.group_name, a.birth_date FROM athletes a
               LEFT JOIN groups g ON g.group_id = a.group_id
               WHERE a.gym_id = $1 AND lower(a.full_name) = lower($2) AND a.id <> COALESCE($3, 0)
               ORDER BY a.id LIMIT 1""",
            gym_id, full_name, exclude_id,
        )

    async def update_athlete(
        self, gym_id: int, athlete_id: int, full_name: str, birth_date: date | None, group_id: int | None
    ) -> bool:
        result = await self.pool.execute(
            """UPDATE athletes SET full_name = $1, birth_date = $2, group_id = $3
               WHERE id = $4 AND gym_id = $5""",
            full_name, birth_date, group_id, athlete_id, gym_id,
        )
        return result != "UPDATE 0"

    async def delete_athlete(self, gym_id: int, athlete_id: int) -> bool:
        # История оплат и заморозки удаляются каскадно (ON DELETE CASCADE)
        result = await self.pool.execute(
            "DELETE FROM athletes WHERE id = $1 AND gym_id = $2", athlete_id, gym_id
        )
        return result != "DELETE 0"

    # ---------- оплаты ----------
    async def list_payments(self, gym_id: int, athlete_id: int, limit: int = 100) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT p.id, p.paid_on, p.period_start, p.amount, p.kind
               FROM payments p JOIN athletes a ON a.id = p.athlete_id
               WHERE p.athlete_id = $1 AND a.gym_id = $2
               ORDER BY p.period_start DESC, p.id DESC LIMIT $3""",
            athlete_id, gym_id, limit,
        )

    async def add_payment(
        self, gym_id: int, athlete_id: int, paid_on: date, period_start: date, amount: Decimal | None,
    ) -> int | None:
        """Оплата за период с period_start. Возвращает id оплаты или None, если спортсмена нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            # FOR UPDATE — чтобы спортсмена не удалили посреди транзакции
            if await self._lock_athlete(conn, gym_id, athlete_id) is None:
                return None
            payment_id = await conn.fetchval(
                """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                athlete_id, paid_on, period_start, amount,
            )
            await self._sync_last_payment(conn, athlete_id)
        return payment_id

    async def renew(
        self, gym_id: int, athlete_id: int, today: date, amount: Decimal | None, *, force: bool = True,
    ) -> tuple[int, date] | None:
        """Продлевает оплату на месяц, не сбивая дату: новый период начинается там,
        где закончился прошлый. Если оплат не было или спортсмен вернулся после долгого
        перерыва (service.RESTART_AFTER_DAYS) — с сегодняшнего дня.

        Возвращает (id оплаты, начало нового периода) или None, если спортсмена нет.
        Блокировка строки спортсмена не даёт двум одновременным нажатиям получить один период.
        force=False — сначала спросить (service.NeedsConfirm), если оплату только что уже отметили
        (например, тренер и администратор приняли одни и те же деньги) или месяц оплачен далеко вперёд.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            row = await self._lock_athlete(conn, gym_id, athlete_id)
            if row is None:
                return None
            last = row["last_payment"]
            if last is None:
                period_start = today
            else:
                freezes = (await self._current_freezes(conn, gym_id, athlete_id)).get(athlete_id, [])
                if any(f.is_active(today) for f in freezes):
                    raise service.ValidationError("Абонемент заморожен — сначала разморозьте его")
                # Новый месяц начинается там, где кончился прошлый (с учётом заморозок)
                until = service.paid_until(last, freezes, today)
                period_start = service.renew_start(until, today)
                if not force:
                    new_until = service.add_months(period_start, service.PAID_MONTHS)
                    recent = await conn.fetchval(
                        # Только оплаты, внесённые сегодня: добавление спортсмена с прошлой датой
                        # оплаты — не повод переспрашивать
                        """SELECT created_at FROM payments WHERE athlete_id = $1 AND kind = 'month'
                           AND paid_on = $3 AND created_at > now() - make_interval(mins => $2)
                           ORDER BY created_at DESC LIMIT 1""",
                        athlete_id, service.RECENT_PAYMENT_MINUTES, today,
                    )
                    if recent is not None:
                        raise service.NeedsConfirm(
                            "Оплату уже отметили только что — оплачено до {until}. "
                            "Отметить ещё один месяц (до {new_until})?",
                            until=service.fmt_date(until), new_until=service.fmt_date(new_until))
                    if until is not None and (until - today).days > service.PAID_AHEAD_DAYS:
                        raise service.NeedsConfirm(
                            "Уже оплачено до {until}. Отметить ещё один месяц заранее (до {new_until})?",
                            until=service.fmt_date(until), new_until=service.fmt_date(new_until))
            payment_id = await conn.fetchval(
                """INSERT INTO payments (athlete_id, paid_on, period_start, amount)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                athlete_id, today, period_start, amount,
            )
            await self._sync_last_payment(conn, athlete_id)
        return payment_id, period_start

    async def last_amount(self, gym_id: int, athlete_id: int) -> Decimal | None:
        return await self.pool.fetchval(
            """SELECT p.amount FROM payments p JOIN athletes a ON a.id = p.athlete_id
               WHERE p.athlete_id = $1 AND a.gym_id = $2 AND p.amount IS NOT NULL AND p.kind = 'month'
               ORDER BY p.period_start DESC, p.id DESC LIMIT 1""",
            athlete_id, gym_id,
        )

    async def delete_payment(self, gym_id: int, payment_id: int) -> int | None:
        """Удаляет оплату. Возвращает athlete_id или None, если такой оплаты в зале нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            athlete_id = await conn.fetchval(
                """DELETE FROM payments p USING athletes a
                   WHERE p.id = $1 AND a.id = p.athlete_id AND a.gym_id = $2
                   RETURNING p.athlete_id""",
                payment_id, gym_id,
            )
            if athlete_id is not None:
                await self._sync_last_payment(conn, athlete_id)
        return athlete_id

    async def payment_owner(self, gym_id: int, payment_id: int) -> asyncpg.Record | None:
        """Чья это оплата (для проверки прав и журнала)."""
        return await self.pool.fetchrow(
            """SELECT a.id, a.full_name, a.group_id, p.period_start
               FROM payments p JOIN athletes a ON a.id = p.athlete_id WHERE p.id = $1 AND a.gym_id = $2""",
            payment_id, gym_id,
        )

    async def freeze_owner(self, gym_id: int, freeze_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            """SELECT a.id, a.full_name, a.group_id, f.start_date, f.end_date
               FROM freezes f JOIN athletes a ON a.id = f.athlete_id WHERE f.id = $1 AND a.gym_id = $2""",
            freeze_id, gym_id,
        )

    async def month_income(self, gym_id: int, first_day: date, last_day: date) -> Decimal:
        return await self.pool.fetchval(
            """SELECT COALESCE(SUM(p.amount), 0) FROM payments p JOIN athletes a ON a.id = p.athlete_id
               WHERE a.gym_id = $1 AND p.paid_on BETWEEN $2 AND $3""",
            gym_id, first_day, last_day,
        )

    # ---------- заморозки ----------
    async def add_freeze(
        self, gym_id: int, athlete_id: int, start: date, end: date | None, today: date
    ) -> int | None:
        """Добавляет заморозку. None — спортсмена нет; ValidationError — заморозить нельзя."""
        async with self.pool.acquire() as conn, conn.transaction():
            row = await self._lock_athlete(conn, gym_id, athlete_id)
            if row is None:
                return None
            freezes = (await self._current_freezes(conn, gym_id, athlete_id)).get(athlete_id, [])
            service.check_new_freeze(start, end, row["last_payment"], freezes, today)
            return await conn.fetchval(
                "INSERT INTO freezes (athlete_id, start_date, end_date) VALUES ($1, $2, $3) RETURNING id",
                athlete_id, start, end,
            )

    async def stop_freeze(self, gym_id: int, freeze_id: int, today: date) -> int | None:
        """«Разморозить»: заморозка заканчивается сегодня. Если она ещё не началась — удаляется.
        Возвращает athlete_id или None, если такой заморозки в зале нет."""
        async with self.pool.acquire() as conn, conn.transaction():
            f = await conn.fetchrow(
                """SELECT f.athlete_id, f.start_date, f.end_date
                   FROM freezes f JOIN athletes a ON a.id = f.athlete_id
                   WHERE f.id = $1 AND a.gym_id = $2 FOR UPDATE OF f""",
                freeze_id, gym_id,
            )
            if f is None:
                return None
            if f["start_date"] >= today:
                await conn.execute("DELETE FROM freezes WHERE id = $1", freeze_id)
            elif f["end_date"] is None or f["end_date"] > today:
                await conn.execute("UPDATE freezes SET end_date = $1 WHERE id = $2", today, freeze_id)
            return f["athlete_id"]

    async def delete_freeze(self, gym_id: int, freeze_id: int) -> int | None:
        """Удаляет заморозку целиком (если её добавили по ошибке)."""
        return await self.pool.fetchval(
            """DELETE FROM freezes f USING athletes a
               WHERE f.id = $1 AND a.id = f.athlete_id AND a.gym_id = $2
               RETURNING f.athlete_id""",
            freeze_id, gym_id,
        )

    # ---------- спортсмены и родители в Telegram ----------
    async def create_client_link(self, gym_id: int, athlete_id: int, days: int = 30) -> str | None:
        if await self.pool.fetchval("SELECT 1 FROM athletes WHERE id = $1 AND gym_id = $2", athlete_id, gym_id) is None:
            return None
        token = secrets.token_urlsafe(12)
        await self.pool.execute(
            "INSERT INTO client_links (token, athlete_id, expires_at) VALUES ($1, $2, $3)",
            token, athlete_id, datetime.now(timezone.utc) + timedelta(days=days),
        )
        return token

    async def link_client(self, token: str, user_id: int, name: str) -> asyncpg.Record | None:
        """Подписывает пользователя на напоминания спортсмена. None — ссылка недействительна.
        Ссылкой можно воспользоваться несколько раз (спортсмен и оба родителя)."""
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """SELECT a.id AS athlete_id, a.full_name, a.gym_id, g.name AS gym_name
                   FROM client_links l JOIN athletes a ON a.id = l.athlete_id JOIN gyms g ON g.id = a.gym_id
                   WHERE l.token = $1 AND l.expires_at > now()""",
                token,
            )
            if row is None:
                return None
            await conn.execute(
                """INSERT INTO clients (user_id, athlete_id, name) VALUES ($1, $2, $3)
                   ON CONFLICT (user_id, athlete_id) DO UPDATE SET name = EXCLUDED.name""",
                user_id, row["athlete_id"], name,
            )
            await self._add_audit(conn, row["gym_id"], user_id, name,
                                  f"Подписался на напоминания: {row['full_name']}")
            return row

    async def client_athletes(self, user_id: int) -> list[asyncpg.Record]:
        """На кого подписан пользователь (для /start у спортсмена или родителя)."""
        return await self.pool.fetch(
            """SELECT a.id, a.gym_id, a.full_name, a.last_payment, g.name AS gym_name
               FROM clients c JOIN athletes a ON a.id = c.athlete_id JOIN gyms g ON g.id = a.gym_id
               WHERE c.user_id = $1 ORDER BY a.full_name""",
            user_id,
        )

    async def unsubscribe_client(self, user_id: int) -> int:
        result = await self.pool.execute("DELETE FROM clients WHERE user_id = $1", user_id)
        return int(result.split()[-1])

    async def list_clients(self, gym_id: int, athlete_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT c.user_id, c.name FROM clients c JOIN athletes a ON a.id = c.athlete_id
               WHERE c.athlete_id = $1 AND a.gym_id = $2 ORDER BY c.created_at""",
            athlete_id, gym_id,
        )

    async def remove_client(self, gym_id: int, athlete_id: int, user_id: int) -> bool:
        result = await self.pool.execute(
            """DELETE FROM clients c USING athletes a
               WHERE c.athlete_id = $1 AND c.user_id = $2 AND a.id = c.athlete_id AND a.gym_id = $3""",
            athlete_id, user_id, gym_id,
        )
        return result != "DELETE 0"

    async def clients_by_athlete(self, gym_id: int) -> dict[int, list[int]]:
        rows = await self.pool.fetch(
            """SELECT c.athlete_id, c.user_id FROM clients c JOIN athletes a ON a.id = c.athlete_id
               WHERE a.gym_id = $1""",
            gym_id,
        )
        result: dict[int, list[int]] = {}
        for r in rows:
            result.setdefault(r["athlete_id"], []).append(r["user_id"])
        return result

    async def claim_notice(self, athlete_id: int, notice: str) -> bool:
        """True — такое напоминание спортсмену ещё не отправлялось (и теперь помечено)."""
        return await self.pool.fetchval(
            """INSERT INTO client_notices (athlete_id, notice) VALUES ($1, $2)
               ON CONFLICT DO NOTHING RETURNING athlete_id""",
            athlete_id, notice,
        ) is not None

    # ---------- выгрузка ----------
    async def export_payments(self, gym_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT p.paid_on, a.full_name, a.group_id, g.group_name, p.kind, p.period_start, p.amount
               FROM payments p JOIN athletes a ON a.id = p.athlete_id
               LEFT JOIN groups g ON g.group_id = a.group_id
               WHERE a.gym_id = $1 ORDER BY p.paid_on DESC, p.id DESC""",
            gym_id,
        )

    # ---------- кабинет разработчика ----------
    async def dev_stats(self) -> asyncpg.Record:
        return await self.pool.fetchrow(
            """SELECT (SELECT COUNT(*) FROM gyms) AS gyms,
                      (SELECT COUNT(*) FROM gyms WHERE blocked) AS blocked,
                      (SELECT COUNT(*) FROM athletes WHERE gym_id IS NOT NULL) AS athletes,
                      (SELECT COUNT(DISTINCT user_id) FROM staff WHERE status = 'active') AS staff,
                      (SELECT COUNT(DISTINCT user_id) FROM clients) AS clients,
                      (SELECT COUNT(*) FROM payments WHERE paid_on >= date_trunc('month', now())) AS payments,
                      (SELECT COALESCE(SUM(amount), 0) FROM payments
                       WHERE paid_on >= date_trunc('month', now())) AS income"""
        )

    async def dev_gyms(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            f"""SELECT {GYM_COLUMNS}, g.created_at,
                       (SELECT string_agg(COALESCE(NULLIF(s.name, ''), 'ID ' || s.user_id), ', ')
                        FROM staff s WHERE s.gym_id = g.id AND s.role = 'owner' AND s.status = 'active') AS owners,
                       (SELECT COUNT(*) FROM staff s WHERE s.gym_id = g.id AND s.status = 'active') AS staff_count,
                       (SELECT COUNT(*) FROM groups x WHERE x.gym_id = g.id AND x.status = 'active') AS groups_count
                FROM gyms g ORDER BY lower(g.name), g.id"""
        )

    @_changes_schedule
    async def set_gym_blocked(self, gym_id: int, blocked: bool) -> bool:
        result = await self.pool.execute("UPDATE gyms SET blocked = $2 WHERE id = $1", gym_id, blocked)
        return result != "UPDATE 0"

    async def broadcast_recipients(self, roles: list[str], clients: bool) -> list[int]:
        """Кому отправить оповещение: сотрудники с этими ролями и (или) подписанные родители и спортсмены."""
        rows = await self.pool.fetch(
            """SELECT user_id FROM staff WHERE status = 'active' AND role = ANY($1::text[])
               UNION SELECT user_id FROM clients WHERE $2""",
            roles, clients,
        )
        return sorted(r["user_id"] for r in rows)

    # ---------- язык ----------
    async def get_lang(self, user_id: int) -> str | None:
        return await self.pool.fetchval("SELECT lang FROM user_settings WHERE user_id = $1", user_id)

    async def set_lang(self, user_id: int, lang: str) -> None:
        await self.pool.execute(
            """INSERT INTO user_settings (user_id, lang) VALUES ($1, $2)
               ON CONFLICT (user_id) DO UPDATE SET lang = EXCLUDED.lang""",
            user_id, lang,
        )

    async def langs(self, user_ids) -> dict[int, str]:
        rows = await self.pool.fetch(
            "SELECT user_id, lang FROM user_settings WHERE user_id = ANY($1::bigint[])", list(user_ids))
        return {r["user_id"]: r["lang"] for r in rows}

    # ---------- служебное ----------
    async def claim_reminder(self, gym_id: int, day: date, kind: str = "last_reminder") -> bool:
        """Атомарно помечает, что напоминание зала за day отправляется.

        True — этот вызов первый за день и должен отправить напоминание; False — уже отправлено.
        Отметка хранится в базе, поэтому переживает перезапуски и сон хостинга.
        """
        claimed = await self.pool.fetchval(
            """INSERT INTO bot_state (key, value) VALUES ($1, $2)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
               WHERE bot_state.value <> EXCLUDED.value
               RETURNING key""",
            f"{kind}:{gym_id}", day.isoformat(),
        )
        return claimed is not None

    @staticmethod
    async def _sync_last_payment(conn: asyncpg.Connection, athlete_id: int) -> None:
        await conn.execute(
            """UPDATE athletes
               SET last_payment = (SELECT MAX(period_start) FROM payments
                                   WHERE athlete_id = $1 AND kind = 'month')
               WHERE id = $1""",
            athlete_id,
        )

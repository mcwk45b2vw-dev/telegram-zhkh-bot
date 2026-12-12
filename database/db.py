import aiosqlite
from config import DB_PATH


async def init_db():
    # Не используем "await connect()" внутри async with:
    # контекстный менеджер сам запускает соединение aiosqlite.
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                reminder_enabled INTEGER NOT NULL DEFAULT 1,
                reminder_day INTEGER NOT NULL DEFAULT 1,
                reminder_hour INTEGER NOT NULL DEFAULT 18,
                last_reminder_month TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS apartments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'Квартира',
                city TEXT NOT NULL DEFAULT 'Краснодар',
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                apartment_id INTEGER NOT NULL,
                service TEXT NOT NULL,
                value REAL NOT NULL,
                date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(apartment_id) REFERENCES apartments(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tariffs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                apartment_id INTEGER NOT NULL,
                service TEXT NOT NULL,
                price REAL NOT NULL,
                UNIQUE(apartment_id, service),
                FOREIGN KEY(apartment_id) REFERENCES apartments(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS calculations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                apartment_id INTEGER NOT NULL,
                total REAL NOT NULL,
                date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(apartment_id) REFERENCES apartments(id) ON DELETE CASCADE
            )
        """)

        # Мягкая миграция старой таблицы apartments, если база уже существовала.
        cursor = await db.execute("PRAGMA table_info(apartments)")
        columns = [row["name"] for row in await cursor.fetchall()]
        if "kind" not in columns:
            await db.execute("ALTER TABLE apartments ADD COLUMN kind TEXT DEFAULT 'Квартира'")
        if "city" not in columns:
            await db.execute("ALTER TABLE apartments ADD COLUMN city TEXT NOT NULL DEFAULT 'Краснодар'")
        if "is_active" not in columns:
            await db.execute("ALTER TABLE apartments ADD COLUMN is_active INTEGER DEFAULT 0")
        if "created_at" not in columns:
            await db.execute("ALTER TABLE apartments ADD COLUMN created_at TEXT")
        # Добавляем недостающие тарифы и переносим старые демонстрационные значения
        # на тарифы для населения Краснодара на период 01.10.2026-31.12.2026.
        defaults = {
            "cold": 15.03,
            "hot": 25.35,
            "hot_heat": 3001.97,
            "electricity": 8.31,
            "gas": 8.79,
        }
        old_defaults = {"cold": 45.0, "hot": 250.0, "electricity": 6.0, "gas": 10.0}
        cursor = await db.execute("SELECT id FROM apartments")
        apartment_ids = [row[0] for row in await cursor.fetchall()]
        for apartment_id in apartment_ids:
            for service, price in defaults.items():
                cursor = await db.execute(
                    "SELECT price FROM tariffs WHERE apartment_id=? AND service=?",
                    (apartment_id, service)
                )
                row = await cursor.fetchone()
                if row is None:
                    await db.execute(
                        "INSERT INTO tariffs(apartment_id,service,price) VALUES(?,?,?)",
                        (apartment_id, service, price)
                    )
                elif service in old_defaults and abs(float(row[0]) - old_defaults[service]) < 0.0001:
                    await db.execute(
                        "UPDATE tariffs SET price=? WHERE apartment_id=? AND service=?",
                        (price, apartment_id, service)
                    )
        await db.commit()


async def add_user(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        await db.commit()


async def add_apartment(user_id, name, kind, city):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "UPDATE apartments SET is_active=0 WHERE user_id=?", (user_id,)
        )
        cursor = await db.execute(
            "INSERT INTO apartments(user_id,name,kind,city,is_active) VALUES(?,?,?,?,1)",
            (user_id, name, kind, city)
        )
        apartment_id = cursor.lastrowid
        defaults = [
            ("cold", 0.0),
            ("hot", 0.0),
            ("hot_heat", 0.0),
            ("electricity", 0.0),
            ("gas", 0.0),
        ]
        await db.executemany(
            "INSERT OR IGNORE INTO tariffs(apartment_id,service,price) VALUES(?,?,?)",
            [(apartment_id, service, price) for service, price in defaults]
        )
        await db.commit()
        return apartment_id


async def get_apartments(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM apartments WHERE user_id=? ORDER BY id", (user_id,)
        )
        return await cursor.fetchall()


async def get_active_apartment(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM apartments WHERE user_id=? ORDER BY is_active DESC,id DESC LIMIT 1",
            (user_id,)
        )
        return await cursor.fetchone()


async def set_active_apartment(user_id, apartment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE apartments SET is_active=0 WHERE user_id=?", (user_id,))
        await db.execute(
            "UPDATE apartments SET is_active=1 WHERE user_id=? AND id=?",
            (user_id, apartment_id)
        )
        await db.commit()


async def delete_apartment(user_id, apartment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        # SQLite включает внешние ключи отдельно для каждого соединения.
        # Без этой команды ON DELETE CASCADE не удалит связанные записи.
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute(
            "DELETE FROM apartments WHERE user_id=? AND id=?", (user_id, apartment_id)
        )
        cursor = await db.execute(
            "SELECT id FROM apartments WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (user_id,)
        )
        row = await cursor.fetchone()
        if row:
            await db.execute("UPDATE apartments SET is_active=1 WHERE id=?", (row[0],))
        await db.commit()


async def add_reading(apartment_id, service, value):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO readings(apartment_id,service,value) VALUES(?,?,?)",
            (apartment_id, service, value)
        )
        await db.commit()


async def get_readings(apartment_id, service, limit=2):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT value,date FROM readings WHERE apartment_id=? AND service=? ORDER BY id DESC LIMIT ?",
            (apartment_id, service, limit)
        )
        return await cursor.fetchall()


async def get_tariffs(apartment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT service,price FROM tariffs WHERE apartment_id=?", (apartment_id,)
        )
        return {row["service"]: row["price"] for row in await cursor.fetchall()}


async def change_tariff(apartment_id, service, delta):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE tariffs SET price=MAX(0,price+?) WHERE apartment_id=? AND service=?",
            (delta, apartment_id, service)
        )
        await db.commit()


async def save_calculation(apartment_id, total):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO calculations(apartment_id,total) VALUES(?,?)",
            (apartment_id, total)
        )
        await db.commit()


async def get_history(apartment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT total,date FROM calculations WHERE apartment_id=? ORDER BY id DESC LIMIT 10",
            (apartment_id,)
        )
        return await cursor.fetchall()


async def get_reminder_settings(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
        row = await cursor.fetchone()
        if row is None:
            await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
            await db.commit()
            cursor = await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
            row = await cursor.fetchone()
        return dict(row)


async def update_reminder(user_id, enabled=None, day=None, hour=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
        if enabled is not None:
            await db.execute("UPDATE users SET reminder_enabled=? WHERE user_id=?", (enabled, user_id))
        if day is not None:
            await db.execute("UPDATE users SET reminder_day=? WHERE user_id=?", (day, user_id))
        if hour is not None:
            await db.execute("UPDATE users SET reminder_hour=? WHERE user_id=?", (hour, user_id))
        await db.commit()


async def get_users_due_for_reminder(day, hour, month):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT user_id FROM users
            WHERE reminder_enabled=1 AND reminder_day=? AND reminder_hour=?
            AND (last_reminder_month IS NULL OR last_reminder_month<>?)
        """, (day, hour, month))
        return [row[0] for row in await cursor.fetchall()]


async def mark_reminder_sent(user_id, month):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET last_reminder_month=? WHERE user_id=?", (month, user_id)
        )
        await db.commit()


async def set_tariff(apartment_id, service, price):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO tariffs(apartment_id,service,price) VALUES(?,?,?)
               ON CONFLICT(apartment_id,service) DO UPDATE SET price=excluded.price""",
            (apartment_id, service, price)
        )
        await db.commit()

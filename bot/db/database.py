import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.db.models import Base

# На VPS:   DATABASE_URL=sqlite+aiosqlite:////data/bottennis.db
# Локально: файл bottennis.db рядом с main.py
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./bottennis.db")

engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _migrate_db()
    # Бэкфилл достижений/личных рекордов по истории матчей + инициализация
    # чемпиона (все три идемпотентны)
    from bot.services.achievements import backfill_achievements
    from bot.services.personal_records import backfill_personal_records
    from bot.utils import bootstrap_champion
    async with async_session() as session:
        await backfill_achievements(session)
        await backfill_personal_records(session)
        await bootstrap_champion(session)


async def _migrate_db() -> None:
    """Добавляет колонки, появившиеся после первого деплоя.
    SQLite не поддерживает IF NOT EXISTS в ALTER TABLE,
    поэтому просто игнорируем ошибку если колонка уже есть.
    """
    migrations = [
        "ALTER TABLE matches ADD COLUMN challenger_delta FLOAT",
        "ALTER TABLE matches ADD COLUMN challenged_delta FLOAT",
        # v1.2.0
        "ALTER TABLE matches ADD COLUMN reminder_sent BOOLEAN NOT NULL DEFAULT 0",
        # v1.2.0
        "ALTER TABLE matches ADD COLUMN completed_at DATETIME",
        # v1.9.0
        "ALTER TABLE matches ADD COLUMN accepted_at DATETIME",
        # v2.12.0
        "ALTER TABLE players ADD COLUMN last_menu_message_id INTEGER",
        # v2.30.0
        "ALTER TABLE players ADD COLUMN peak_rating REAL",
        "UPDATE players SET peak_rating = rating WHERE peak_rating IS NULL",
        # v2.32.0
        "ALTER TABLE players ADD COLUMN achievements TEXT DEFAULT '[]'",
        # v2.41.0
        "ALTER TABLE players ADD COLUMN backfill_version INTEGER DEFAULT 0",
        # v2.84.0 — босс-файт за 1-е место
        "ALTER TABLE players ADD COLUMN is_champion BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE matches ADD COLUMN is_boss_fight BOOLEAN NOT NULL DEFAULT 0",
        # v2.145.0 — тихий режим дайджестов
        "ALTER TABLE players ADD COLUMN muted_digests TEXT NOT NULL DEFAULT ''",
        # v2.143.0 — индексы на matches (имена те же, что в модели Match)
        "CREATE INDEX IF NOT EXISTS ix_matches_challenger_id ON matches (challenger_id)",
        "CREATE INDEX IF NOT EXISTS ix_matches_challenged_id ON matches (challenged_id)",
        "CREATE INDEX IF NOT EXISTS ix_matches_status_completed_at ON matches (status, completed_at)",
        # v2.174.0 — одна реакция игрока на матч: сначала оставить у игрока
        # последнюю реакцию, потом уникальный индекс (имя как в модели)
        "DELETE FROM match_reactions WHERE id NOT IN "
        "(SELECT MAX(id) FROM match_reactions GROUP BY match_id, player_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_match_reaction_player ON match_reactions (match_id, player_id)",
        # v2.174.0 — своё фото для приложения (file_id из Telegram)
        "ALTER TABLE players ADD COLUMN photo_file_id TEXT",
        # v2.179.0 — версия постоянной клавиатуры у игрока
        "ALTER TABLE players ADD COLUMN reply_kb_version INTEGER NOT NULL DEFAULT 0",
        # v2.204.1 — время последнего уведомления чемпиону (с v2.206.0 — «Тебя догнал по очкам»)
        "ALTER TABLE players ADD COLUMN throne_warn_at DATETIME",
        # v2.180.0 — неудачные запуски Mini App тоже в app_boots
        "ALTER TABLE app_boots ADD COLUMN failed BOOLEAN NOT NULL DEFAULT 0",
    ]
    async with engine.begin() as conn:
        for sql in migrations:
            try:
                await conn.execute(text(sql))
            except Exception:
                pass  # колонка уже существует — OK

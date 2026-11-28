"""
v2.221.0: декабрьский скоуп — «Игрок месяца» (api_star.month_star), «Счастливый
день»/«Самый играемый день» по МСК (было naive UTC), пик пингов среди игравших,
PhotoCache eviction, рейт-лимит /api/track.
Запуск: pytest tests/test_v2221.py
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bot.webapp.usage as usage
from bot.services.club_records import KIND_PEAK, snapshot_club_records
from bot.services.stats import _compute_player_stats
from bot.webapp.photos import PHOTO_TTL_SECONDS, PhotoCache
from bot.webapp.usage import UsageWriter
from tests.conftest import _completed, _player
from tests.test_come_back import _club, _m

NOV_SUN = datetime(2026, 11, 1, 23, 30)   # UTC вс 23:30 = МСК пн 02:30


# ── «Счастливый день» / «Самый играемый день» по МСК (v2.221.0) ────────────────

async def test_lucky_and_best_day_by_msk(db):
    """Три победы в МСК-понедельник (UTC вс 23:00) — «Пн», а не «Вс»."""
    a, b, _ = await _club(db)
    matches = [
        _m(a, b, a.id, [(11, 5)], NOV_SUN + timedelta(days=7 * i), rc=10.0)
        for i in range(3)
    ]
    db.add_all(matches)
    await db.commit()
    s = _compute_player_stats(a, matches)
    assert s["lucky_day"] == ("Пн", 100)
    assert s["best_day"] == "Пн"


# ── Пик пингов среди игравших (v2.221.0) ──────────────────────────────────────

async def test_peak_snapshot_among_players_only(db):
    """Регистрация без матчей (peak 1000) не становится держателем «Высшего
    рейтинга» — раньше она глушнила пинги реального побития."""
    ghost = _player(1, "Призрак")
    a, b = _player(2, "Алиса"), _player(3, "Боб")
    db.add_all([ghost, a, b])
    await db.flush()
    db.add(_completed(a, b, None, 0.0, datetime(2026, 11, 1, 12, 0)))   # ничья: рейтинги 1000
    await db.commit()
    snap = await snapshot_club_records(db)
    assert snap[KIND_PEAK] is not None and snap[KIND_PEAK].holder_id != ghost.id


# ── PhotoCache eviction (v2.221.0) ────────────────────────────────────────────

def test_photo_cache_evicts_stale():
    cache = PhotoCache()
    cache._items = {(1, None): (0.0, b"a"), (2, None): (10.0, b"b")}
    cache._evict(now=PHOTO_TTL_SECONDS + 1)
    assert set(cache._items) == {(2, None)}   # свежая осталась, протухшая ушла


# ── Рейт-лимит /api/track (v2.221.0) ──────────────────────────────────────────

class _FakeSession:
    async def __aenter__(self):
        return SimpleNamespace(add=lambda *a, **k: None, commit=AsyncMock())

    async def __aexit__(self, *args):
        return False


async def test_track_rate_limit_30_per_minute():
    usage._recent_tracks.clear()               # module-level окно — чистим между тестами
    writer = UsageWriter(lambda: _FakeSession())
    # id 900001 — не как в других тестах: module-level лимит течёт между тестами
    results = [writer.record(900001, "home") for _ in range(31)]
    assert all(results[:30])
    assert results[30] is False              # 31-е событие в минуту отброшено
    await writer.drain()


async def test_track_limit_is_per_player():
    usage._recent_tracks.clear()
    writer = UsageWriter(lambda: _FakeSession())
    assert all(writer.record(900002, "home") for _ in range(30))
    assert writer.record(900003, "home") is True   # у другого игрока свой лимит
    await writer.drain()

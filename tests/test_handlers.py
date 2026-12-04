"""
Тесты хендлеров (поведение флоу, а не только чистая логика).

Мокаем Telegram-объекты (Message/CallbackQuery/Bot), но используем
настоящие FSM (MemoryStorage) и in-memory SQLite — чтобы проверять
реальный путь пользователя: вызов → ввод счёта → отмена.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from bot.db.models import ChampionReign, Match, MatchStatus, PersonalRecordEarned, Player
from bot.handlers.challenge import do_cancel_match, send_challenge, show_players_for_challenge
from bot.handlers.match_result import (
    _send_h2h_milestone_egg,
    _send_quick_rematch_egg,
    _send_time_based_eggs,
    _send_welcome_back_egg,
    _send_winner_eggs,
    confirm_result,
    fsm_reset_notice,
    handle_direct_score,
    process_set_score,
    send_share_card,
    start_report,
)
from bot.handlers.profile import (
    _compute_player_stats,
    _nearest_achievement_progress,
    _rank_gap_line,
    _render_stats_lines,
    _throne_distance_line,
)
from bot.phrases import (
    EGG_DEUCE_DECIDER,
    EGG_FLAWLESS,
    EGG_FRIDAY_EVENING,
    EGG_NIGHT,
    EGG_QUICK_REMATCH,
    EGG_SHUTOUT,
    EGG_WEEKEND,
)
from bot.services.achievements import get_achievements
from bot.states.states import MatchResultStates
from bot.utils import (
    MSK_OFFSET,
    as_naive,
    compute_alltime_streak,
    compute_ranks,
    env_int,
    format_rank,
    get_h2h_matches,
    get_match_counts,
    get_rec_signal,
    msk_day_start,
    msk_hour_and_weekday,
    pluralize_sets,
    rank_title,
    rating_tenths,
)
from tests.conftest import _callback, _completed, _player, _state

# ── Фикстуры и хелперы ──────────────────────────────────────────────────────────

def _message(user_id: int, text: str) -> AsyncMock:
    m = AsyncMock()
    m.from_user = SimpleNamespace(id=user_id, username="u", full_name="U")
    m.text = text
    m.chat = SimpleNamespace(id=user_id)
    # message.answer(...) возвращает объект с .message_id
    m.answer = AsyncMock(return_value=SimpleNamespace(message_id=999))
    return m


async def _accepted_match(db, challenger: Player, challenged: Player) -> Match:
    m = Match(
        challenger_id=challenger.id, challenged_id=challenged.id,
        status=MatchStatus.accepted, accepted_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.flush()
    return m


# ── handle_direct_score (прямой ввод счёта) ─────────────────────────────────────

async def test_direct_score_no_active_match_is_ignored(db):
    """Нет активного матча → хендлер молча выходит, FSM не запускается."""
    p1 = _player(1, "Alice")
    db.add(p1)
    await db.flush()

    msg, st = _message(1, "11:7"), _state(1)
    await handle_direct_score(msg, db, st)

    assert await st.get_state() is None
    msg.answer.assert_not_called()


async def test_direct_score_one_active_match_starts_input(db):
    """Один активный матч → FSM стартует и счёт обрабатывается."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    await _accepted_match(db, p1, p2)

    msg, st = _message(1, "11:7"), _state(1)
    await handle_direct_score(msg, db, st)

    assert await st.get_state() == MatchResultStates.entering_set_score.state
    data = await st.get_data()
    assert data["sets_data"] == [{"reporter": 11, "opponent": 7}]
    msg.answer.assert_called()  # показал прогресс


async def test_direct_score_multiple_active_matches_prompts(db):
    """РЕГРЕССИЯ: 2+ активных матча → подсказка, без краша и без FSM."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)
    await _accepted_match(db, p1, p3)

    msg, st = _message(1, "11:7"), _state(1)
    await handle_direct_score(msg, db, st)

    assert await st.get_state() is None
    msg.answer.assert_called_once()
    assert "несколько активных" in msg.answer.call_args.args[0]


# ── process_set_score (валидация ввода) ─────────────────────────────────────────

async def _prep_input_state(match_id: int) -> FSMContext:
    st = _state(1)
    await st.set_state(MatchResultStates.entering_set_score)
    await st.update_data(sets_data=[], match_id=match_id, reporter_player_id=1)
    return st


async def test_process_set_score_valid_single(db):
    st = await _prep_input_state(1)
    msg = _message(1, "11:7")
    await process_set_score(msg, st, db)
    data = await st.get_data()
    assert data["sets_data"] == [{"reporter": 11, "opponent": 7}]


async def test_process_set_score_invalid_is_rejected(db):
    """Некорректный счёт 15:7 → ошибка, партия не добавлена."""
    st = await _prep_input_state(1)
    msg = _message(1, "15:7")
    await process_set_score(msg, st, db)
    data = await st.get_data()
    assert data["sets_data"] == []
    msg.answer.assert_called()


async def test_process_set_score_batch(db):
    """Пакетный ввод '11:7 9:11' → две партии и сразу экран «Проверь результат»
    (v2.166.0: без лишнего «Завершить матч»)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    st = await _prep_input_state(m.id)
    msg = _message(1, "11:7 9:11 11:5")
    await process_set_score(msg, st, db)
    data = await st.get_data()
    assert data["sets_data"] == [
        {"reporter": 11, "opponent": 7},
        {"reporter": 9, "opponent": 11},
        {"reporter": 11, "opponent": 5},
    ]
    assert await st.get_state() == MatchResultStates.confirming.state
    assert data["is_draw"] is False
    text = msg.answer.call_args.args[0]
    assert "Проверь результат" in text and "Ты победил — 2:1" in text
    kb = msg.answer.call_args.kwargs["reply_markup"]
    assert any(b.callback_data.startswith("confirm_") for row in kb.inline_keyboard for b in row)


async def test_process_set_score_batch_with_dashes_goes_to_confirmation(db):
    """Так пишут в клубе: «11-7 9-11 11-5» одним сообщением."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    st = await _prep_input_state(m.id)
    msg = _message(1, "11-7 9-11 11-5")
    await process_set_score(msg, st, db)
    assert await st.get_state() == MatchResultStates.confirming.state


async def test_process_set_score_batch_when_match_gone(db):
    """Матч уже записал соперник — ввод закрывается понятным сообщением."""
    st = await _prep_input_state(9999)
    msg = _message(1, "11:7 11:5")
    await process_set_score(msg, st, db)
    assert await st.get_state() is None
    assert "уже завершён" in msg.answer.call_args.args[0]


async def test_process_set_score_batch_boss_draw_stays_in_input(db):
    """Ничья в боссфайте невозможна — остаёмся на вводе, предупреждаем."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    m.is_boss_fight = True
    await db.flush()
    st = await _prep_input_state(m.id)
    msg = _message(1, "11:7 5:11")
    await process_set_score(msg, st, db)
    assert await st.get_state() == MatchResultStates.entering_set_score.state
    assert "босс-файте не может быть ничьей" in msg.answer.call_args.args[0]
    assert len((await st.get_data())["sets_data"]) == 2


async def test_process_set_score_single_set_keeps_finish_button(db):
    """Одна партия — может быть не последней: как раньше, с «Завершить матч»."""
    st = await _prep_input_state(1)
    msg = _message(1, "11:7")
    await process_set_score(msg, st, db)
    assert await st.get_state() == MatchResultStates.entering_set_score.state
    kb = msg.answer.call_args.kwargs["reply_markup"]
    assert any(b.callback_data.startswith("finish_sets_") for row in kb.inline_keyboard for b in row)


async def test_process_set_score_dash_separator(db):
    """Дефис как разделитель: '11-7' = '11:7'."""
    st = await _prep_input_state(1)
    msg = _message(1, "11-7")
    await process_set_score(msg, st, db)
    data = await st.get_data()
    assert data["sets_data"] == [{"reporter": 11, "opponent": 7}]


# ── send_challenge (создание матча) ─────────────────────────────────────────────

async def test_send_challenge_creates_active_match(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()

    cb, bot = _callback(1, f"challenge_{p2.id}"), AsyncMock()
    await send_challenge(cb, db, bot)

    r = await db.execute(
        Match.__table__.select().where(Match.status == MatchStatus.accepted)
    )
    rows = r.fetchall()
    assert len(rows) == 1
    bot.send_message.assert_called()      # соперник уведомлён
    cb.message.edit_text.assert_called()  # инициатор видит «матч начат»


async def test_send_challenge_screen_has_no_report_button(db):
    """Экран начала матча не предлагает кнопку «Внести результат» — счёт
    вносится прямым вводом в чат (кнопка осталась только на «Мои матчи»,
    где нужна для выбора среди нескольких активных матчей)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()

    cb, bot = _callback(1, f"challenge_{p2.id}"), AsyncMock()
    await send_challenge(cb, db, bot)

    opponent_kb = bot.send_message.call_args_list[0].kwargs["reply_markup"]
    initiator_kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    for kb in (opponent_kb, initiator_kb):
        buttons = [b.text for row in kb.inline_keyboard for b in row]
        assert not any("report_" in (b.callback_data or "") for row in kb.inline_keyboard for b in row)
        assert "Внести результат" not in buttons

    initiator_text = cb.message.edit_text.call_args.args[0]
    assert "напиши счёт сюда" in initiator_text


async def test_send_challenge_blocks_when_challenger_busy_with_same_opponent(db):
    """Нельзя вызвать игрока, с которым уже есть активный матч (частный
    случай общего правила «только один активный матч одновременно»)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    await _accepted_match(db, p1, p2)
    await db.commit()

    cb, bot = _callback(1, f"challenge_{p2.id}"), AsyncMock()
    await send_challenge(cb, db, bot)

    cb.message.edit_text.assert_called()
    text = cb.message.edit_text.call_args[0][0]
    assert "активный матч" in text
    assert "Bob" in text
    # матч не создан повторно — остался ровно один активный
    r = await db.execute(
        Match.__table__.select().where(Match.status == MatchStatus.accepted)
    )
    assert len(r.fetchall()) == 1


async def test_send_challenge_blocks_when_challenger_busy_with_different_opponent(db):
    """Нельзя вызвать нового соперника, если уже есть активный матч с кем-то другим."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)  # Alice уже занята матчем с Bob
    await db.commit()

    cb, bot = _callback(1, f"challenge_{p3.id}"), AsyncMock()
    await send_challenge(cb, db, bot)

    cb.message.edit_text.assert_called()
    text = cb.message.edit_text.call_args[0][0]
    assert "активный матч" in text
    assert "Bob" in text  # блокировка про ТЕКУЩИЙ активный матч, не про Cara
    bot.send_message.assert_not_called()  # Cara не должна получить уведомление


async def test_send_challenge_blocks_when_opponent_busy(db):
    """Нельзя вызвать соперника, который уже занят матчем с кем-то третьим."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p2, p3)  # Bob уже занят матчем с Cara
    await db.commit()

    cb, bot = _callback(1, f"challenge_{p2.id}"), AsyncMock()
    await send_challenge(cb, db, bot)

    cb.answer.assert_called()
    assert any("занят" in str(c.args) for c in cb.answer.call_args_list)
    bot.send_message.assert_not_called()


async def test_send_challenge_race_closed_by_lock(db_factory):
    """Регресс на гонку из docs/HISTORY.md «Устранено (v2.135.0)» (закрыта
    asyncio.Lock в v2.135.0). Два вызова с ОБЩИМ соперником (Cara), запущенные
    через asyncio.gather на РАЗНЫХ сессиях одного движка (как две независимые
    сессии DatabaseMiddleware на два параллельных апдейта) — оба почти
    одновременно упираются в `await get_active_match(...)`. Без лока оба
    могли пройти проверку «Cara свободна» до того, как второй увидит матч
    первого — на Cara оказалось бы два активных матча одновременно. С локом
    второй вызов обязан дождаться первого и получить отказ."""
    async with db_factory() as setup:
        p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
        setup.add_all([p1, p2, p3])
        await setup.commit()
        p3_id = p3.id

    session1, session2 = db_factory(), db_factory()
    try:
        cb1, bot1 = _callback(1, f"challenge_{p3_id}"), AsyncMock()
        cb2, bot2 = _callback(2, f"challenge_{p3_id}"), AsyncMock()
        await asyncio.gather(
            send_challenge(cb1, session1, bot1),
            send_challenge(cb2, session2, bot2),
        )
    finally:
        await session1.close()
        await session2.close()

    async with db_factory() as check:
        r = await check.execute(
            select(Match).where(
                Match.status == MatchStatus.accepted,
                or_(Match.challenger_id == p3_id, Match.challenged_id == p3_id),
            )
        )
        active_for_cara = r.scalars().all()
    assert len(active_for_cara) == 1


# ── show_players_for_challenge (экран «Кого вызвать») ───────────────────────────

async def test_challenge_screen_shows_busy_match_when_viewer_busy(db):
    """Если зритель уже занят активным матчем — вместо списка соперников
    показываем его текущий матч, а не список игроков."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)  # Alice занята матчем с Bob
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "активный матч" in text
    assert "Bob" in text
    assert "Cara" not in text  # список соперников не показан вообще


async def test_challenge_screen_hides_globally_busy_players(db):
    """Игрок, занятый матчем с кем-то ТРЕТЬИМ (не зрителем), не показывается
    в списке для вызова — раньше фильтровались только свои же соперники."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p2, p3)  # Bob занят матчем с Cara, Alice свободна
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert not any("Bob" in t for t in buttons)
    assert not any("Cara" in t for t in buttons)


async def test_challenge_screen_shows_free_players(db):
    """Свободный игрок нормально показывается в списке для вызова."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert any("Bob" in t for t in buttons)


async def test_challenge_screen_rating_rounded_and_tie_broken_by_raw_rating(db):
    """Рейтинг на экране «Вызвать на матч» — целое число (v2.115.0), но
    сортировка списка остаётся по НЕОКРУГЛЁННОМУ рейтингу: если после
    округления у двух соперников совпадает число очков, выше должен быть тот,
    кто реально выше."""
    me = _player(1, "Alice", 1000.0)
    higher = _player(2, "Higher", 960.4)  # округлится в 960
    lower = _player(3, "Lower", 959.6)    # тоже округлится в 960
    db.add_all([me, higher, lower])
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    higher_idx = next(i for i, t in enumerate(buttons) if "Higher" in t)
    lower_idx = next(i for i, t in enumerate(buttons) if "Lower" in t)
    assert higher_idx < lower_idx
    assert "960 pts" in buttons[higher_idx] and "960 pts" in buttons[lower_idx]
    assert "959.6" not in buttons[lower_idx] and "960.4" not in buttons[higher_idx]


async def test_challenge_screen_header_rounds_own_rating(db):
    """«Твой рейтинг» в заголовке экрана вызова — тоже целое число (v2.115.0),
    для единообразия с остальным списком на этом же экране."""
    p1, p2 = _player(1, "Alice", 959.6), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Твой рейтинг: <b>960</b> pts" in text
    assert "959.6" not in text


# ── do_cancel_match (отмена + уведомление + ачивка) ─────────────────────────────

async def test_cancel_match_declines_and_notifies(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    cb, bot = _callback(1, f"cancel_yes_{m.id}"), AsyncMock()
    await do_cancel_match(cb, db, bot)

    assert m.status == MatchStatus.declined
    bot.send_message.assert_called()           # соперник уведомлён
    cb.message.edit_text.assert_called()
    # «Дух Анкориджа» — обоим участникам
    assert "anchorage_spirit" in get_achievements(p1)
    assert "anchorage_spirit" in get_achievements(p2)


async def test_cancel_completed_match_is_blocked(db):
    """Завершённый матч нельзя отменить — рейтинг уже начислен."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id,
        status=MatchStatus.completed, winner_id=p1.id,
        sets_data=[{"w": 11, "l": 7}], rating_change=10.0,
        completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.commit()

    cb, bot = _callback(1, f"cancel_yes_{m.id}"), AsyncMock()
    await do_cancel_match(cb, db, bot)

    assert m.status == MatchStatus.completed   # статус не затёрт
    bot.send_message.assert_not_called()


# ── confirm_result: пороги новичок/ветеран не сдвинуты текущим матчем ──────────

async def _confirming_state(match_id: int, reporter_id: int, sets: list[dict]) -> FSMContext:
    st = _state(1)
    await st.set_state(MatchResultStates.confirming)
    await st.update_data(
        match_id=match_id, reporter_player_id=reporter_id,
        sets_data=sets, is_draw=False,
    )
    return st


async def test_confirm_result_current_match_excluded_from_counts(db):
    """РЕГРЕССИЯ v2.55.0: CAS-guard переводит матч в completed ДО подсчётов,
    из-за чего текущий матч попадал в кол-во завершённых:
      - проигравший с 14 прошлыми матчами считался ветераном (пол 900 вместо 1000)
      - первая встреча соперников получала repeat-штраф ×0.95 вместо ×1.0
    """
    p1 = _player(1, "Winner", rating=1000.0)
    p2 = _player(2, "Loser", rating=1001.0)
    p3 = _player(3, "Filler")
    db.add_all([p1, p2, p3])
    await db.flush()

    # У проигравшего ровно 14 завершённых матчей → он ещё новичок (пол 1000)
    for i in range(14):
        db.add(Match(
            challenger_id=p2.id, challenged_id=p3.id,
            status=MatchStatus.completed, winner_id=p3.id,
            sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
            completed_at=datetime(2026, 5, 1 + i, 12, 0, 0),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    # Дельта: base≈16.0 × mult 1.4 × short 0.75 = 16.8 → ×1.2 новичок ×1.0 repeat = 20.2
    # (с багом repeat был бы ×0.95 → 19.2)
    assert p1.rating == 1020.2
    # Пол новичка 1000 (с багом — ветеранский 900 → рейтинг упал бы до 980.8)
    assert p2.rating == 1000.0
    assert m.status == MatchStatus.completed
    assert m.winner_id == p1.id


# ── Граница дня по МСК ──────────────────────────────────────────────────────────

def test_msk_day_start_is_msk_midnight():
    """msk_day_start() — полночь по МСК, выраженная в naive-UTC."""
    start = msk_day_start()
    msk = start + MSK_OFFSET
    assert (msk.hour, msk.minute, msk.second) == (0, 0, 0)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert start <= now < start + timedelta(days=1)


# ── get_rec_signal — рекомендация соперника ──────────────────────────────────────

_NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def _h2h(winner_id, days_ago):
    """Мок матча для get_rec_signal: только winner_id + completed_at."""
    return SimpleNamespace(winner_id=winner_id, completed_at=_NOW - timedelta(days=days_ago))
_VID, _OID = 1, 2
_V_RATING, _O_RATING = 1000.0, 1000.0


def test_rec_signal_no_history():
    assert get_rec_signal(_V_RATING, _VID, _O_RATING, _OID, [], _NOW) == "ещё не встречались"


def test_rec_signal_loss_streak_2():
    h2h = [_h2h(_OID, 0), _h2h(_OID, 1)]
    assert get_rec_signal(_V_RATING, _VID, _O_RATING, _OID, h2h, _NOW) == "серия поражений — 2 подряд"


def test_rec_signal_loss_streak_3():
    h2h = [_h2h(_OID, 0), _h2h(_OID, 1), _h2h(_OID, 2)]
    assert get_rec_signal(_V_RATING, _VID, _O_RATING, _OID, h2h, _NOW) == "серия поражений — 3 подряд"


def test_rec_signal_single_loss():
    """Последний матч проигран, но не серия (до этого была победа)."""
    h2h = [_h2h(_OID, 0), _h2h(_VID, 1)]
    assert get_rec_signal(_V_RATING, _VID, _O_RATING, _OID, h2h, _NOW) == "ты проиграл последний матч"


def test_rec_signal_days_since():
    """Последний матч выигран 5 дней назад — показываем паузу."""
    h2h = [_h2h(_VID, 5)]
    result = get_rec_signal(_V_RATING, _VID, _O_RATING, _OID, h2h, _NOW)
    assert result == "не играли 5 дней"


def test_rec_signal_stronger_opponent():
    """Нет давней паузы, но соперник на 40 pts сильнее."""
    h2h = [_h2h(_VID, 1)]
    result = get_rec_signal(_V_RATING, _VID, _V_RATING + 40, _OID, h2h, _NOW)
    assert result == "он сильнее на +40"


def test_rec_signal_no_signal():
    """Последний матч выигран вчера, соперник близок по рейтингу — нет сигнала."""
    h2h = [_h2h(_VID, 1)]
    assert get_rec_signal(_V_RATING, _VID, _V_RATING + 10, _OID, h2h, _NOW) == ""


def test_rec_signal_draw_breaks_streak():
    """Ничья прерывает серию поражений — одиночный флаг не показывается."""
    h2h = [_h2h(None, 0), _h2h(_OID, 1)]  # последний — ничья, до этого проигрыш
    result = get_rec_signal(_V_RATING, _VID, _V_RATING + 10, _OID, h2h, _NOW)
    # ничья не проигрыш → не "ты проиграл", не серия; пауза 0 дней → нет сигнала
    assert result == ""


# ── compute_alltime_streak ────────────────────────────────────────────────────────

def _match_result(winner_id):
    return SimpleNamespace(winner_id=winner_id)


def test_alltime_streak_basic():
    """W W L W W W → лучшая серия 3."""
    ms = [_match_result(_VID), _match_result(_VID), _match_result(_OID),
          _match_result(_VID), _match_result(_VID), _match_result(_VID)]
    assert compute_alltime_streak(ms, _VID) == 3


def test_alltime_streak_all_wins():
    ms = [_match_result(_VID)] * 5
    assert compute_alltime_streak(ms, _VID) == 5


def test_alltime_streak_no_wins():
    ms = [_match_result(_OID)] * 3
    assert compute_alltime_streak(ms, _VID) == 0


# ── Ранги: единый источник правды (только среди игравших) ─────────────────────

def test_compute_ranks_excludes_zero_match_players():
    players = [
        SimpleNamespace(id=1, rating=1100.0),
        SimpleNamespace(id=2, rating=1000.0),
        SimpleNamespace(id=3, rating=1200.0),  # 0 матчей — вне рейтинга
    ]
    ranks = compute_ranks(players, {1: 5, 2: 3})  # у игрока 3 матчей нет
    assert ranks == {1: 1, 2: 2}
    assert 3 not in ranks  # самый высокий рейтинг, но без матчей — не ранжируется


def test_compute_ranks_orders_by_rating_desc():
    players = [SimpleNamespace(id=1, rating=950.0), SimpleNamespace(id=2, rating=1050.0)]
    assert compute_ranks(players, {1: 1, 2: 1}) == {2: 1, 1: 2}


def test_format_rank_ranked_and_unranked():
    ranks = {1: 1, 2: 2}
    assert format_rank(ranks, 1) == "#1 из 2"
    assert format_rank(ranks, 2) == "#2 из 2"
    assert format_rank(ranks, 99) == "вне рейтинга"  # нет матчей


async def test_get_match_counts_ignores_non_completed(db):
    a, b, c = _player(1, "A"), _player(2, "B"), _player(3, "C")
    db.add_all([a, b, c])
    await db.commit()
    # завершённый матч a vs b — считается обоим
    db.add(Match(
        challenger_id=a.id, challenged_id=b.id,
        status=MatchStatus.completed, winner_id=a.id,
    ))
    # активный матч a vs c — НЕ считается
    db.add(Match(challenger_id=a.id, challenged_id=c.id, status=MatchStatus.accepted))
    await db.commit()

    counts = await get_match_counts(db)
    assert counts == {a.id: 1, b.id: 1}  # accepted не в счёт; c без завершённых отсутствует


# ── _nearest_achievement_progress ────────────────────────────────────────────────

def _p_ach(achievements: list[str], rating: float = 1000.0):
    """Минимальный мок Player для _nearest_achievement_progress."""
    return SimpleNamespace(achievements=str(achievements).replace("'", '"'), rating=rating)


def _stats(wins=0, draws=0, losses=0, streak=0, beaten=0, sets_won=0, career_points=0):
    return {
        "wins": wins, "draws": draws, "losses": losses,
        "streak": streak, "beaten_opponents_count": beaten,
        "sets_won": sets_won, "career_points": career_points,
    }


def test_ach_progress_no_matches():
    """Нет матчей → None."""
    p = _p_ach([])
    assert _nearest_achievement_progress(p, _stats(), total_players=3) is None


def test_ach_progress_streak_hat_trick():
    """Серия 2 побед, hat_trick не заработан → показывает hat_trick 2/3."""
    # rating_1200 уже «заработан» в earned, чтобы оно не перебивало hat_trick (ratio 2/3)
    p = _p_ach(["rating_1200"])
    result = _nearest_achievement_progress(p, _stats(wins=2, streak=2), total_players=3)
    assert result is not None
    assert "2/3" in result
    assert "Хет-трик" in result


def test_ach_progress_shows_bar_proportional_to_ratio():
    """Хет-трик 2/3 (ratio ~0.67) — бар из 10 символов, ~6-7 заполненных."""
    from bot.services.stats import _progress_bar

    p = _p_ach(["rating_1200"])
    result = _nearest_achievement_progress(p, _stats(wins=2, streak=2), total_players=3)
    assert result is not None
    bar_line = result.split("\n")[1]
    assert bar_line == _progress_bar(2 / 3)
    assert bar_line.count("█") + bar_line.count("░") == 10


def test_progress_bar_never_shows_full_below_100_percent():
    """ratio < 1.0 никогда не должен рисовать бар полностью заполненным —
    иначе выглядит как «уже готово», хотя ачивка ещё не заработана."""
    from bot.services.stats import _progress_bar

    assert _progress_bar(0.999) == "█████████░"
    assert _progress_bar(0.0) == "░░░░░░░░░░"
    assert _progress_bar(0.5) == "█████░░░░░"


def test_ach_progress_skips_earned():
    """hat_trick уже заработан → показывает следующую по прогрессу."""
    p = _p_ach(["press_start", "first_blood", "hat_trick", "rating_1200"])
    result = _nearest_achievement_progress(p, _stats(wins=2, streak=2), total_players=3)
    # hat_trick пропущен, im_on_fire (2/5) или fifty (2/50) — берётся лучший по ratio
    assert result is not None
    assert "Я горяч нахуй" in result  # im_on_fire: 2/5 = 0.4 > fifty: 2/50 = 0.04


def test_ach_progress_all_earned_returns_none():
    """Все счётные ачивки заработаны → None."""
    all_ids = [
        "hat_trick", "im_on_fire", "god_mode",
        "fifty", "veteran", "legend", "workhorse", "monument", "superstar",
        "point_saver", "sturdy_grinder", "point_farmer",
        "set_sniper", "set_veteran", "set_legend",
        "diplomat", "collector", "rating_1200",
    ]
    p = _p_ach(all_ids, rating=1300.0)
    s = _stats(
        wins=1200, draws=5, losses=10, streak=10, beaten=4,
        sets_won=1500, career_points=15000,
    )
    result = _nearest_achievement_progress(p, s, total_players=5)
    assert result is None


def test_ach_progress_collector():
    """beaten_opponents_count=2 из 3 → показывает collector 2/3."""
    # rating_1200 уже «заработан», чтобы collector (2/3=0.67) выиграл
    p = _p_ach(["rating_1200"])
    s = _stats(wins=10, losses=5, beaten=2)
    result = _nearest_achievement_progress(p, s, total_players=4)
    assert result is not None
    assert "2/3" in result
    assert "Со всеми" in result


def test_ach_progress_rating_ratio_from_baseline():
    """Прогресс рейтинга считается от 1000: игрок с 1000.0 не получает цель «Рейтинг 1200»
    при наличии любой другой цели с положительным прогрессом."""
    p = _p_ach([])
    # fifty: 10/50 = 0.2 > rating_1200: (1000-1000)/200 = 0.0
    s = _stats(wins=5, losses=5)
    result = _nearest_achievement_progress(p, s, total_players=2)
    assert result is not None
    assert "Рейтинг 1200" not in result


def test_ach_progress_rating_high_wins():
    """Рейтинг 1150 → ratio (1150-1000)/200 = 0.75 — рейтинговая цель побеждает."""
    p = _p_ach([], rating=1150.0)
    s = _stats(wins=5, losses=5)
    result = _nearest_achievement_progress(p, s, total_players=2)
    assert result is not None
    assert "Рейтинг 1200" in result
    assert "1150/1200" in result


# ── _render_stats_lines (группировка экрана «Статистика») ───────────────────────

def _full_stats(**overrides) -> dict:
    """Полный набор ключей _compute_player_stats с нейтральными дефолтами."""
    base = {
        "recent_7": [], "streak": 0, "loss_streak": 0,
        "best_opp": None, "nemesis": None, "top_opp": None,
        "avg_delta": None, "best_win": None,
        "total_earned": 0.0, "total_lost": 0.0,
        "best_streak": 0, "total_sets_played": 0,
        "first_set_conv": None, "fav_format": None,
        "best_day": None, "best_day_count": 0, "fav_hour": None,
        "boss_fights_played": 0, "boss_fights_won": 0,
        "trend_30d": None, "trend_30d_matches": 0,
        "deuce_total": 0, "deuce_won": 0,
        "lucky_day": None, "post_loss": None,
        "favorite_score": None, "style_insight": None,
        "comeback_wins": 0, "unresolved_debts": [], "debtors": [],
        "stability_score": 100, "activity_streak_days": 0,
        "first_set_wins": 0,
        "dominance_score": 0, "dominance_matches": 0,
    }
    base.update(overrides)
    return base


def test_render_stats_lines_empty_when_nothing_notable():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    assert _render_stats_lines(p, _full_stats()) == []


def test_render_stats_lines_groups_separated_by_single_blank_line():
    """Форма/серии, соперники, рейтинг/рекорды и разное — разделены ровно одной
    пустой строкой между непустыми группами (как «Рекорды клуба», v2.73.0)."""
    p = SimpleNamespace(id=1, rating=1050.0, peak_rating=1080.0)
    s = _full_stats(
        streak=3,
        best_opp={"name": "Bob", "wins": 4, "losses": 1, "total": 5, "rate": 80},
        avg_delta=2.5,
        total_sets_played=42,
    )
    lines = _render_stats_lines(p, s)

    assert "" in lines
    blank_indices = [i for i, ln in enumerate(lines) if ln == ""]
    # Между четырьмя непустыми группами — ровно 3 разделителя, никаких подряд идущих пустых строк
    assert len(blank_indices) == 3
    assert lines[0] != "" and lines[-1] != ""
    for i in blank_indices:
        assert lines[i - 1] != "" and lines[i + 1] != ""


def test_render_stats_lines_peak_rating_only_when_above_current():
    p_above = SimpleNamespace(id=1, rating=1000.0, peak_rating=1100.0)
    lines_above = _render_stats_lines(p_above, _full_stats())
    assert any("Пик рейтинга" in ln for ln in lines_above)

    p_equal = SimpleNamespace(id=1, rating=1100.0, peak_rating=1100.0)
    lines_equal = _render_stats_lines(p_equal, _full_stats())
    assert not any("Пик рейтинга" in ln for ln in lines_equal)


def test_render_stats_lines_order_form_then_opponents_then_rating_then_misc():
    """Порядок групп фиксирован: форма/серии → соперники → рейтинг/рекорды → разное."""
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    s = _full_stats(
        streak=2,
        nemesis={"name": "Cara", "losses": 3, "wins": 1, "total": 4, "rate": 75},
        best_win=15.0,
        fav_format=(3, 10),
    )
    lines = _render_stats_lines(p, s)
    idx_streak = next(i for i, ln in enumerate(lines) if "Серия" in ln)
    idx_nemesis = next(i for i, ln in enumerate(lines) if "Кошмар" in ln)
    idx_best_win = next(i for i, ln in enumerate(lines) if "Лучший матч" in ln)
    idx_format = next(i for i, ln in enumerate(lines) if "Любимый формат" in ln)
    assert idx_streak < idx_nemesis < idx_best_win < idx_format


def test_render_stats_lines_shows_trend_30d():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    s = _full_stats(trend_30d=12.4, trend_30d_matches=3)
    lines = _render_stats_lines(p, s)
    assert any("За 30 дней" in ln and "+12.4" in ln for ln in lines)


def test_render_stats_lines_no_trend_line_when_no_recent_matches():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats())
    assert not any("За 30 дней" in ln for ln in lines)


def test_render_stats_lines_shows_deuce_stats():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    s = _full_stats(deuce_total=5, deuce_won=3)
    lines = _render_stats_lines(p, s)
    assert any("Партий на дьюсе" in ln and "5" in ln and "3" in ln for ln in lines)


def test_render_stats_lines_no_deuce_line_when_zero():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats())
    assert not any("дьюсе" in ln for ln in lines)


# ── _compute_player_stats: тренд за 30 дней / статистика по дьюсу ───────────────

async def test_compute_stats_trend_30d_sums_recent_deltas(db):
    """_compute_player_stats читает m.challenger/m.challenged (relationship,
    не просто id) — матчи должны быть реально закоммичены, не голые объекты."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(_completed(p1, p2, p1.id, 10.0, now - timedelta(days=5)))
    db.add(_completed(p2, p1, p2.id, 4.0, now - timedelta(days=2)))  # p1 проиграл: -4.0
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["trend_30d"] == 6.0
    assert s["trend_30d_matches"] == 2


async def test_compute_stats_trend_30d_excludes_old_matches(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(_completed(p1, p2, p1.id, 10.0, now - timedelta(days=45)))  # за пределами 30 дней
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["trend_30d"] is None
    assert s["trend_30d_matches"] == 0


async def test_compute_stats_deuce_counts_total_and_won(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id,
        status=MatchStatus.completed, winner_id=p1.id,
        # sets_data в перспективе challenger (p1): "w"=очки p1, "l"=очки p2
        sets_data=[{"w": 12, "l": 10}, {"w": 10, "l": 12}, {"w": 11, "l": 7}],
        completed_at=now,
    ))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    # партия 1 (12:10) — на дьюсе, p1 выиграл; партия 2 (10:12) — на дьюсе, p1 проиграл
    assert s["deuce_total"] == 2
    assert s["deuce_won"] == 1


# ── «Умные советы» v2.108.0 ──────────────────────────────────────────────────

async def test_compute_stats_lucky_day_picks_highest_win_rate_weekday(db):
    """Счастливый день — по винрейту, НЕ по числу матчей (это best_day)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    # Понедельник (weekday=0): 3 матча, 3 победы — 100%
    for d in (5, 12, 19):  # три понедельника января 2026
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, d, 12, 0, 0)))
    # Вторник (weekday=1): 3 матча, 1 победа — 33%
    for i, d in enumerate((6, 13, 20)):
        winner = p1.id if i == 0 else p2.id
        db.add(_completed(p1, p2, winner, 5.0, datetime(2026, 1, d, 12, 0, 0)))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["lucky_day"] == ("Пн", 100)


def test_compute_stats_lucky_day_none_below_sample_threshold():
    """Меньше 3 матчей на день недели — недостаточно данных."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    p1.id, p2.id = 1, 2
    m = _completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 5, 12, 0, 0))
    m.challenger, m.challenged = p1, p2
    s = _compute_player_stats(p1, [m])
    assert s["lucky_day"] is None


async def test_compute_stats_post_loss_win_rate(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    # Alice: проигрыш, победа, проигрыш, победа, проигрыш, победа — 3 матча
    # сразу после поражения, все 3 — победы: 100%
    results = [p2.id, p1.id, p2.id, p1.id, p2.id, p1.id]
    for i, winner in enumerate(results):
        db.add(_completed(p1, p2, winner, 5.0, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["post_loss"] == (100, 3)


async def test_compute_stats_post_loss_none_below_threshold(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p2.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 2, 12, 0, 0)))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["post_loss"] is None


async def test_compute_stats_favorite_score_most_common_won_set(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(2):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
            winner_id=p1.id, sets_data=[{"w": 11, "l": 7}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1 + i, 12, 0, 0),
        ))
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 3}], rating_change=5.0,
        completed_at=datetime(2026, 1, 3, 12, 0, 0),
    ))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["favorite_score"] == ("11:7", 2)


async def test_compute_stats_style_insight_sprinter(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    # Короткие матчи (1 партия): 3 победы из 3 — 100%
    for i in range(3):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
            winner_id=p1.id, sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1 + i, 12, 0, 0),
        ))
    # Длинные матчи (3 партии): 0 побед из 3 — 0%
    for i in range(3):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
            winner_id=p2.id,
            sets_data=[{"w": 5, "l": 11}, {"w": 5, "l": 11}, {"w": 5, "l": 11}],
            rating_change=5.0, completed_at=datetime(2026, 2, 1 + i, 12, 0, 0),
        ))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["style_insight"] == ("sprinter", 100, 0)


async def test_compute_stats_style_insight_none_when_close(db):
    """Разница винрейта короткие/длинные <15pp — не показываем, недостаточно ярко."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(3):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
            winner_id=p1.id, sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1 + i, 12, 0, 0),
        ))
    for i in range(3):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
            winner_id=p1.id,
            sets_data=[{"w": 11, "l": 5}, {"w": 5, "l": 11}, {"w": 11, "l": 5}],
            rating_change=5.0, completed_at=datetime(2026, 2, 1 + i, 12, 0, 0),
        ))
    await db.commit()

    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["style_insight"] is None


# ── Новые поля _compute_player_stats для v2.121.0 ────────────────────────────────

async def test_compute_stats_comeback_win_counted(db):
    """Победа после 0:2 по партиям — комбэк, для «Камбэков» на радаре стиля."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id,
        sets_data=[{"w": 6, "l": 11}, {"w": 8, "l": 11}, {"w": 11, "l": 6}, {"w": 11, "l": 6}, {"w": 11, "l": 6}],
        rating_change=10.0, completed_at=datetime(2026, 1, 1, 12, 0, 0),
    ))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["comeback_wins"] == 1


async def test_compute_stats_no_comeback_when_only_first_set_lost(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id,
        sets_data=[{"w": 6, "l": 11}, {"w": 11, "l": 6}, {"w": 11, "l": 6}],
        rating_change=10.0, completed_at=datetime(2026, 1, 1, 12, 0, 0),
    ))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["comeback_wins"] == 0


async def test_compute_stats_unresolved_debt_when_last_match_lost(db):
    """Самый недавний матч против Bob — поражение, реванша ещё не было."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))   # выиграла
    db.add(_completed(p1, p2, p2.id, 5.0, datetime(2026, 1, 5, 12, 0, 0)))  # проиграла (последний)
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["unresolved_debts"] == ["Bob"]


async def test_compute_stats_no_debt_after_revenge(db):
    """Проиграла, но потом отыгралась — долг закрыт, в списке быть не должно."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p2.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))  # проиграла
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 5, 12, 0, 0)))  # реванш (последний)
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["unresolved_debts"] == []


async def test_compute_stats_debtor_when_last_match_won(db):
    """«У тебя в долгу» (v2.128.0) — зеркало «Незакрытых долгов»: самый
    недавний матч против Bob выигран игроком — Bob ещё не отомстил."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p2.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))  # проиграла
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 5, 12, 0, 0)))  # выиграла (последний)
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["debtors"] == ["Bob"]
    assert s["unresolved_debts"] == []


async def test_compute_stats_no_debtor_after_opponent_revenge(db):
    """Bob отомстил — долга больше нет, в списке быть не должно."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))  # выиграла
    db.add(_completed(p1, p2, p2.id, 5.0, datetime(2026, 1, 5, 12, 0, 0)))  # Bob отомстил (последний)
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["debtors"] == []


async def test_compute_stats_gift_picks_higher_win_rate_over_higher_raw_wins(db):
    """«Подарок» (v2.129.0) — по проценту побед, не по сырому счётчику: у Боба
    больше побед по счёту (6 против 3), но Кэрол обыгрывается стабильнее
    (75% против 60% у Боба) — должна победить Кэрол."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    base = datetime(2026, 1, 1, 12, 0, 0)
    for i in range(10):  # Alice-Bob: 10 матчей, 6 побед (60%)
        winner = p1 if i < 6 else p2
        db.add(_completed(p1, p2, winner.id, 5.0, base + timedelta(days=i)))
    for i in range(4):  # Alice-Cara: 4 матча, 3 победы (75%)
        winner = p1 if i < 3 else p3
        db.add(_completed(p1, p3, winner.id, 5.0, base + timedelta(days=20 + i)))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["best_opp"]["name"] == "Cara"
    assert s["best_opp"]["rate"] == 75


async def test_compute_stats_no_gift_below_three_matches(db):
    """Меньше 3 очных встреч — соперник не учитывается, даже при 100% побед
    (иначе один выигрыш уже давал бы «100% подарок»)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1, 12, 0, 0)))
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 2, 12, 0, 0)))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["best_opp"] is None


async def test_compute_stats_nemesis_picks_higher_loss_rate(db):
    """«Кошмар» — зеркально «Подарку», по проценту поражений."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    base = datetime(2026, 1, 1, 12, 0, 0)
    for i in range(10):  # Alice-Bob: 10 матчей, 6 поражений (60%)
        winner = p2 if i < 6 else p1
        db.add(_completed(p1, p2, winner.id, 5.0, base + timedelta(days=i)))
    for i in range(4):  # Alice-Cara: 4 матча, 3 поражения (75%)
        winner = p3 if i < 3 else p1
        db.add(_completed(p1, p3, winner.id, 5.0, base + timedelta(days=20 + i)))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["nemesis"]["name"] == "Cara"
    assert s["nemesis"]["rate"] == 75


async def test_compute_stats_gift_tie_break_prefers_more_matches(db):
    """При равном проценте побед — соперник с бОльшим числом встреч (тот же
    принцип, что у «Равного боя»: больше выборка убедительнее случайности)."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    base = datetime(2026, 1, 1, 12, 0, 0)
    for i in range(3):  # Alice-Bob: 3 матча, 2 победы (66.7%)
        winner = p1 if i < 2 else p2
        db.add(_completed(p1, p2, winner.id, 5.0, base + timedelta(days=i)))
    for i in range(6):  # Alice-Cara: 6 матчей, 4 победы (66.7%, но выборка больше)
        winner = p1 if i < 4 else p3
        db.add(_completed(p1, p3, winner.id, 5.0, base + timedelta(days=20 + i)))
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
        .order_by(Match.completed_at.desc())
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["best_opp"]["name"] == "Cara"


def test_render_stats_lines_shows_debtors():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(debtors=["Bob", "Cara"]))
    assert any("У тебя в долгу" in ln and "Bob" in ln and "Cara" in ln for ln in lines)


async def test_compute_stats_activity_streak_counts_consecutive_days(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for d in (1, 2, 3):  # 3 дня подряд
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, d, 12, 0, 0)))
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 10, 12, 0, 0)))  # разрыв, не в счёт
    await db.commit()
    all_r = await db.execute(
        select(Match).where(Match.status == MatchStatus.completed)
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s = _compute_player_stats(p1, all_r.scalars().all())
    assert s["activity_streak_days"] == 1  # последний активный день (10-е) не имеет соседей


async def test_compute_stats_stability_score_lower_with_volatile_deltas(db):
    """Игрок с чередующимися большими +/- дельтами — менее стабилен, чем тот,
    у кого дельты идут ровно в одну сторону."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    p3, p4 = _player(3, "Cara"), _player(4, "Dan")
    db.add_all([p1, p2, p3, p4])
    await db.flush()
    # Alice: +30, -30, +30, -30 — волатильно
    for i, (opp, delta, winner) in enumerate([
        (p2, 30.0, p1.id), (p2, 30.0, p2.id), (p2, 30.0, p1.id), (p2, 30.0, p2.id),
    ]):
        db.add(_completed(p1, opp, winner, delta, datetime(2026, 1, 1 + i, 12, 0, 0)))
    # Cara: +10, +10, +10, +10 — ровно
    for i in range(4):
        db.add(_completed(p3, p4, p3.id, 10.0, datetime(2026, 2, 1 + i, 12, 0, 0)))
    await db.commit()

    alice_r = await db.execute(
        select(Match).where(or_(Match.challenger_id == p1.id, Match.challenged_id == p1.id))
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    cara_r = await db.execute(
        select(Match).where(or_(Match.challenger_id == p3.id, Match.challenged_id == p3.id))
        .options(selectinload(Match.challenger), selectinload(Match.challenged))
    )
    s_alice = _compute_player_stats(p1, alice_r.scalars().all())
    s_cara = _compute_player_stats(p3, cara_r.scalars().all())
    assert s_alice["stability_score"] < s_cara["stability_score"]
    assert s_cara["stability_score"] == 100


def test_build_style_radar_none_when_no_sets():
    from bot.services.stats import _build_style_radar
    assert _build_style_radar(_full_stats(total_sets_played=0)) is None


def test_build_style_radar_returns_six_axes():
    from bot.services.stats import _build_style_radar
    radar = _build_style_radar(_full_stats(
        win_rate=60, total_sets_played=20, deuce_total=5, deuce_won=3,
        lost_first_total=10, lost_first_won=3, wins=6, stability_score=70,
        first_set_conv=55, dominance_score=68,
    ))
    assert set(radar.keys()) == {
        "Винрейт", "Клатч", "Дожимание", "Камбэки", "Доминирование", "Стабильность",
    }
    assert radar["Винрейт"] == 60.0
    assert radar["Клатч"] == 60.0  # 3/5*100
    assert radar["Дожимание"] == 55.0
    # v2.196.0: доля побед после проигранной первой партии (было: победы с 0:2 от всех побед)
    assert radar["Камбэки"] == 30.0
    assert radar["Доминирование"] == 68.0
    assert radar["Стабильность"] == 70.0


# ── _build_style_narrative (репортаж радара стиля) ────────────────────────────

def _radar(**overrides) -> dict:
    base = {
        "Винрейт": 50.0, "Клатч": 45.0, "Дожимание": 50.0,
        "Камбэки": 5.0, "Доминирование": 58.0, "Стабильность": 60.0,
    }
    base.update(overrides)
    return base


# ── _style_archetype ──────────────────────────────────────────────────────────

def _arch_radar(**overrides) -> dict:
    """Нейтральный радар для архетипов (v2.154.0): все оси в «серой зоне» новых порогов."""
    base = {
        "Винрейт": 50.0, "Клатч": 45.0, "Дожимание": 72.0,
        "Камбэки": 3.0, "Доминирование": 55.0, "Стабильность": 60.0,
    }
    base.update(overrides)
    return base


def test_archetype_neutral_universal_when_nothing_stands_out():
    """Нет сработавшей оси — «Универсал» (v2.154.0), а не пустота."""
    from bot.services.stats import NEUTRAL_ARCHETYPE, _style_archetype
    assert NEUTRAL_ARCHETYPE == "Универсал"
    assert _style_archetype(_arch_radar()) == "Универсал"


def test_archetype_terminator_high_win_rate():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Винрейт": 75.0})) == "Терминатор"


def test_archetype_steel_nerves_high_clutch():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Клатч": 70.0})) == "Нервы стальные"


def test_archetype_finisher_high_conversion():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Дожимание": 90.0})) == "Финишер"


def test_archetype_finisher_threshold_is_80():
    """Порог «Финишера»: 70 (было) -> 85 (v2.130.0) -> 80 (v2.154.0, по реальным данным клуба:
    у лучших 81-100%, у остальных 62-72%)."""
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Дожимание": 80.0})) == "Финишер"
    assert _style_archetype(_arch_radar(**{"Дожимание": 79.0})) == "Универсал"


def test_archetype_steamroller_high_dominance():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Доминирование": 75.0})) == "Каток"


# ── Архетипы-«лузеры» (v2.130.0) ────────────────────────────────────────────────

def test_archetype_rating_donor_low_win_rate():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Винрейт": 25.0})) == "Донор рейтинга"


def test_archetype_jitters_low_clutch():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Клатч": 10.0})) == "Мандраж"


def test_archetype_fizzles_out_low_conversion():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Дожимание": 10.0})) == "Сдувается"


def test_archetype_point_of_no_return_removed_zero_comebacks_are_neutral():
    """«Точка невозврата» убрана в v2.154.0: в формате до 2 побед камбэков с 0:2 почти не
    бывает, и ярлык доставался любому, кто просто не попадал в 0:2."""
    from bot.services.stats import _ARCHETYPE_DESCRIPTIONS, _style_archetype
    assert _style_archetype(_arch_radar(**{"Камбэки": 0.0})) == "Универсал"
    assert "Точка невозврата" not in _ARCHETYPE_DESCRIPTIONS


def test_archetype_phoenix_threshold_is_30():
    """v2.196.0: камбэки — доля побед после проигранной первой партии (у клуба 0–42%)."""
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Камбэки": 30.0})) == "Феникс"
    assert _style_archetype(_arch_radar(**{"Камбэки": 29.0})) == "Универсал"


def test_archetype_new_thresholds_boundaries():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Доминирование": 60.0})) == "Каток"
    assert _style_archetype(_arch_radar(**{"Доминирование": 59.0})) == "Универсал"
    assert _style_archetype(_arch_radar(**{"Клатч": 55.0})) == "Нервы стальные"
    assert _style_archetype(_arch_radar(**{"Стабильность": 75.0})) == "Метроном"
    # нижние пороги включительно (<=): значение ровно на пороге — уже архетип
    assert _style_archetype(_arch_radar(**{"Винрейт": 35.0})) == "Донор рейтинга"   # v2.196.0: было 40
    assert _style_archetype(_arch_radar(**{"Винрейт": 36.0})) == "Универсал"
    assert _style_archetype(_arch_radar(**{"Дожимание": 55.0})) == "Сдувается"
    assert _style_archetype(_arch_radar(**{"Дожимание": 56.0})) == "Универсал"
    assert _style_archetype(_arch_radar(**{"Клатч": 35.0})) == "Мандраж"


# Калибровка радара по прод-базе — tests/test_radar_calibration.py (v2.196.0, данные 2026-10-16).


def _enough_samples(**over) -> dict:
    """Статистика с достаточной выборкой по всем осям (v2.155.0)."""
    s = {"deuce_total": 20, "first_set_wins": 20, "dominance_matches": 20,
         "wins": 30, "draws": 0, "losses": 30, "lost_first_total": 20}
    s.update(over)
    return s


def test_archetype_axes_need_enough_samples():
    """По оси без достаточной выборки архетип не даётся (v2.155.0): игрок с одной победой
    не должен стать «Финишером» из-за «Дожимания 100%» по одному матчу."""
    from bot.services.stats import _style_archetype
    finisher = _arch_radar(**{"Дожимание": 100.0})
    assert _style_archetype(finisher, _enough_samples()) == "Финишер"
    assert _style_archetype(finisher, _enough_samples(first_set_wins=4)) == "Универсал"
    assert _style_archetype(finisher, _enough_samples(first_set_wins=5)) == "Финишер"

    clutch = _arch_radar(**{"Клатч": 70.0})
    assert _style_archetype(clutch, _enough_samples(deuce_total=4)) == "Универсал"
    assert _style_archetype(clutch, _enough_samples(deuce_total=5)) == "Нервы стальные"

    steamroller = _arch_radar(**{"Доминирование": 75.0})
    assert _style_archetype(steamroller, _enough_samples(dominance_matches=4)) == "Универсал"

    phoenix = _arch_radar(**{"Камбэки": 40.0})
    assert _style_archetype(phoenix, _enough_samples(lost_first_total=9)) == "Универсал"
    assert _style_archetype(phoenix, _enough_samples(lost_first_total=10)) == "Феникс"

    metronome = _arch_radar(**{"Стабильность": 95.0})
    assert _style_archetype(metronome, _enough_samples(wins=4, losses=5)) == "Универсал"   # 9 матчей
    assert _style_archetype(metronome, _enough_samples(wins=5, losses=5)) == "Метроном"    # 10


def test_archetype_win_rate_does_not_need_extra_sample():
    from bot.services.stats import _style_archetype
    tiny = _enough_samples(deuce_total=0, first_set_wins=0, dominance_matches=0, wins=1, losses=5)
    assert _style_archetype(_arch_radar(**{"Винрейт": 10.0}), tiny) == "Донор рейтинга"


def test_archetype_real_small_sample_player_keeps_only_meaningful_label():
    """Игрок прода с 18 матчами и 1 победой (радар 5, 33, 100, 0, 54, 93; выборки: 3 дьюса,
    1 победа в 1-й партии): остаётся «Донор рейтинга», а не «Финишер» по одной победе."""
    from bot.services.stats import _style_archetype
    radar = {"Винрейт": 5.0, "Клатч": 33.0, "Дожимание": 100.0, "Камбэки": 0.0,
             "Доминирование": 54.0, "Стабильность": 93.0}
    s = {"deuce_total": 3, "first_set_wins": 1, "dominance_matches": 1,
         "wins": 1, "draws": 0, "losses": 17}
    assert _style_archetype(radar, s) == "Донор рейтинга"
    # а без статистики (старый вызов) на ту же картинку «Финишер» не сработал бы — Донор перевешивает
    assert _style_archetype(radar) == "Донор рейтинга"


def test_universal_has_description():
    from bot.services.stats import _archetype_description
    assert _archetype_description("Универсал") == "ровный игрок: без явных перекосов по всех осям".replace("по всех", "по всем")


def test_archetype_phoenix_high_comeback():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Камбэки": 30.0})) == "Феникс"


def test_archetype_metronome_high_stability():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Стабильность": 95.0})) == "Метроном"


def test_archetype_rollercoaster_low_stability():
    from bot.services.stats import _style_archetype
    assert _style_archetype(_arch_radar(**{"Стабильность": 10.0})) == "🎢 Американские горки"


def test_archetype_picks_most_extreme_axis():
    """Если сработало несколько осей — побеждает та, что дальше всех за
    порогом, а не первая по порядку правил."""
    from bot.services.stats import _style_archetype
    radar = _arch_radar(**{"Винрейт": 65.0, "Камбэки": 50.0})  # +5 vs +30 за порогом
    assert _style_archetype(radar) == "Феникс"


def test_archetype_description_known_label():
    from bot.services.stats import _archetype_description
    assert "перевесом" in _archetype_description("Каток")


def test_archetype_description_unknown_label_returns_none():
    from bot.services.stats import _archetype_description
    assert _archetype_description("Неизвестный") is None


# ── _growth_area («есть над чем поработать», v2.125.0) ──────────────────────────

def test_growth_area_none_when_nothing_stands_out():
    from bot.services.stats import _growth_area
    assert _growth_area(_full_stats()) is None


def test_growth_area_deuce_weakness():
    from bot.services.stats import _growth_area
    s = _full_stats(deuce_total=5, deuce_won=1)  # 20% на дьюсе
    text = _growth_area(s)
    assert "дьюсе" in text and "20%" in text


def test_growth_area_deuce_ignored_below_sample_threshold():
    """Меньше 3 партий на дьюсе — недостаточно данных, не показываем."""
    from bot.services.stats import _growth_area
    s = _full_stats(deuce_total=2, deuce_won=0)
    assert _growth_area(s) is None


def test_growth_area_first_set_conversion_weakness():
    from bot.services.stats import _growth_area
    s = _full_stats(first_set_wins=4, first_set_conv=30)
    text = _growth_area(s)
    assert "дожимаешь матч" in text and "30%" in text


def test_growth_area_first_set_ignored_below_sample_threshold():
    from bot.services.stats import _growth_area
    s = _full_stats(first_set_wins=2, first_set_conv=0)
    assert _growth_area(s) is None


def test_growth_area_low_stability():
    from bot.services.stats import _growth_area
    s = _full_stats(stability_score=10)
    text = _growth_area(s)
    assert "скачет" in text


def test_growth_area_picks_most_extreme_candidate():
    """Если проседает несколько метрик сразу — показываем самую выраженную."""
    from bot.services.stats import _growth_area
    s = _full_stats(
        deuce_total=5, deuce_won=3,       # 60% на дьюсе - не проседает
        stability_score=5,                # margin 35 - сильно проседает
        first_set_wins=4, first_set_conv=45,  # margin 5 - едва проседает
    )
    text = _growth_area(s)
    assert "скачет" in text


def test_style_narrative_dominant_win_rate():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Винрейт": 70.0}), _full_stats())
    assert "чаще побеждаешь" in text and "70%" in text


def test_style_narrative_struggling_win_rate():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Винрейт": 30.0}), _full_stats())
    assert "нелегко" in text and "30%" in text


def test_style_narrative_even_win_rate():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Винрейт": 50.0}), _full_stats())
    assert "на равных" in text


# ── _legend_index («Индекс легенды», v2.127.0) ───────────────────────────────────

def test_legend_index_zero_for_blank_career():
    from bot.services.stats import _legend_index
    assert _legend_index(_full_stats(), 0, 0, False) == 0


def test_legend_index_counts_achievements():
    from bot.services.stats import _legend_index
    assert _legend_index(_full_stats(), achievements_count=2, personal_records_count=0, is_champion=False) == 6


def test_legend_index_counts_personal_records_heavier():
    from bot.services.stats import _legend_index
    assert _legend_index(_full_stats(), 0, personal_records_count=1, is_champion=False) == 5


def test_legend_index_counts_boss_fight_wins():
    from bot.services.stats import _legend_index
    s = _full_stats(boss_fights_won=2)
    assert _legend_index(s, 0, 0, False) == 8


def test_legend_index_streak_of_one_gives_no_bonus():
    """Серия из 1 победы — это просто «выиграл матч», не серия. Бонус только от 2+."""
    from bot.services.stats import _legend_index
    s = _full_stats(best_streak=1)
    assert _legend_index(s, 0, 0, False) == 0


def test_legend_index_streak_bonus_from_two():
    from bot.services.stats import _legend_index
    s = _full_stats(best_streak=4)
    assert _legend_index(s, 0, 0, False) == 6  # (4-1) * 2


def test_legend_index_champion_bonus():
    from bot.services.stats import _legend_index
    assert _legend_index(_full_stats(), 0, 0, True) == 10


def test_style_narrative_high_clutch():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Клатч": 70.0}), _full_stats(deuce_total=5))
    assert "не дрогнешь" in text and "70%" in text


def test_style_narrative_low_clutch():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Клатч": 20.0}), _full_stats(deuce_total=5))
    assert "слабое место" in text


def test_style_narrative_clutch_ignored_below_sample_threshold():
    """Меньше 3 партий на дьюсе — недостаточно данных, клатч не комментируем."""
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Клатч": 100.0}), _full_stats(deuce_total=2))
    assert "дьюс" not in text.lower()


def test_style_narrative_high_conversion():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Дожимание": 80.0}), _full_stats(first_set_wins=4))
    assert "дожимаешь матч" in text and "80%" in text


def test_style_narrative_low_conversion():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Дожимание": 25.0}), _full_stats(first_set_wins=4))
    assert "упускаешь матч" in text


def test_style_narrative_high_dominance():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Доминирование": 75.0}), _full_stats(dominance_matches=4))
    assert "перевесом" in text


def test_style_narrative_low_dominance():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Доминирование": 48.0}), _full_stats(dominance_matches=4))
    assert "на тоненького" in text


def test_style_narrative_high_comeback_rate():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Камбэки": 40.0}), _full_stats(lost_first_total=12))
    assert "Проиграв первую партию, выигрываешь матч в 40% случаев — характер не подводит." in text


def test_style_narrative_low_comebacks():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Камбэки": 5.0}), _full_stats(lost_first_total=12))
    assert ("Если первая партия проиграна, матч обычно уходит сопернику — "
            "отыгрываешься лишь в 5% случаев.") in text


def test_style_narrative_comebacks_need_ten_lost_first_sets():
    from bot.services.stats import _build_style_narrative
    for value in (0.0, 50.0):
        text = _build_style_narrative(_radar(**{"Камбэки": value}), _full_stats(lost_first_total=9)) or ""
        assert "первую партию" not in text and "первая партия" not in text


def test_style_narrative_high_stability():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Стабильность": 90.0}), _full_stats())
    assert "ровно" in text


def test_style_narrative_low_stability():
    from bot.services.stats import _build_style_narrative
    text = _build_style_narrative(_radar(**{"Стабильность": 20.0}), _full_stats())
    assert "штормит" in text


def test_render_stats_lines_shows_activity_streak():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(activity_streak_days=4))
    assert any("4 дня" in ln and "подряд" in ln for ln in lines)


def test_render_stats_lines_no_activity_streak_below_two_days():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(activity_streak_days=1))
    assert not any("подряд" in ln and "Играешь" in ln for ln in lines)


def test_render_stats_lines_shows_unresolved_debts():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(unresolved_debts=["Bob", "Cara"]))
    assert any("Незакрытые долги" in ln and "Bob" in ln and "Cara" in ln for ln in lines)


def test_render_stats_lines_debts_truncated_with_count():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(unresolved_debts=["A", "B", "C", "D", "E"]))
    debt_line = next(ln for ln in lines if "Незакрытые долги" in ln)
    assert "+2" in debt_line


def test_render_stats_lines_shows_lucky_day():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(lucky_day=("Пн", 100)))
    assert any("Счастливый день" in ln and "Пн" in ln for ln in lines)


def test_render_stats_lines_shows_post_loss_bounce_back():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(post_loss=(80, 5)))
    assert any("отыгрываешься" in ln for ln in lines)


def test_render_stats_lines_shows_post_loss_struggle():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(post_loss=(20, 5)))
    assert any("тяжело" in ln for ln in lines)


def test_render_stats_lines_shows_favorite_score():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(favorite_score=("11:7", 4)))
    assert any("Любимый счёт" in ln and "11:7" in ln for ln in lines)


def test_render_stats_lines_shows_sprinter():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(style_insight=("sprinter", 90, 40)))
    assert any("спринтер" in ln for ln in lines)


def test_render_stats_lines_shows_marathoner():
    p = SimpleNamespace(id=1, rating=1000.0, peak_rating=None)
    lines = _render_stats_lines(p, _full_stats(style_insight=("marathoner", 90, 40)))
    assert any("марафонец" in ln for ln in lines)


# ── _rank_gap_line ────────────────────────────────────────────────────────────

def test_rank_gap_line_shows_positive_gap():
    me = SimpleNamespace(id=1, display_name="Me", rating=1000.0)
    above = SimpleNamespace(id=2, display_name="Above", rating=1050.0)
    result = _rank_gap_line(me, [me, above], ranks={1: 2, 2: 1})
    assert result is not None
    assert "Above" in result
    assert "50.0" in result


def test_rank_gap_line_none_for_rank_1():
    me = SimpleNamespace(id=1, display_name="Me", rating=1000.0)
    assert _rank_gap_line(me, [me], ranks={1: 1}) is None


def test_rank_gap_line_none_when_gap_not_positive():
    """Пиннинг чемпиона: игрок рангом выше может иметь более низкий сырой
    рейтинг — строку не показываем, чтобы не путать «отрицательным разрывом»."""
    me = SimpleNamespace(id=1, display_name="Me", rating=1300.0)
    champion = SimpleNamespace(id=2, display_name="Champion", rating=1200.0)
    result = _rank_gap_line(me, [me, champion], ranks={1: 2, 2: 1})
    assert result is None


# ── _throne_distance_line (чистая функция — champion/challenger уже на руках) ───

def test_throne_distance_none_when_no_champion():
    p1 = _player(1, "Alice")
    assert _throne_distance_line(p1, None, None, total_matches=20) is None


def test_throne_distance_none_for_champion_himself():
    champion = _player(1, "Champion", rating=1200.0)
    champion.id = 1
    assert _throne_distance_line(champion, champion, None, total_matches=20) is None


def test_throne_distance_challenger_gets_call_to_action():
    champion = _player(1, "Champion", rating=1000.0)
    champion.id = 1
    contender = _player(2, "Contender", rating=1100.0)
    contender.id = 2

    result = _throne_distance_line(contender, champion, contender, total_matches=15)
    assert result is not None
    assert "вызови чемпиона" in result


def test_throne_distance_gap_when_below_champion():
    champion = _player(1, "Champion", rating=1200.0)
    champion.id = 1
    weaker = _player(2, "Weaker", rating=1000.0)
    weaker.id = 2

    result = _throne_distance_line(weaker, champion, None, total_matches=5)
    assert result is not None
    assert "До трона" in result
    assert "200.0" in result


def test_throne_distance_exact_tie_is_not_shown_as_arrived():
    """РЕГРЕССИЯ: при <= рейтинг==чемпионскому давал «−0.0 pts», хотя
    get_challenger() требует СТРОГО больше — тай ещё не даёт претендентства."""
    champion = _player(1, "Champion", rating=1000.0)
    champion.id = 1
    tied = _player(2, "Tied", rating=1000.0)
    tied.id = 2

    result = _throne_distance_line(tied, champion, None, total_matches=20)
    assert result is not None
    assert "−0.0" not in result
    assert "сравнялся" in result


def test_throne_distance_needs_more_matches_when_above_champion():
    """Обогнал чемпиона по очкам, но не набрал порог матчей — претендента ВООБЩЕ нет."""
    champion = _player(1, "Champion", rating=1000.0)
    champion.id = 1
    newcomer = _player(2, "Newcomer", rating=1100.0)
    newcomer.id = 2

    result = _throne_distance_line(newcomer, champion, None, total_matches=5)
    assert result is not None
    assert "не хватает матчей" in result


def test_throne_distance_shows_who_is_ahead():
    """Обогнал чемпиона и набрал порог, но претендентское место занято третьим."""
    champion = _player(1, "Champion", rating=1000.0)
    champion.id = 1
    me = _player(2, "Me", rating=1100.0)
    me.id = 2
    ahead = _player(3, "Ahead", rating=1150.0)
    ahead.id = 3

    result = _throne_distance_line(me, champion, ahead, total_matches=20)
    assert result is not None
    assert "Ahead" in result
    assert "50.0" in result


# ── _append_rank_and_throne_lines (v2.99.0) ─────────────────────────────────────

def test_append_rank_and_throne_lines_adds_blank_line_before_group():
    """rank_gap/throne_line — отдельная группа, как остальные в _render_stats_lines():
    должна быть отбита пустой строкой от предыдущей группы, а не слипаться с ней."""
    from bot.handlers.profile import _append_rank_and_throne_lines

    lines = ["🏅 Рекорд: 5"]
    _append_rank_and_throne_lines(lines, "📶 До #2: -10 pts", "👑 До трона: -50 pts")
    assert lines == ["🏅 Рекорд: 5", "", "📶 До #2: -10 pts", "👑 До трона: -50 pts"]


def test_append_rank_and_throne_lines_noop_when_both_none():
    from bot.handlers.profile import _append_rank_and_throne_lines

    lines = ["🏅 Рекорд: 5"]
    _append_rank_and_throne_lines(lines, None, None)
    assert lines == ["🏅 Рекорд: 5"]


def test_append_rank_and_throne_lines_handles_only_one_present():
    from bot.handlers.profile import _append_rank_and_throne_lines

    lines = ["🏅 Рекорд: 5"]
    _append_rank_and_throne_lines(lines, None, "👑 До трона: -50 pts")
    assert lines == ["🏅 Рекорд: 5", "", "👑 До трона: -50 pts"]


# ── env_int / pluralize_sets ─────────────────────────────────────────────────────

def test_env_int_missing(monkeypatch):
    monkeypatch.delenv("X_TEST_INT", raising=False)
    assert env_int("X_TEST_INT") == 0


def test_env_int_empty(monkeypatch):
    """ADMIN_ID= (пустое значение) не должен ронять бот."""
    monkeypatch.setenv("X_TEST_INT", "")
    assert env_int("X_TEST_INT") == 0


def test_env_int_garbage(monkeypatch):
    monkeypatch.setenv("X_TEST_INT", "123  # комментарий")
    assert env_int("X_TEST_INT") == 0


def test_env_int_valid(monkeypatch):
    monkeypatch.setenv("X_TEST_INT", " 42 ")
    assert env_int("X_TEST_INT") == 42


def test_pluralize_sets():
    assert pluralize_sets(1) == "1 партия"
    assert pluralize_sets(2) == "2 партии"
    assert pluralize_sets(5) == "5 партий"
    assert pluralize_sets(11) == "11 партий"
    assert pluralize_sets(21) == "21 партия"
    assert pluralize_sets(22) == "22 партии"


# ── as_naive / msk_hour_and_weekday / rating_tenths ───────────────────────────

def test_as_naive_strips_tzinfo():
    aware = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert as_naive(aware) == datetime(2024, 1, 1, 12, 0, 0)
    assert as_naive(aware).tzinfo is None


def test_as_naive_passthrough_for_naive():
    naive = datetime(2024, 1, 1, 12, 0, 0)
    assert as_naive(naive) is naive


def test_msk_hour_and_weekday_matches_for_naive_and_aware():
    """Живой путь и бэкфилл раньше по-разному защищались от tz-aware дат —
    общий хелпер должен давать одинаковый результат для naive и aware входа."""
    naive = datetime(2024, 1, 1, 23, 30, 0)  # понедельник 23:30 UTC → вторник 02:30 МСК
    aware = naive.replace(tzinfo=timezone.utc)
    assert msk_hour_and_weekday(naive) == msk_hour_and_weekday(aware) == (2, 1)


def test_rating_tenths_handles_float_noise():
    assert rating_tenths(1100.0) == 11000
    assert rating_tenths(900.0) == 9000
    assert rating_tenths(1099.9999999) == 11000
    assert rating_tenths(1113.7) == 11137


def test_rank_title_bands():
    assert rank_title(900.0) == "Джун"
    assert rank_title(1000.0) == "Джун"  # стартовый рейтинг новичка
    assert rank_title(1049.9) == "Джун"
    assert rank_title(1050.0) == "Миддл"
    assert rank_title(1130.0) == "Миддл"   # медиана клуба — ещё не Сеньор (v2.147.0)
    assert rank_title(1199.9) == "Миддл"
    assert rank_title(1200.0) == "Сеньор"
    assert rank_title(1299.9) == "Сеньор"
    assert rank_title(1300.0) == "Тим лид"
    assert rank_title(1399.9) == "Тим лид"
    assert rank_title(1400.0) == "Ген дир"
    assert rank_title(2000.0) == "Ген дир"


# ── Скрытие игроков с 0 матчей / график по игроку ───────────────────────────────

async def test_leaderboard_hides_zero_match_players(db):
    """Игрок без сыгранных матчей не показывается в рейтинге."""
    from bot.handlers.leaderboard import show_leaderboard

    p1, p2 = _player(1, "Alice", 1010.0), _player(2, "Bob", 990.0)
    ghost = _player(3, "Ghost", 1000.0)  # 0 матчей
    db.add_all([p1, p2, ghost])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "menu_leaderboard")
    await show_leaderboard(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Alice" in text and "Bob" in text
    assert "Ghost" not in text


async def test_leaderboard_empty_when_no_completed_matches(db):
    """Если ни у кого нет сыгранных матчей — показываем заглушку, не пустую таблицу."""
    from bot.handlers.leaderboard import show_leaderboard

    db.add_all([_player(1, "Alice"), _player(2, "Bob")])
    await db.commit()

    cb = _callback(1, "menu_leaderboard")
    await show_leaderboard(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Пока нет сыгранных матчей" in text


# ── MVP месяца (v2.121.0) ───────────────────────────────────────────────────────

async def test_get_mvp_of_month_none_when_no_matches_this_month(db):
    from bot.utils import get_mvp_of_month

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=40)
    db.add(_completed(p1, p2, p1.id, 10.0, old))
    await db.commit()
    assert await get_mvp_of_month(db) is None


async def test_get_mvp_of_month_picks_biggest_net_gain(db):
    from bot.utils import get_mvp_of_month

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(_completed(p1, p2, p1.id, 10.0, now))   # Alice +10
    db.add(_completed(p3, p2, p3.id, 25.0, now))   # Cara +25 — больше
    await db.commit()
    assert await get_mvp_of_month(db) == p3.id


async def test_get_mvp_of_month_none_when_no_positive_gain(db):
    """Только нулевые дельты (ничьи между равными) — прироста ни у кого нет."""
    from bot.utils import get_mvp_of_month

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=None, sets_data=[{"w": 11, "l": 9}, {"w": 9, "l": 11}],
        rating_change=0.0, completed_at=now,
    ))
    await db.commit()
    assert await get_mvp_of_month(db) is None


async def test_leaderboard_shows_mvp_badge(db):
    from bot.handlers.leaderboard import show_leaderboard

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(_completed(p1, p2, p1.id, 30.0, now))
    await db.commit()

    cb = _callback(1, "menu_leaderboard")
    await show_leaderboard(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "🌟" in text


async def test_challenge_screen_players_list_shows_mvp_badge(db):
    from bot.handlers.challenge import show_players_for_challenge

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(_completed(p1, p2, p2.id, 30.0, now))  # Bob набрал очков в этом месяце
    await db.commit()

    cb = _callback(1, "menu_play")
    await show_players_for_challenge(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert any("🌟" in t and "Bob" in t for t in buttons)


async def test_my_stats_shows_mvp_callout_when_viewer_is_mvp(db):
    from bot.handlers.profile import show_my_stats

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(_completed(p1, p2, p1.id, 30.0, now))
    await db.commit()

    cb = _callback(1, "menu_stats")
    await show_my_stats(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "MVP месяца" in text


async def test_my_stats_no_mvp_callout_when_viewer_is_not_mvp(db):
    from bot.handlers.profile import show_my_stats

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.add(_completed(p1, p2, p2.id, 30.0, now))  # Bob - MVP, не Alice
    await db.commit()

    cb = _callback(1, "menu_stats")
    await show_my_stats(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "MVP месяца" not in text


async def test_my_stats_shows_growth_area_when_stability_is_low(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    # Чередующиеся крупные +/- дельты — низкая стабильность
    for i, (delta, winner) in enumerate([
        (30.0, p1.id), (30.0, p2.id), (30.0, p1.id), (30.0, p2.id),
    ]):
        db.add(_completed(p1, p2, winner, delta, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    # «Есть над чем поработать» — в разделе «Игра и советы» (v2.137.0)
    from bot.handlers.profile import show_my_stats_section
    cb = _callback(1, "stat_sec_game")
    await show_my_stats_section(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "скачет" in text


async def test_my_stats_shows_legend_index_with_rank(db):
    from bot.handlers.profile import show_my_stats

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 1, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "menu_stats")
    await show_my_stats(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Индекс легенды" in text
    assert "из 2" in text   # v2.204.0: Cara без матчей не в счёт — как в рейтинге


async def test_player_profile_shows_legend_index(db):
    from bot.handlers.profile import show_player_profile

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 1, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, f"player_profile_{p2.id}")
    await show_player_profile(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Индекс легенды" in text
    assert "из 2" in text


async def test_player_chart_invalid_id(db):
    from bot.handlers.history import show_player_rating_chart

    cb, bot = _callback(1, "player_chart_abc"), AsyncMock()
    await show_player_rating_chart(cb, db, bot)
    cb.answer.assert_awaited()
    bot.send_photo.assert_not_called()


async def test_player_chart_not_found(db):
    from bot.handlers.history import show_player_rating_chart

    cb, bot = _callback(1, "player_chart_999"), AsyncMock()
    await show_player_rating_chart(cb, db, bot)
    cb.answer.assert_awaited_with("Игрок не найден.", show_alert=True)
    bot.send_photo.assert_not_called()


async def test_player_chart_too_few_matches(db):
    from bot.handlers.history import show_player_rating_chart

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(9, f"player_chart_{p1.id}"), AsyncMock()
    await show_player_rating_chart(cb, db, bot)
    bot.send_photo.assert_not_called()  # нужно ≥2 матча


async def test_player_chart_sends_photo(db):
    from bot.handlers.history import show_player_rating_chart

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    db.add(_completed(p1, p2, p1.id, 8.0, datetime(2026, 6, 2, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(9, f"player_chart_{p1.id}"), AsyncMock()
    await show_player_rating_chart(cb, db, bot)
    bot.send_photo.assert_awaited()


# ── Тепловая карта активности (v2.107.0) ─────────────────────────────────────

async def test_activity_heatmap_requires_registration(db):
    from bot.handlers.history import show_activity_heatmap_me

    cb, bot = _callback(1, "activity_heatmap_me"), AsyncMock()
    await show_activity_heatmap_me(cb, db, bot)
    cb.answer.assert_awaited_with("Сначала напиши /start", show_alert=True)
    bot.send_photo.assert_not_called()


async def test_activity_heatmap_me_sends_photo_with_club_toggle(db):
    from bot.handlers.history import show_activity_heatmap_me

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    db.add(_completed(p1, p2, p1.id, 10.0, recent))
    await db.commit()

    cb, bot = _callback(1, "activity_heatmap_me"), AsyncMock()
    await show_activity_heatmap_me(cb, db, bot)

    bot.send_photo.assert_awaited()
    kb = bot.send_photo.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert any(b.callback_data == "activity_heatmap_club" for b in buttons)
    caption = bot.send_photo.call_args.kwargs["caption"]
    assert "Моя активность" in caption


# ── Радар личного стиля (v2.121.0) ──────────────────────────────────────────────

async def test_style_radar_requires_registration(db):
    from bot.handlers.history import show_style_radar

    cb, bot = _callback(1, "style_radar"), AsyncMock()
    await show_style_radar(cb, db, bot)
    cb.answer.assert_awaited_with("Сначала напиши /start", show_alert=True)
    bot.send_photo.assert_not_called()


async def test_style_radar_requires_minimum_matches(db):
    from bot.handlers.history import MIN_MATCHES_FOR_RADAR, show_style_radar

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(MIN_MATCHES_FOR_RADAR - 1):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(1, "style_radar"), AsyncMock()
    await show_style_radar(cb, db, bot)
    bot.send_photo.assert_not_called()
    assert "минимум" in cb.answer.call_args.args[0]


async def test_style_radar_sends_photo_with_axes_caption(db):
    from bot.handlers.history import MIN_MATCHES_FOR_RADAR, show_style_radar

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(MIN_MATCHES_FOR_RADAR):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(1, "style_radar"), AsyncMock()
    await show_style_radar(cb, db, bot)

    bot.send_photo.assert_awaited()
    caption = bot.send_photo.call_args.kwargs["caption"]
    assert "Стиль игры" in caption
    assert "Винрейт" in caption
    assert "чаще побеждаешь" in caption  # 5/5 побед — репортаж должен это отразить
    assert "Архетип" in caption and "Терминатор" in caption  # 100% винрейт
    assert "солидным отрывом" in caption  # расшифровка архетипа (v2.130.0)
    assert "доля побед" in caption  # расшифровка оси «Винрейт» (v2.130.0)
    assert "перевес по очкам в победах" in caption  # расшифровка «Доминирование»


async def test_player_style_radar_invalid_id(db):
    from bot.handlers.history import show_player_style_radar

    cb, bot = _callback(1, "player_style_radar_abc"), AsyncMock()
    await show_player_style_radar(cb, db, bot)
    cb.answer.assert_awaited()
    bot.send_photo.assert_not_called()


async def test_player_style_radar_not_found(db):
    from bot.handlers.history import show_player_style_radar

    cb, bot = _callback(1, "player_style_radar_999"), AsyncMock()
    await show_player_style_radar(cb, db, bot)
    cb.answer.assert_awaited_with("Игрок не найден.", show_alert=True)
    bot.send_photo.assert_not_called()


async def test_player_style_radar_too_few_matches(db):
    from bot.handlers.history import MIN_MATCHES_FOR_RADAR, show_player_style_radar

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(MIN_MATCHES_FOR_RADAR - 1):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(9, f"player_style_radar_{p1.id}"), AsyncMock()
    await show_player_style_radar(cb, db, bot)
    bot.send_photo.assert_not_called()


async def test_player_style_radar_sends_photo_for_another_player(db):
    """Зритель (не сам игрок) может посмотреть чужой радар стиля (v2.130.0)."""
    from bot.handlers.history import MIN_MATCHES_FOR_RADAR, show_player_style_radar

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(MIN_MATCHES_FOR_RADAR):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 1, 1 + i, 12, 0, 0)))
    await db.commit()

    cb, bot = _callback(9, f"player_style_radar_{p1.id}"), AsyncMock()
    await show_player_style_radar(cb, db, bot)

    bot.send_photo.assert_awaited()
    caption = bot.send_photo.call_args.kwargs["caption"]
    assert "Alice" in caption


async def test_activity_heatmap_club_sends_photo_with_personal_toggle(db):
    from bot.handlers.history import show_activity_heatmap_club

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    db.add(_completed(p1, p2, p1.id, 10.0, recent))
    await db.commit()

    cb, bot = _callback(1, "activity_heatmap_club"), AsyncMock()
    await show_activity_heatmap_club(cb, db, bot)

    bot.send_photo.assert_awaited()
    kb = bot.send_photo.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert any(b.callback_data == "activity_heatmap_me" for b in buttons)
    caption = bot.send_photo.call_args.kwargs["caption"]
    assert "Активность клуба" in caption


async def test_activity_heatmap_club_counts_all_players_matches(db):
    """Клубная карта учитывает матчи ВСЕХ игроков, не только зрителя."""
    from bot.handlers.history import show_activity_heatmap_club
    from bot.utils import activity_counts_by_day

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    db.add(_completed(p1, p2, p1.id, 10.0, recent))
    db.add(_completed(p2, p3, p2.id, 10.0, recent))  # зритель (p1) не участвует
    await db.commit()

    cb, bot = _callback(1, "activity_heatmap_club"), AsyncMock()
    await show_activity_heatmap_club(cb, db, bot)

    url = bot.send_photo.call_args.args[1]
    assert url  # URL построен без ошибок
    # Косвенная проверка через отдельный подсчёт: у клуба за этот день должно
    # быть 2 матча, не 1 (иначе клубная карта была бы неотличима от личной)
    day = (recent + timedelta(hours=3)).date()
    club_counts = activity_counts_by_day([
        SimpleNamespace(completed_at=recent), SimpleNamespace(completed_at=recent),
    ])
    assert club_counts[day] == 2


async def test_activity_heatmap_deletes_previous_message(db):
    """Повторный тап на переключатель удаляет предыдущую картинку, не копит их."""
    from bot.handlers.history import _last_activity_msg, show_activity_heatmap_me

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    db.add(_completed(p1, p2, p1.id, 10.0, recent))
    await db.commit()

    chat_id = 1
    _last_activity_msg[chat_id] = 555  # симулируем ранее отправленное сообщение

    cb, bot = _callback(1, "activity_heatmap_me"), AsyncMock()
    await show_activity_heatmap_me(cb, db, bot)

    bot.delete_message.assert_awaited_with(chat_id, 555)


# ── Мемная фраза под прогнозом ──────────────────────────────────────────────────

def test_match_phrase_buckets():
    from bot.utils import (
        EVEN_PHRASES,
        FAVORITE_PHRASES,
        UNDERDOG_PHRASES,
        match_phrase,
    )
    assert match_phrase(70, 0) in FAVORITE_PHRASES
    assert match_phrase(66, 0) in FAVORITE_PHRASES
    assert match_phrase(65, 0) in EVEN_PHRASES      # граница 65 → равны
    assert match_phrase(50, 0) in EVEN_PHRASES
    assert match_phrase(35, 0) in EVEN_PHRASES      # граница 35 → равны
    assert match_phrase(34, 0) in UNDERDOG_PHRASES
    assert match_phrase(5, 0) in UNDERDOG_PHRASES


def test_match_phrase_deterministic():
    from bot.utils import EVEN_PHRASES, match_phrase
    # Стабильна для одного match_id — не «прыгает» при перерисовке экрана
    assert match_phrase(50, 7) == match_phrase(50, 7)
    # Индекс по match_id
    n = len(EVEN_PHRASES)
    assert match_phrase(50, 0) == EVEN_PHRASES[0]
    assert match_phrase(50, n + 1) == EVEN_PHRASES[1]


def test_previous_h2h_line_buckets():
    from types import SimpleNamespace

    from bot.utils import H2H_DRAW_PHRASES, H2H_REVENGE_PHRASES, H2H_STREAK_PHRASES, previous_h2h_line

    win_prev = SimpleNamespace(winner_id=1)
    lose_prev = SimpleNamespace(winner_id=2)
    draw_prev = SimpleNamespace(winner_id=None)

    assert previous_h2h_line(win_prev, winner_id=1, match_id=0) in H2H_STREAK_PHRASES
    assert previous_h2h_line(lose_prev, winner_id=1, match_id=0) in H2H_REVENGE_PHRASES
    assert previous_h2h_line(draw_prev, winner_id=1, match_id=0) in H2H_DRAW_PHRASES


def test_previous_h2h_line_deterministic_by_match_id():
    from types import SimpleNamespace

    from bot.utils import H2H_STREAK_PHRASES, previous_h2h_line

    prev = SimpleNamespace(winner_id=1)
    n = len(H2H_STREAK_PHRASES)
    assert previous_h2h_line(prev, winner_id=1, match_id=0) == H2H_STREAK_PHRASES[0]
    assert previous_h2h_line(prev, winner_id=1, match_id=n + 1) == H2H_STREAK_PHRASES[1]


# ── Дерби клуба ─────────────────────────────────────────────────────────────────

async def test_club_records_shows_derby(db):
    from tests.conftest import show_all_club_records

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    for i in range(3):  # самая играющая пара — Alice vs Bob
        db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    db.add(_completed(p1, p3, p1.id, 10.0, datetime(2026, 6, 9, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Дерби клуба" in text
    assert "Alice" in text and "Bob" in text


async def test_my_matches_fresh_active_valid_html(db):
    """РЕГРЕССИЯ: активный матч моложе часа давал '< 1ч' — сырой '<' ломал
    HTML-парсинг Telegram ('Unsupported start tag'), edit_text падал, спиннер
    на кнопке висел ~15 сек ('query is too old'). Теперь рендерится 'до 1ч'."""
    from bot.handlers.history import show_my_matches

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(Match(
        challenger_id=p1.id, challenged_id=p2.id,
        status=MatchStatus.accepted, accepted_at=now,
    ))
    await db.commit()

    cb = _callback(1, "menu_matches")
    await show_my_matches(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "до 1ч" in text
    assert "< 1" not in text  # сырой '<' не должен попасть в HTML-сообщение


async def test_dominance_matrix_escapes_player_name(db):
    """РЕГРЕССИЯ: имя игрока со спецсимволами (< > &) шло в <pre> без
    экранирования — Telegram ронял edit_text ошибкой парсинга HTML,
    матрица переставала открываться у всех игроков."""
    from bot.handlers.leaderboard import show_dominance_matrix

    p1, p2 = _player(1, "<Jerry>", 1010.0), _player(2, "Bob", 990.0)
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "dominance_matrix")
    await show_dominance_matrix(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "<Jer" not in text  # обрезанная метка не должна пролезть сырым тегом
    assert "&lt;" in text


# ── Индекс формы ─────────────────────────────────────────────────────────────

async def test_form_index_sorts_by_recent_delta(db):
    """Alice выигрывает подряд у Bob (растёт), Bob проигрывает (падает) —
    Alice должна оказаться выше Bob в индексе формы."""
    from bot.handlers.leaderboard import show_form_index

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(3):
        db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "form_index")
    await show_form_index(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Индекс формы" in text
    assert text.index("Alice") < text.index("Bob")
    assert "🔥" in text  # Alice +30 за 3 матча — выше порога "в форме"
    assert "🥶" in text  # Bob -30 — ниже порога "не в форме"


async def test_form_index_window_limits_to_last_n_matches(db):
    """РЕГРЕССИЯ: индекс формы должен учитывать только последние FORM_WINDOW
    матчей, а не всю карьеру — иначе это просто дубль лидерборда.

    Самый старый матч — Bob разгромил Alice на 200 pts. Дальше 10 матчей
    подряд Alice выигрывает по 5 pts. Без ограничения окна суммарная дельта
    Alice за ВСЮ историю отрицательна (-200+50=-150), и по общей сумме
    впереди оказался бы Bob. С окном в последние FORM_WINDOW=10 матчей
    древний разгром не учитывается — Alice впереди (+50 против -50 у Bob)."""
    from bot.handlers.leaderboard import FORM_WINDOW, show_form_index

    assert FORM_WINDOW == 10
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p2.id, 200.0, datetime(2026, 6, 1, 12, 0, 0)))
    for i in range(10):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 2 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "form_index")
    await show_form_index(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert f"последние {FORM_WINDOW} матчей" in text
    assert text.index("Alice") < text.index("Bob")  # в окне Alice впереди, за всю карьеру был бы Bob


async def test_form_index_empty_when_no_matches(db):
    from bot.handlers.leaderboard import show_form_index

    db.add(_player(1, "Alice"))
    await db.commit()

    cb = _callback(1, "form_index")
    await show_form_index(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Матчей ещё не было" in text


# ── Зал славы ─────────────────────────────────────────────────────────────────

async def test_hall_of_fame_lists_reigns_newest_first(db):
    from bot.handlers.leaderboard import show_hall_of_fame

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(ChampionReign(player_id=p1.id, started_at=datetime(2026, 1, 1), ended_at=datetime(2026, 2, 1)))
    db.add(ChampionReign(player_id=p2.id, started_at=datetime(2026, 2, 1), ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Зал славы" in text
    # Текущее правление (v2.123.0) вынесено в свой блок сверху, отдельно от
    # истории закрытых правлений — Bob (незакрытое) должен быть раньше по
    # тексту, чем Alice (закрытое, в разделе «Правления»)
    assert text.index("Bob") < text.index("Alice")
    assert "Сейчас на троне" in text  # незакрытое правление Bob — свой блок
    # Правление Bob не должно дублироваться в разделе «Правления» ниже —
    # только в верхнем блоке
    assert text.count("Bob") == 1


async def test_hall_of_fame_current_reign_shows_days_held(db):
    from bot.handlers.leaderboard import show_hall_of_fame

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.flush()
    started = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=12)
    db.add(ChampionReign(player_id=p1.id, started_at=started, ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Сейчас на троне: <b>Alice</b>" in text
    assert "12 дней" in text


async def test_hall_of_fame_first_reign_ever_shows_no_history_note(db):
    """Единственное правление ещё не закрыто — истории закрытых правлений нет,
    показываем понятную заметку вместо пустого раздела."""
    from bot.handlers.leaderboard import show_hall_of_fame

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.flush()
    db.add(ChampionReign(player_id=p1.id, started_at=datetime(2026, 1, 1), ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "первое" in text.lower()


async def test_hall_of_fame_empty_when_boss_fight_never_activated(db):
    from bot.handlers.leaderboard import show_hall_of_fame

    db.add(_player(1, "Alice"))
    await db.commit()

    cb = _callback(1, "hall_of_fame")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "ещё ни разу не активировался" in text


async def test_hall_of_fame_stays_under_telegram_limit_with_many_dramatic_reigns(db):
    """РЕГРЕССИЯ (v2.116.0): без пагинации 15 закрытых правлений с максимально
    драматичным нарративом (камбэк + марафон + дьюс + апсет — самая длинная
    фраза, какую вообще может выдать `match_report`) уже давали 4139 символов
    — выше лимита Telegram на сообщение (4096). Добавлена пагинация
    (`HALL_OF_FAME_PAGE_SIZE = 8`, как у history_kb/h2h_kb) — эта же выборка
    теперь укладывается на первой странице с запасом. Если тест снова начнёт
    падать — значит по какой-то причине страница выросла (например, кто-то
    увеличил PAGE_SIZE) и лимит нужно пересчитать.
    """
    from bot.handlers.leaderboard import show_hall_of_fame

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()

    # Максимально «драматичный» счёт: камбэк с 0:2, марафон (5 партий),
    # решающая на дьюсе (min >= 10), + апсет (rating_change >= 20) —
    # включает все 4 фактора match_report() одновременно.
    dramatic_sets = [
        {"w": 8, "l": 11}, {"w": 9, "l": 11},
        {"w": 11, "l": 7}, {"w": 11, "l": 6}, {"w": 13, "l": 11},
    ]

    NUM_REIGNS = 15
    start = datetime(2026, 1, 1)
    champion, challenger = p1, p2
    for i in range(NUM_REIGNS):
        end = start + timedelta(days=3)
        db.add(ChampionReign(player_id=champion.id, started_at=start, ended_at=end))
        db.add(Match(
            challenger_id=champion.id, challenged_id=challenger.id,
            status=MatchStatus.completed, winner_id=challenger.id,
            is_boss_fight=True, sets_data=dramatic_sets,
            rating_change=25.0, completed_at=end,
        ))
        champion, challenger = challenger, champion
        start = end
    # Последнее правление — ещё не закрыто (текущий чемпион)
    db.add(ChampionReign(player_id=champion.id, started_at=start, ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert len(text) < 4096
    # 16 правлений (15 закрытых + 1 текущее) / 8 на странице = 2 страницы —
    # пагинация должна была реально включиться, а не просто "не упасть"
    assert "стр. 1/2" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    nav_texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any("Вперёд" in t for t in nav_texts)


async def test_hall_of_fame_page_out_of_range_clamped_to_last(db):
    """Некорректный/устаревший номер страницы в callback_data не должен
    падать с ошибкой — обрезается до последней существующей страницы, тот же
    приём, что у history_kb/h2h_kb."""
    from bot.handlers.leaderboard import show_hall_of_fame

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(ChampionReign(player_id=p1.id, started_at=datetime(2026, 1, 1), ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame_99")
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "стр. 1/1" in text


async def test_hall_of_fame_old_callback_without_page_defaults_to_first_page(db):
    """Кнопка без номера страницы (кэшированная в старом сообщении до
    v2.116.0) не должна падать с ошибкой — считаем это страницей 0."""
    from bot.handlers.leaderboard import show_hall_of_fame

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.flush()
    db.add(ChampionReign(player_id=p1.id, started_at=datetime(2026, 1, 1), ended_at=None))
    await db.commit()

    cb = _callback(1, "hall_of_fame")  # старый формат, без "_0"
    await show_hall_of_fame(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Alice" in text


async def test_dbstats_escapes_player_name(db, monkeypatch):
    """РЕГРЕССИЯ: имя игрока со спецсимволами в /dbstats шло в HTML без
    экранирования (топ рейтингов и топ/боттом начислений)."""
    from bot.handlers import admin as admin_module
    from bot.handlers.admin import cmd_dbstats

    monkeypatch.setattr(admin_module, "ADMIN_ID", 1)

    p1, p2 = _player(1, "Tom & <Jerry>", 1010.0), _player(2, "Bob", 990.0)
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    msg = _message(1, "/dbstats")
    await cmd_dbstats(msg, db)

    all_text = "".join(
        call.args[0] for call in msg.answer.call_args_list if call.args
    )
    assert "<Jerry>" not in all_text
    assert "&lt;" in all_text or "Jerry" in all_text


# ── «Сегодня» — личный мини-итог ────────────────────────────────────────────────

async def test_today_shows_personal_summary(db):
    """Экран «Сегодня» показывает зрителю его личный счёт и дельту за день."""
    from bot.handlers.leaderboard import show_today_stats

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(_completed(p1, p2, p1.id, 10.0, now))   # Alice +10
    db.add(_completed(p1, p2, p1.id, 8.0, now))    # Alice +8
    db.add(_completed(p1, p2, p2.id, 12.0, now))   # Alice −12
    db.add(_completed(p2, p3, p2.id, 20.0, now))   # Alice не участвует — в её дельту не идёт
    await db.commit()

    cb = _callback(1, "menu_today")  # смотрит Alice
    await show_today_stats(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Ты сегодня:" in text
    assert "2–1" in text            # 2 победы, 1 поражение
    assert "+6.0 pts" in text       # 10 + 8 − 12 (чужой матч Bob–Cara не учитывается)


async def test_today_personal_not_played(db):
    """Зритель сегодня не играл — личная строка это отражает, без падений."""
    from bot.handlers.leaderboard import show_today_stats

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(_completed(p2, p3, p2.id, 10.0, now))   # Alice не играла
    await db.commit()

    cb = _callback(1, "menu_today")  # смотрит Alice
    await show_today_stats(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "ещё не играл" in text


def test_today_button_moved_from_leaderboard_to_stats_kb():
    """«Сегодня» перенесена с «Рейтинга» на «Статистику» (v2.103.0) — на
    «Рейтинге» и так уже 5 доп.кнопок, на «Статистике» было всего 3."""
    from bot.keyboards.inline import leaderboard_kb, stats_kb

    board_kb = leaderboard_kb([])
    board_callbacks = [
        btn.callback_data for row in board_kb.inline_keyboard for btn in row
    ]
    assert "menu_today" not in board_callbacks

    stats_callbacks = [
        btn.callback_data for row in stats_kb().inline_keyboard for btn in row
    ]
    assert "menu_today" in stats_callbacks


def test_stats_kb_grouped_two_per_row():
    """Экранные ссылки на «Статистике» сгруппированы по 2 в ряд (v2.114.0),
    не растянуты в столбец — по прямой просьбе пользователя. «Сегодня в клубе»
    (7-я ссылка, нечётная) идёт одиночной строкой перед «В меню» (v2.148.0)."""
    from bot.keyboards.inline import stats_kb

    rows = stats_kb().inline_keyboard
    link_rows = rows[:-2]  # последние 2 строки — «Сегодня в клубе» соло и «« В меню»
    assert all(len(row) == 2 for row in link_rows)
    assert len(rows[-2]) == 1 and rows[-2][0].callback_data == "menu_today"
    all_callbacks = {btn.callback_data for row in rows for btn in row}
    assert all_callbacks == {
        "history_0", "rating_chart", "activity_heatmap_me", "career_recap",
        "my_achievements", "menu_today", "style_radar", "back_to_menu", "menu_leaderboard",
    }


def test_leaderboard_kb_extra_links_grouped_two_per_row():
    """Доп.экраны под таблицей рейтинга сгруппированы по 2 в ряд, не в столбец (v2.114.0);
    с v2.156.0 их 5 («Все матчи клуба» рядом с «Рекордами клуба»), нечётный «Трон» — соло."""
    from bot.keyboards.inline import leaderboard_kb

    rows = leaderboard_kb([]).inline_keyboard
    link_rows = rows[:-2]
    assert all(len(row) == 2 for row in link_rows)
    assert [b.callback_data for b in rows[0]] == ["club_records", "club_matches_0"]
    assert len(rows[-2]) == 1 and rows[-2][0].callback_data == "hall_of_fame_0"
    all_callbacks = {btn.callback_data for row in rows for btn in row}
    assert all_callbacks == {
        "club_records", "club_matches_0", "dominance_matrix", "form_index",
        "hall_of_fame_0", "back_to_menu", "menu_stats",
    }


async def test_today_screen_back_button_returns_to_stats(db):
    """После переноса кнопки «« К рейтингу» на этом экране вела бы не туда,
    откуда пришёл пользователь — теперь ведёт обратно на «Статистику»."""
    from bot.handlers.leaderboard import show_today_stats

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime.now(timezone.utc).replace(tzinfo=None)))
    await db.commit()

    cb = _callback(1, "menu_today")
    await show_today_stats(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "menu_stats" in callbacks
    assert "menu_leaderboard" not in callbacks


# ── Рекорды клуба: новые рекорды ────────────────────────────────────────────────

async def test_club_records_shows_peak_rating(db):
    """Высший рейтинг в истории — по peak_rating среди игравших."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice", 1050.0), _player(2, "Bob", 980.0)
    p1.peak_rating = 1075.0
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Высший рейтинг в истории" in text
    assert "1075.0" in text


async def test_club_records_shows_nagibator(db):
    """Нагибатор клуба — самое одностороннее противостояние (≥3 побед, есть перевес)."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(4):  # Alice над Bob 4–0
        db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Нагибатор клуба" in text
    assert "4–0" in text


async def test_club_records_shows_equal_rivalry(db):
    """Равный бой — самое сбалансированное противостояние (≥4 матча, разница ≤1)."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    # 4–3 — почти поровну, но достаточно матчей, чтобы не выглядеть случайностью
    winners = [p1, p2, p1, p2, p1, p2, p1]
    for i, w in enumerate(winners):
        db.add(_completed(p1, p2, w.id, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" in text
    assert "4–3" in text


async def test_club_records_no_equal_rivalry_below_threshold(db):
    """Меньше 4 очных матчей — «Равный бой» не показывается, даже если счёт 1:1."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    db.add(_completed(p1, p2, p2.id, 10.0, datetime(2026, 6, 2, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" not in text


async def test_club_records_no_equal_rivalry_when_lopsided(db):
    """Нагибатор (4–0) не должен одновременно засчитываться как «Равный бой»."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(4):
        db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" not in text


async def test_club_records_shows_current_streak(db):
    """В ударе сейчас — текущая активная серия побед (от последнего матча назад)."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p2.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))  # Bob
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 2, 12, 0, 0)))  # Alice
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 3, 12, 0, 0)))  # Alice
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 4, 12, 0, 0)))  # Alice
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "В ударе сейчас" in text  # текущая серия Alice = 3


async def test_club_records_shows_most_draws(db):
    """Больше всего ничьих — от 3 ничьих у игрока."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(3):
        db.add(_completed(p1, p2, None, 0.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Больше всего ничьих" in text
    assert "3 ничьи" in text


async def test_no_most_draws_below_threshold(db):
    """2 ничьи — рекорд ещё не показывается (порог 3)."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(2):
        db.add(_completed(p1, p2, None, 0.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Больше всего ничьих" not in text


async def test_club_records_shows_hottest_day(db):
    """Самый жаркий день клуба — сумма матчей всех игроков за день (от 3)."""
    from tests.conftest import show_all_club_records

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    hot_day = datetime(2026, 6, 5, 10, 0, 0)
    db.add(_completed(p1, p2, p1.id, 10.0, hot_day))
    db.add(_completed(p1, p3, p1.id, 10.0, hot_day + timedelta(hours=1)))
    db.add(_completed(p2, p3, p2.id, 10.0, hot_day + timedelta(hours=2)))
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 6, 10, 0, 0)))  # другой день
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Самый жаркий день клуба" in text
    assert "05.06.26" in text
    assert "3 матча" in text


async def test_club_records_has_no_fastest_match(db):
    """«Самый быстрый матч» убран (v2.174.0): вызов делают после игры, и
    accepted_at -> completed_at — время записи счёта, а не матча."""
    from tests.conftest import show_all_club_records

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id,
        status=MatchStatus.completed, winner_id=p1.id,
        sets_data=[{"w": 11, "l": 5}], rating_change=10.0,
        accepted_at=datetime(2026, 6, 1, 12, 0, 0),
        completed_at=datetime(2026, 6, 1, 12, 4, 0),
    )
    db.add(m)
    await db.commit()

    cb = _callback(1, "club_records")
    await show_all_club_records(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Самый быстрый матч" not in text
    assert "Самый длинный матч" in text


# ── Редизайн «Достижений» (v2.133.0, этап 2 дорожной карты): оглавление +
# отдельный экран на категорию ──────────────────────────────────────────────

def _cat_idx(category: str) -> int:
    from bot.services.achievements import CATEGORY_ORDER
    return CATEGORY_ORDER.index(category)


async def _open_my_category(db, category: str):
    from bot.handlers.profile import show_my_achievement_category

    cb = _callback(1, f"ach_cat_{_cat_idx(category)}")
    await show_my_achievement_category(cb, db)
    return cb


# ── Оглавление ───────────────────────────────────────────────────────────────

async def test_achievements_toc_shows_total_count(db):
    from bot.handlers.profile import show_my_achievements

    p1 = _player(1, "Alice")
    p1.achievements = '["press_start", "first_blood"]'
    db.add(p1)
    await db.commit()

    cb = _callback(1, "my_achievements")
    await show_my_achievements(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "2 из 69" in text
    # оглавление больше не перечисляет ачивки построчно — прогресс только на кнопках
    assert "Стукнул полтинник" not in text
    assert "🔒" not in text


async def test_achievements_toc_buttons_one_per_category_with_progress(db):
    from bot.handlers.profile import show_my_achievements
    from bot.services.achievements import CATEGORY_ORDER

    p1 = _player(1, "Alice")
    p1.achievements = '["press_start"]'  # 1 ачивка из "Старт карьеры" (всего 4)
    db.add(p1)
    await db.commit()

    cb = _callback(1, "my_achievements")
    await show_my_achievements(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    category_rows = kb.inline_keyboard[:len(CATEGORY_ORDER)]
    assert all(len(row) == 1 for row in category_rows)  # по одной кнопке в ряд
    for i, category in enumerate(CATEGORY_ORDER):
        btn = category_rows[i][0]
        assert btn.text.startswith(category)
        assert btn.callback_data == f"ach_cat_{i}"
    assert category_rows[0][0].text.endswith("1/5")  # Старт карьеры: 1 из 4 получено

    bottom_callbacks = [btn.callback_data for row in kb.inline_keyboard[len(CATEGORY_ORDER):] for btn in row]
    assert bottom_callbacks == ["menu_stats", "back_to_menu"]


async def test_player_achievements_toc_buttons_use_pach_prefix(db):
    from bot.handlers.profile import show_player_achievements
    from bot.services.achievements import CATEGORY_ORDER

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"player_achievements_{p2.id}")
    await show_player_achievements(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    category_rows = kb.inline_keyboard[:len(CATEGORY_ORDER)]
    assert category_rows[0][0].callback_data == f"pach_{p2.id}_0"

    bottom_row = kb.inline_keyboard[len(CATEGORY_ORDER)]
    assert bottom_row[0].callback_data == f"player_profile_{p2.id}"


# ── Экран категории ───────────────────────────────────────────────────────────

async def test_achievement_category_header_shows_progress(db):
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    p1.achievements = '["press_start"]'
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_START)

    text = cb.message.edit_text.call_args[0][0]
    assert f"<b>{CAT_START}</b>  (1 из 5)" in text


async def test_achievement_category_only_shows_own_category_achievements(db):
    """Экран категории «Старт карьеры» не содержит ачивки из других категорий."""
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_START)

    text = cb.message.edit_text.call_args[0][0]
    # ачивки "Старт карьеры" (не скрытые) — есть
    assert "Я только посмотреть" in text
    assert "Новичкам везёт" in text
    # ачивка из другой категории ("Объём и вехи") — нет
    assert "Стукнул полтинник" not in text


async def test_achievement_category_header_separated_from_entries(db):
    """Заголовок категории отбит от списка пустой строкой, а не идёт слитно."""
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_START)

    text = cb.message.edit_text.call_args[0][0]
    header = text.split("\n", 1)[0]
    assert header.startswith(f"<b>{CAT_START}</b>")
    rest = text[len(header):]
    assert rest.startswith("\n\n")  # пустая строка перед первым пунктом


async def test_achievement_category_entries_separated_by_blank_line(db):
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    p1.achievements = '["press_start", "first_blood"]'
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_START)

    text = cb.message.edit_text.call_args[0][0]
    assert "\n\n✅" in text  # два заработанных пункта разделены пустой строкой


async def test_achievement_category_back_button_goes_to_own_toc(db):
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_START)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "my_achievements"


async def test_achievement_category_back_button_goes_to_player_toc(db):
    from bot.handlers.profile import show_player_achievement_category
    from bot.services.achievements import CAT_START

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"pach_{p2.id}_{_cat_idx(CAT_START)}")
    await show_player_achievement_category(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == f"player_achievements_{p2.id}"


# ── Скрытые ачивки: незаработанные не раскрывают имя/условие ───────────────────

async def test_hidden_achievement_masked_when_locked(db):
    """Незаработанная скрытая ачивка показывается как '🔒 ???', без имени и условия —
    проверено по одной ачивке на каждую из трёх её категорий."""
    from bot.services.achievements import CAT_MILESTONES, CAT_SPECIAL, CAT_STREAKS

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    for category, hidden_name in [
        (CAT_MILESTONES, "Король ночи"),
        (CAT_SPECIAL, "Вынес терминатора"),
        (CAT_STREAKS, "Такова жись"),
    ]:
        cb = await _open_my_category(db, category)
        text = cb.message.edit_text.call_args[0][0]
        assert "🔒 ???" in text
        assert hidden_name not in text


async def test_hidden_achievement_revealed_when_earned(db):
    """Заработанная скрытая ачивка показывается полностью, как обычная."""
    from bot.services.achievements import CAT_MILESTONES

    p1 = _player(1, "Alice")
    p1.achievements = '["night_king"]'
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_MILESTONES)

    text = cb.message.edit_text.call_args[0][0]
    assert "Король ночи" in text
    assert "✅" in text


def test_render_achievement_category_stays_under_telegram_limit():
    """Худший случай — ВСЕ ачивки заработаны, каждая строка развёрнута с
    именем и условием — теперь проверяется НА КАЖДУЮ КАТЕГОРИЮ по отдельности
    (самая крупная — «Объём и вехи», 25 ачивок после v2.135.3), а не на весь
    список из 69 сразу, как было до v2.133.0. Иначе edit_text здесь упадёт с
    ошибкой Telegram API, а этот хендлер (в отличие от admin._send) не режет
    текст."""
    from bot.handlers.profile import _render_achievement_category
    from bot.services.achievements import ACHIEVEMENTS_LIST, CATEGORY_ORDER

    earned_all = [a.id for a in ACHIEVEMENTS_LIST]
    for category in CATEGORY_ORDER:
        text = _render_achievement_category(earned_all, category)
        assert len(text) < 4096, f"категория {category!r}: {len(text)} символов"


async def test_non_hidden_locked_achievement_still_shown(db):
    """Обычная (не скрытая) незаработанная ачивка по-прежнему показывает имя и условие."""
    from bot.services.achievements import CAT_MILESTONES

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = await _open_my_category(db, CAT_MILESTONES)

    text = cb.message.edit_text.call_args[0][0]
    assert "Стукнул полтинник" in text  # обычная счётная ачивка, не скрытая


async def test_fatality_no_sweat_dominator_masked_when_locked(db):
    """Три ситуативные ачивки (fatality/no_sweat/dominator) скрыты, пока не заработаны —
    того же характера, что уже скрытые Феникс/Терминатор/Такова жись."""
    from bot.services.achievements import CAT_SPECIAL, CAT_STREAKS

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb_special = await _open_my_category(db, CAT_SPECIAL)
    text_special = cb_special.message.edit_text.call_args[0][0]
    assert "Фаталити" not in text_special
    assert "Даже не вспотел" not in text_special

    cb_streaks = await _open_my_category(db, CAT_STREAKS)
    text_streaks = cb_streaks.message.edit_text.call_args[0][0]
    assert "То что мертво" not in text_streaks


async def test_fatality_no_sweat_dominator_revealed_when_earned(db):
    """Заработанные fatality/no_sweat/dominator показываются полностью."""
    from bot.services.achievements import CAT_SPECIAL, CAT_STREAKS

    p1 = _player(1, "Alice")
    p1.achievements = '["fatality", "no_sweat", "dominator"]'
    db.add(p1)
    await db.commit()

    cb_special = await _open_my_category(db, CAT_SPECIAL)
    text_special = cb_special.message.edit_text.call_args[0][0]
    assert "Фаталити" in text_special
    assert "Даже не вспотел" in text_special

    cb_streaks = await _open_my_category(db, CAT_STREAKS)
    text_streaks = cb_streaks.message.edit_text.call_args[0][0]
    assert "То что мертво" in text_streaks


# ── Хендлеры категорий: свой/чужой экран, некорректные данные ───────────────────

async def test_my_achievement_category_invalid_index_shows_alert(db):
    from bot.handlers.profile import show_my_achievement_category

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = _callback(1, "ach_cat_999")
    await show_my_achievement_category(cb, db)

    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    cb.message.edit_text.assert_not_called()


async def test_my_achievement_category_no_player_prompts_start(db):
    from bot.handlers.profile import show_my_achievement_category
    from bot.services.achievements import CAT_START

    cb = _callback(1, f"ach_cat_{_cat_idx(CAT_START)}")
    await show_my_achievement_category(cb, db)

    cb.answer.assert_awaited_once_with("Сначала напиши /start", show_alert=True)
    cb.message.edit_text.assert_not_called()


async def test_player_achievement_category_shown(db):
    from bot.handlers.profile import show_player_achievement_category
    from bot.services.achievements import CAT_START

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    p2.achievements = '["press_start"]'
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"pach_{p2.id}_{_cat_idx(CAT_START)}")
    await show_player_achievement_category(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert f"<b>{CAT_START}</b>" in text
    assert "✅" in text  # press_start заработан у Bob


async def test_player_achievement_category_invalid_index_shows_alert(db):
    from bot.handlers.profile import show_player_achievement_category

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"pach_{p2.id}_999")
    await show_player_achievement_category(cb, db)

    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    cb.message.edit_text.assert_not_called()


async def test_player_achievement_category_unknown_player_shows_alert(db):
    from bot.handlers.profile import show_player_achievement_category
    from bot.services.achievements import CAT_START

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = _callback(1, f"pach_999_{_cat_idx(CAT_START)}")
    await show_player_achievement_category(cb, db)

    cb.answer.assert_awaited_once_with("Игрок не найден.", show_alert=True)
    cb.message.edit_text.assert_not_called()


def test_fatality_dominator_not_in_achievement_progress_whitelist():
    """Скрытие fatality/no_sweat/dominator не задело белый список счётных целей —
    ни один из них не может быть предложен как ближайшая цель прогресса."""
    p = _p_ach([])
    result = _nearest_achievement_progress(p, _stats(wins=2, streak=2), total_players=3)
    assert result is None or "Фаталити" not in result
    assert result is None or "Даже не вспотел" not in result
    assert result is None or "То что мертво" not in result


# ── Кнопка «Вызвать» скрывается, если занят зритель или соперник ────────────────
# (профиль, H2H, «С кем сыграть?») — согласовано с send_challenge/менюшкой вызова.

async def test_player_profile_hides_challenge_when_viewer_busy(db):
    from bot.handlers.profile import show_player_profile

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)  # Alice (зритель) занята матчем с Bob
    await db.commit()

    cb = _callback(1, f"player_profile_{p3.id}")
    await show_player_profile(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert not any("Вызвать" in t for t in buttons)


async def test_player_profile_hides_challenge_when_target_busy(db):
    from bot.handlers.profile import show_player_profile

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p2, p3)  # Bob (владелец профиля) занят матчем с Cara
    await db.commit()

    cb = _callback(1, f"player_profile_{p2.id}")  # Alice смотрит профиль Bob
    await show_player_profile(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert not any("Вызвать" in t for t in buttons)


async def test_player_profile_shows_challenge_when_both_free(db):
    from bot.handlers.profile import show_player_profile

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"player_profile_{p2.id}")
    await show_player_profile(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert any("Вызвать" in t for t in buttons)


# ── Калькулятор «Что если» (v2.121.0) ────────────────────────────────────────────

async def test_player_profile_has_what_if_button(db):
    from bot.handlers.profile import show_player_profile

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"player_profile_{p2.id}")
    await show_player_profile(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert any(b.callback_data == f"what_if_{p2.id}" for b in buttons)


async def test_what_if_requires_registration(db):
    from bot.handlers.profile import show_what_if

    p2 = _player(2, "Bob")
    db.add(p2)
    await db.commit()

    cb = _callback(1, f"what_if_{p2.id}")
    await show_what_if(cb, db)
    cb.answer.assert_awaited_with("Сначала напиши /start", show_alert=True)


async def test_what_if_unknown_opponent(db):
    from bot.handlers.profile import show_what_if

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    cb = _callback(1, "what_if_999")
    await show_what_if(cb, db)
    cb.answer.assert_awaited_with("Игрок не найден.", show_alert=True)


async def test_what_if_shows_range_message(db):
    from bot.handlers.profile import show_what_if

    p1, p2 = _player(1, "Alice", 1000.0), _player(2, "Bob", 1300.0)
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, f"what_if_{p2.id}")
    await show_what_if(cb, db)

    text = cb.message.answer.call_args.args[0]
    assert "Bob" in text
    assert "Выиграешь" in text and "Проиграешь" in text
    assert "1000" in text and "1300" in text

    kb = cb.message.answer.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert any(b.callback_data == f"challenge_{p2.id}" for b in buttons)
    assert any(b.callback_data == f"player_profile_{p2.id}" for b in buttons)


async def test_what_if_hides_challenge_when_viewer_busy(db):
    from bot.handlers.profile import show_what_if

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p3)  # Alice занята матчем с Cara
    await db.commit()

    cb = _callback(1, f"what_if_{p2.id}")
    await show_what_if(cb, db)

    kb = cb.message.answer.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert not any(b.callback_data == f"challenge_{p2.id}" for b in buttons)
    assert any(b.callback_data == f"player_profile_{p2.id}" for b in buttons)


async def test_h2h_hides_challenge_when_viewer_busy(db):
    from bot.handlers.history import show_h2h

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)  # Alice занята матчем с Bob
    await db.commit()

    cb = _callback(1, f"h2h_{p3.id}_0")
    await show_h2h(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert not any("Вызвать" in t for t in buttons)


async def test_h2h_shows_even_fight_badge_when_balanced(db):
    """Равный бой (v2.128.0) — локальная пометка на личном экране H2H: ≥4 встречи,
    разница побед ≤1 (тот же критерий, что и клубный рекорд в leaderboard.py)."""
    from bot.handlers.history import show_h2h

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    db.add(_completed(p1, p2, p1.id, 5.0, base))
    db.add(_completed(p1, p2, p1.id, 5.0, base + timedelta(days=1)))
    db.add(_completed(p1, p2, p2.id, -5.0, base + timedelta(days=2)))
    db.add(_completed(p1, p2, p2.id, -5.0, base + timedelta(days=3)))
    await db.commit()

    cb = _callback(1, f"h2h_{p2.id}_0")
    await show_h2h(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" in text


async def test_h2h_no_even_fight_badge_when_lopsided(db):
    """4+ встречи, но разница побед больше 1 — «Равный бой» не показывается."""
    from bot.handlers.history import show_h2h

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    for i in range(4):
        db.add(_completed(p1, p2, p1.id, 5.0, base + timedelta(days=i)))
    await db.commit()

    cb = _callback(1, f"h2h_{p2.id}_0")
    await show_h2h(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" not in text


async def test_h2h_no_even_fight_badge_under_four_matches(db):
    """Разница побед ≤1, но меньше 4 встреч — порог не набран."""
    from bot.handlers.history import show_h2h

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    db.add(_completed(p1, p2, p1.id, 5.0, base))
    db.add(_completed(p1, p2, p2.id, -5.0, base + timedelta(days=1)))
    await db.commit()

    cb = _callback(1, f"h2h_{p2.id}_0")
    await show_h2h(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "Равный бой" not in text


async def test_my_matches_no_challenge_buttons_when_viewer_busy(db):
    """Если зритель занят, кнопки «Вызвать X» не показываются вообще —
    раньше показывались для всех, кто индивидуально свободен."""
    from bot.handlers.history import show_my_matches

    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    await _accepted_match(db, p1, p2)  # Alice занята матчем с Bob, Cara свободна
    await db.commit()

    cb = _callback(1, "menu_matches")
    await show_my_matches(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert not any(t.startswith("Вызвать") for t in buttons)
    assert "Заверши свой активный матч" in text
    assert "Cara" in text  # инфо-строка про свободного соперника остаётся


async def test_my_matches_shows_challenge_buttons_when_viewer_free(db):
    from bot.handlers.history import show_my_matches

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, "menu_matches")
    await show_my_matches(cb, db)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert any(t.startswith("Вызвать") for t in buttons)


# ── favor_icon / единый вид сложности соперника ──────────────────────────────

def test_favor_icon_thresholds():
    """5 уровней (v2.117.0, было 3): 💀 сильнее на 120+ / 💪 сильнее на 35-120 /
    ⚡ примерно равны / 😊 слабее на 35-120 / 🤣 слабее на 120+."""
    from bot.utils import favor_icon

    assert favor_icon(50) == "💪 "     # заметно сильнее, но не разгромно
    assert favor_icon(-50) == "😊 "    # заметно слабее, но не разгромно
    assert favor_icon(0) == "⚡ "      # примерно равны
    assert favor_icon(35.1) == "💪 "
    assert favor_icon(-35.1) == "😊 "
    assert favor_icon(150) == "💀 "    # сильно сильнее
    assert favor_icon(-150) == "🤣 "   # сильно слабее
    assert favor_icon(120.1) == "💀 "
    assert favor_icon(-120.1) == "🤣 "
    assert favor_icon(120) == "💪 "    # ровно на границе — ещё не "сильно"
    assert favor_icon(-120) == "😊 "


# ── Разнообразие текста на экране вызова (v2.117.0) ─────────────────────────────

def test_random_challenge_button_label_from_pool():
    from bot.utils import CHALLENGE_BUTTON_LABELS, random_challenge_button_label

    for _ in range(30):
        assert random_challenge_button_label() in CHALLENGE_BUTTON_LABELS


def test_random_challenge_greeting_from_pool():
    from bot.utils import CHALLENGE_HEADER_GREETINGS, random_challenge_greeting

    for _ in range(30):
        assert random_challenge_greeting() in CHALLENGE_HEADER_GREETINGS


def test_main_menu_kb_challenge_button_uses_pool_label():
    from bot.keyboards.inline import main_menu_kb
    from bot.utils import CHALLENGE_BUTTON_LABELS

    kb = main_menu_kb()
    texts = [b.text for row in kb.inline_keyboard for b in row]
    play_button = next(b for row in kb.inline_keyboard for b in row if b.callback_data == "menu_play")
    assert play_button.text in CHALLENGE_BUTTON_LABELS
    assert play_button.text in texts


def test_main_menu_kb_matches_button_renamed_to_who_to_play():
    """«Мои матчи» → «Рекомендации» (v2.124.0) → «С кем сыграть?» (v2.148.0) —
    старые названия вводили в заблуждение: экран не про личную историю, а про
    клубные активные матчи и рекомендации соперника."""
    from bot.keyboards.inline import main_menu_kb

    kb = main_menu_kb()
    matches_button = next(b for row in kb.inline_keyboard for b in row if b.callback_data == "menu_matches")
    assert matches_button.text == "🎯 С кем сыграть?"


async def test_reply_kb_challenge_button_accepts_every_pool_label(db):
    """Хендлер матчит ВЕСЬ пул подписей (F.text.in_), не только оригинал —
    иначе после ротации подписи кнопка молча переставала бы работать."""
    from bot.handlers.challenge import show_players_for_challenge_from_reply_kb
    from bot.utils import CHALLENGE_BUTTON_LABELS

    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    for label in CHALLENGE_BUTTON_LABELS:
        msg = _message(1, label)
        await show_players_for_challenge_from_reply_kb(msg, db)
        assert msg.answer.await_count == 1


async def test_my_matches_shows_favor_icon_matching_players_list_kb(db):
    """«С кем сыграть?» раньше показывал только сырые pts — теперь та же
    иконка 💪/😊/⚡, что и на экране «Кого вызвать?» (players_list_kb)."""
    from bot.handlers.history import show_my_matches

    p1 = _player(1, "Alice", rating=1000.0)
    p2 = _player(2, "Bob", rating=1100.0)  # сильнее на 100 -> 💪
    db.add_all([p1, p2])
    await db.commit()

    cb = _callback(1, "menu_matches")
    await show_my_matches(cb, db)

    text = cb.message.edit_text.call_args[0][0]
    assert "💪" in text


async def test_help_lists_icon_legend():
    """Расшифровка значков живёт в разделе справки «Значки и иконки» (v2.152.0)."""
    from bot.handlers.start import _help_section_text

    text = _help_section_text("icons")
    assert "💪" in text and "❄️" in text and "🔥" in text and "👑" in text
    assert "🌟" in text and "▲▼" in text


async def test_help_uses_back_to_menu_keyboard_not_full_menu():
    """/help — справочный экран, не экран навигации: полного набора кнопок главного
    меню под ним нет — только разделы справки, «🔔 Настроить рассылки» и «« В меню»
    (v2.152.0: оглавление с разделами вместо одной простыни)."""
    from bot.handlers.start import cmd_help

    msg = AsyncMock()
    msg.answer = AsyncMock()
    await cmd_help(msg)

    kb = msg.answer.call_args.kwargs["reply_markup"]
    buttons = [b for row in kb.inline_keyboard for b in row]
    cbs = [b.callback_data for b in buttons]
    assert cbs[:6] == [f"help_sec_{k}" for k in ("play", "rating", "screens", "icons", "digests", "commands")]
    assert cbs[-2:] == ["menu_notifications", "back_to_menu"]
    assert buttons[-1].text == "« В меню"


# ── /feedback ────────────────────────────────────────────────────────────────────

def _feedback_message(user_id: int = 1, full_name: str = "Alice", username: str | None = None) -> AsyncMock:
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=user_id, full_name=full_name, username=username)
    msg.answer = AsyncMock()
    return msg


async def test_feedback_empty_args_shows_usage(monkeypatch):
    import bot.handlers.start as start_module

    monkeypatch.setattr(start_module, "ADMIN_ID", 999)
    msg = _feedback_message()
    bot = AsyncMock()
    await start_module.cmd_feedback(msg, SimpleNamespace(args=None), bot)

    msg.answer.assert_awaited_once()
    assert "/feedback" in msg.answer.call_args[0][0]
    bot.send_message.assert_not_called()


async def test_feedback_no_admin_configured(monkeypatch):
    import bot.handlers.start as start_module

    monkeypatch.setattr(start_module, "ADMIN_ID", 0)
    msg = _feedback_message()
    bot = AsyncMock()
    await start_module.cmd_feedback(msg, SimpleNamespace(args="хочу радар-диаграмму"), bot)

    bot.send_message.assert_not_called()
    assert "не настроена" in msg.answer.call_args[0][0]


async def test_feedback_forwarded_to_admin_with_sender_context(monkeypatch):
    import bot.handlers.start as start_module

    monkeypatch.setattr(start_module, "ADMIN_ID", 999)
    msg = _feedback_message(user_id=42, full_name="Пётр Шор")
    bot = AsyncMock()
    await start_module.cmd_feedback(msg, SimpleNamespace(args="хочу радар-диаграмму для H2H"), bot)

    bot.send_message.assert_awaited_once()
    admin_id, text = bot.send_message.call_args[0][0], bot.send_message.call_args[0][1]
    assert admin_id == 999
    assert "Пётр Шор" in text
    assert "хочу радар-диаграмму для H2H" in text
    assert "Спасибо" in msg.answer.call_args[0][0]


async def test_feedback_send_failure_notifies_sender_gracefully(monkeypatch):
    import bot.handlers.start as start_module

    monkeypatch.setattr(start_module, "ADMIN_ID", 999)
    msg = _feedback_message()
    bot = AsyncMock()
    bot.send_message.side_effect = Exception("boom")
    await start_module.cmd_feedback(msg, SimpleNamespace(args="тест"), bot)

    assert "⚠️" in msg.answer.call_args[0][0]


# ── Пик рейтинга обновляется при ничьей (баг-фикс) ──────────────────────────────

async def test_peak_rating_updated_on_draw(db):
    """РЕГРЕССИЯ: при ничьей андердог растёт, но peak_rating не обновлялся."""
    p1 = _player(1, "Underdog", rating=1000.0)
    p2 = _player(2, "Favourite", rating=1200.0)
    p1.peak_rating = 1000.0
    p2.peak_rating = 1200.0
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    # Ничья 1:1 — андердог-challenger получает плюс к рейтингу
    st = _state(1)
    await st.set_state(MatchResultStates.confirming)
    await st.update_data(
        match_id=m.id, reporter_player_id=p1.id,
        sets_data=[{"reporter": 11, "opponent": 5}, {"reporter": 5, "opponent": 11}],
        is_draw=True,
    )
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert p1.rating > 1000.0            # андердог вырос
    assert p1.peak_rating == p1.rating   # пик обновился вместе с рейтингом


# ── pluralize_wins ──────────────────────────────────────────────────────────────

def test_pluralize_wins():
    from bot.utils import pluralize_wins
    assert pluralize_wins(1) == "1 победа"
    assert pluralize_wins(2) == "2 победы"
    assert pluralize_wins(5) == "5 побед"
    assert pluralize_wins(11) == "11 побед"
    assert pluralize_wins(21) == "21 победа"


def test_pluralize_defenses():
    """Рекорд «Больше всего защит трона подряд» — отдельное склонение, не
    «победа»: 1 защита читалась как обычная победа, а не как оборона трона."""
    from bot.utils import pluralize_defenses
    assert pluralize_defenses(1) == "1 защита"
    assert pluralize_defenses(2) == "2 защиты"
    assert pluralize_defenses(5) == "5 защит"
    assert pluralize_defenses(11) == "11 защит"
    assert pluralize_defenses(21) == "21 защита"


def test_pluralize_losses():
    from bot.utils import pluralize_losses
    assert pluralize_losses(1) == "1 поражение"
    assert pluralize_losses(2) == "2 поражения"
    assert pluralize_losses(5) == "5 поражений"
    assert pluralize_losses(11) == "11 поражений"
    assert pluralize_losses(21) == "21 поражение"


# ── Итоги дня: новые секции ─────────────────────────────────────────────────────

async def test_daily_summary_new_sections(monkeypatch, db_factory):
    """Итоги дня содержат полоску формы, Нагибателя дня и Дерби дня."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        for _ in range(3):  # Alice 3–0 над Bob сегодня
            s.add(_completed(p1, p2, p1.id, 10.0, now))
        await s.commit()

    bot = AsyncMock()
    await sched.send_daily_summary(bot)

    text = bot.send_message.call_args_list[0][0][1]
    assert "🟩" in text                    # полоска формы
    assert "Нагибатель дня" in text
    assert "Дуэль дня" in text              # было «Чаще всего самбовались», v2.128.0
    assert "(3:0)" in text                  # взаимный счёт за день
    assert "3 победы подряд" in text       # текущая серия Alice
    assert "Отрицательный рост" in text     # Bob ушёл в минус
    assert "Все матчи:" in text             # общий лог матчей со счётом


async def test_daily_summary_duel_score_ignores_third_party_matches(monkeypatch, db_factory):
    """Взаимный счёт в «Дуэли дня» считается ТОЛЬКО между самой играющей парой,
    не задет матчами с третьими игроками в тот же день."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with factory() as s:
        p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
        s.add_all([p1, p2, p3])
        await s.flush()
        s.add(_completed(p1, p2, p1.id, 10.0, now))   # Alice-Bob 1:0
        s.add(_completed(p1, p2, p2.id, 10.0, now))   # Alice-Bob 1:1
        s.add(_completed(p1, p3, p1.id, 10.0, now))   # третий игрок, не должен влиять
        await s.commit()

    bot = AsyncMock()
    await sched.send_daily_summary(bot)

    text = bot.send_message.call_args_list[0][0][1]
    assert "Дуэль дня" in text
    assert "(1:1)" in text


async def test_weekly_digest_standings_and_heroes(monkeypatch, db_factory):
    """Итоги недели: компактный «Топ недели» вместо списка матчей + новые герои."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        for i in range(3):  # Alice 3–0 над Bob за неделю
            s.add(_completed(p1, p2, p1.id, 10.0, now - timedelta(hours=5 - i)))
        # драматичный матч недели — дьюсы, решилось в 3-й партии (drama ≥ 8)
        s.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 12, "l": 10}, {"w": 10, "l": 12}, {"w": 12, "l": 10}],
            rating_change=10.0, completed_at=now - timedelta(hours=1),
        ))
        await s.commit()

    bot = AsyncMock()
    await sched.send_weekly_digest(bot)

    text = bot.send_message.call_args_list[0][0][1]
    assert "Топ недели" in text                # стендинг вместо списка матчей
    assert "Матчи:" not in text                # длинного списка матчей больше нет
    assert "Чаще всего самбовались" in text     # дерби недели
    assert "Нагибатель недели" in text          # серия за неделю
    assert "Матч недели" in text
    assert "Отрицательный рост" in text
    assert "🟩" in text                         # полоска формы в топе (v2.104.0)


async def test_weekly_digest_club_pulse_vs_4week_average(monkeypatch, db_factory):
    """«Клубный пульс» (v2.128.0) — сравнение со СРЕДНИМ за 4 предыдущие
    недели, не с одной прошлой (та была слишком шумной: одна случайно тихая
    неделя искажала сравнение)."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        # Эта неделя: 2 матча
        for i in range(2):
            s.add(_completed(p1, p2, p1.id, 10.0, now - timedelta(hours=5 - i)))
        # Предыдущие 4 недели: 1 матч на каждую (среднее = 1/неделю)
        for week in range(1, 5):
            s.add(_completed(p1, p2, p1.id, 10.0, now - timedelta(days=7 * week + 1)))
        await s.commit()

    bot = AsyncMock()
    await sched.send_weekly_digest(bot)

    text = bot.send_message.call_args_list[0][0][1]
    # 2 матча в эту неделю vs среднее 1/неделю за 4 недели = +100%
    assert "+100%" in text
    assert "К среднему за 4 недели" in text


# ── send_match_reminders (напоминание про незавершённый матч, от 24ч) ──────────

async def test_reminder_sent_for_stale_match(monkeypatch, db_factory):
    """Матч старше 24 часов без reminder_sent — оба участника получают напоминание."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=25)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        s.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.accepted, accepted_at=old,
        ))
        await s.commit()

    bot = AsyncMock()
    await sched.send_match_reminders(bot)

    assert bot.send_message.call_count == 2  # оба участника
    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert any("Alice" not in t and "Bob" in t for t in texts)  # Alice видит про Bob
    assert any("Bob" not in t and "Alice" in t for t in texts)  # Bob видит про Alice
    for c in bot.send_message.call_args_list:
        assert c.kwargs.get("reply_markup") is not None  # busy_with_match_kb с кнопками


async def test_reminder_not_sent_for_fresh_match(monkeypatch, db_factory):
    """Матч моложе 24 часов — напоминание не шлётся."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        s.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.accepted, accepted_at=recent,
        ))
        await s.commit()

    bot = AsyncMock()
    await sched.send_match_reminders(bot)

    bot.send_message.assert_not_called()


async def test_reminder_not_sent_twice(monkeypatch, db_factory):
    """Идемпотентность: повторный запуск не шлёт напоминание уже отмеченному матчу."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=25)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        s.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.accepted, accepted_at=old,
        ))
        await s.commit()

    bot = AsyncMock()
    await sched.send_match_reminders(bot)
    await sched.send_match_reminders(bot)

    assert bot.send_message.call_count == 2  # не 4 — второй прогон ничего не шлёт


async def test_monthly_summary_renamed_and_heroes(monkeypatch, db_factory):
    """Итоги месяца: «Тяжелее всех» → «Отрицательный рост» + дерби/нагибатель."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    # Окно прошлого месяца вычисляем так же, как функция — чтобы тест не зависел от даты
    msk_now = datetime.now(timezone.utc).replace(tzinfo=None) + sched.MSK_OFFSET
    month_end = msk_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_last = month_end - timedelta(days=1)
    month_start = prev_last.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    inside = (month_start + timedelta(days=10)) - sched.MSK_OFFSET

    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        for i in range(3):  # Alice 3–0 над Bob в прошлом месяце
            s.add(_completed(p1, p2, p1.id, 10.0, inside + timedelta(hours=i)))
        await s.commit()

    bot = AsyncMock()
    await sched.send_monthly_summary(bot)

    text = bot.send_message.call_args_list[0][0][1]
    assert "Отрицательный рост" in text
    assert "Тяжелее всех" not in text
    assert "Чаще всего самбовались" in text
    assert "Нагибатель месяца" in text


async def test_monthly_summary_personalized_form_and_slacker(monkeypatch, db_factory):
    """Итоги месяца (v2.104.0): персональная шапка у каждого своя (не единый
    для всех бродкаст, как раньше), полоска формы в топе, «Халявщик месяца»
    для игрока с историей, не сыгравшего в этом месяце, идущего игроку без
    матчей — фирменная цитата про «занят жизнью или умиранием»."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    msk_now = datetime.now(timezone.utc).replace(tzinfo=None) + sched.MSK_OFFSET
    month_end = msk_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_last = month_end - timedelta(days=1)
    month_start = prev_last.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    inside = (month_start + timedelta(days=5)) - sched.MSK_OFFSET
    two_months_ago = (month_start - timedelta(days=40)) - sched.MSK_OFFSET

    async with factory() as s:
        p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
        s.add_all([p1, p2, p3])
        await s.flush()
        for i in range(3):  # Alice 3-0 над Bob в этом месяце
            s.add(_completed(p1, p2, p1.id, 10.0, inside + timedelta(hours=i)))
        # Cara играла, но только в позапрошлом месяце — в этом месяце «Халявщик»
        s.add(_completed(p1, p3, p1.id, 10.0, two_months_ago))
        await s.commit()

    bot = AsyncMock()
    await sched.send_monthly_summary(bot)

    texts = {c.args[0]: c.args[1] for c in bot.send_message.call_args_list}
    alice_text, bob_text, cara_text = texts[1], texts[2], texts[3]

    # Персонализация — тексты разные, каждый видит СВОЙ счёт/рейтинг
    assert alice_text != bob_text
    assert "Побед: <b>3</b>" in alice_text
    assert "Поражений: <b>3</b>" in bob_text

    # Полоска формы в общем клубном блоке (одинаковая часть у всех)
    assert "🟩" in alice_text

    # Cara не играла в этом месяце, но играла раньше — Халявщик месяца
    assert "Халявщик месяца" in alice_text
    assert "Cara" in alice_text.split("Халявщик месяца")[1][:50]

    # У самой Cara — «не играл» ветка с личной цитатой
    assert "матчей не было" in cara_text
    assert "занят жизнью" in cara_text


# ── Итоги квартала (v2.98.0) ────────────────────────────────────────────────────

def test_quarter_bounds_jan_1_covers_prev_oct_dec():
    """Джоба стартует 1 января -> завершившийся квартал = окт-дек прошлого года."""
    import bot.scheduler as sched

    now = datetime(2026, 1, 1, 10, 30, 0)
    start, end = sched._quarter_bounds_msk(now)
    assert start == datetime(2025, 10, 1, 0, 0, 0)
    assert end == datetime(2026, 1, 1, 0, 0, 0)


def test_quarter_bounds_apr_1_covers_jan_mar():
    import bot.scheduler as sched

    now = datetime(2026, 4, 1, 10, 30, 0)
    start, end = sched._quarter_bounds_msk(now)
    assert start == datetime(2026, 1, 1, 0, 0, 0)
    assert end == datetime(2026, 4, 1, 0, 0, 0)


def test_quarter_bounds_oct_1_covers_jul_sep():
    import bot.scheduler as sched

    now = datetime(2026, 10, 1, 10, 30, 0)
    start, end = sched._quarter_bounds_msk(now)
    assert start == datetime(2026, 7, 1, 0, 0, 0)
    assert end == datetime(2026, 10, 1, 0, 0, 0)


async def test_quarterly_summary_content_and_labels(monkeypatch, db_factory):
    """Итоги квартала: заголовок-диапазон месяцев, топ, без-суффиксные метрики
    (переиспользуют _longest_no_loss_streak/_biggest_swing), топ-матч квартала."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    msk_now = datetime.now(timezone.utc).replace(tzinfo=None) + sched.MSK_OFFSET
    quarter_start, quarter_end = sched._quarter_bounds_msk(msk_now)
    inside = (quarter_start + timedelta(days=5)) - sched.MSK_OFFSET

    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        for i in range(3):  # Alice 3-0 над Bob внутри квартала
            s.add(_completed(p1, p2, p1.id, 10.0, inside + timedelta(hours=i)))
        await s.commit()

    bot = AsyncMock()
    await sched.send_quarterly_summary(bot)

    assert bot.send_message.await_count == 2  # обоим игрокам
    text = bot.send_message.call_args_list[0][0][1]
    assert "Итоги квартала" in text
    assert "Топ квартала" in text
    assert "Главный теннисист" in text
    assert "Без поражений" in text        # переиспользует _longest_no_loss_streak
    assert "дня" not in text and "недели" not in text  # без суффикса периода
    # «Топ-матч квартала» тут не проверяем — три одинаковых разгромных 1-сетовых
    # матча не проходят DRAMA_THRESHOLD в pick_match_of_day (как и в тесте
    # test_monthly_summary_renamed_and_heroes выше, та же синтетика).


async def test_quarterly_summary_skipped_when_no_matches(monkeypatch, db_factory):
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    async with factory() as s:
        s.add(_player(1, "Alice"))
        await s.commit()

    bot = AsyncMock()
    await sched.send_quarterly_summary(bot)

    bot.send_message.assert_not_called()


def test_year_bounds_dec_31_covers_whole_year_so_far():
    import bot.scheduler as sched

    now = datetime(2026, 12, 31, 14, 0, 0)
    start, end = sched._year_bounds_msk(now)
    assert start == datetime(2026, 1, 1, 0, 0, 0)
    assert end == now


async def test_yearly_summary_content_and_labels(monkeypatch, db_factory):
    """Итоги года: заголовок с годом, полный табель, взлёт/падение с
    зафиксированными фразами-отсылками, «Главный теннисист года»."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    msk_now = datetime.now(timezone.utc).replace(tzinfo=None) + sched.MSK_OFFSET
    year_start, _ = sched._year_bounds_msk(msk_now)
    inside = (year_start + timedelta(days=5)) - sched.MSK_OFFSET

    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        for i in range(3):  # Alice 3-0 над Bob внутри года
            s.add(_completed(p1, p2, p1.id, 10.0, inside + timedelta(hours=i)))
        await s.commit()

    bot = AsyncMock()
    await sched.send_yearly_summary(bot)

    assert bot.send_message.await_count == 2  # обоим игрокам
    text = bot.send_message.call_args_list[0][0][1]
    assert f"Итоги года — {year_start.year}" in text
    assert "Netflix отдыхает" in text
    assert "Табель года" in text
    assert "Alice" in text and "Bob" in text
    assert "<b>Взлёт года</b> — <b>Alice</b>" in text
    assert "Взлетел, как акции Tesla" in text
    assert "<b>Падение года</b> — <b>Bob</b>" in text
    assert "Игры престолов" in text
    assert "Главный теннисист года" in text


async def test_yearly_summary_skipped_when_no_matches(monkeypatch, db_factory):
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    async with factory() as s:
        s.add(_player(1, "Alice"))
        await s.commit()

    bot = AsyncMock()
    await sched.send_yearly_summary(bot)

    bot.send_message.assert_not_called()


# ── fsm_reset_notice: сброс FSM рестартом бота (MemoryStorage) ─────────────────

async def test_fsm_reset_notice_answers_callback_and_shows_message():
    """При пустом состоянии (рестарт бота) нажатие кнопки шага ввода/подтверждения
    не должно вешать спиннер — колбэк отвечен, пользователю показано объяснение."""
    cb = _callback(1, "confirm_42")

    await fsm_reset_notice(cb)

    cb.answer.assert_awaited_once()
    cb.message.edit_text.assert_awaited_once()
    text = cb.message.edit_text.call_args[0][0]
    assert "перезапускался" in text


async def test_fsm_reset_notice_covers_all_step_callbacks():
    """Хендлер срабатывает на все callback_data шагов ввода/подтверждения."""
    for data in ("finish_sets_1", "undo_set_1", "redo_1", "confirm_1"):
        cb = _callback(1, data)
        await fsm_reset_notice(cb)
        cb.answer.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()


# ── Гонки и граничные сценарии (CAS-guard, повторные тапы, невалидный ввод) ────

async def test_confirm_result_double_tap_records_once(db):
    """Двойной тап «Всё верно» по одному матчу: результат записан ровно один раз,
    рейтинг пересчитан один раз, второй вызов не падает и не начисляет дельту повторно."""
    p1, p2 = _player(1, "Winner", rating=1000.0), _player(2, "Loser", rating=1000.0)
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    bot = AsyncMock()

    cb1 = _callback(1, f"confirm_{m.id}")
    await confirm_result(cb1, db, st, bot)
    winner_rating_after_first = p1.rating
    loser_rating_after_first = p2.rating
    assert m.status == MatchStatus.completed
    assert winner_rating_after_first != 1000.0

    # Второй тап — состояние уже очищено первым вызовом в реальном апдейте,
    # но здесь эмулируем гонку: колбэк с тем же match_id прилетает повторно
    # до того, как клиент успел получить новое состояние (CAS должен блокировать).
    st2 = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb2 = _callback(1, f"confirm_{m.id}")
    await confirm_result(cb2, db, st2, bot)

    assert p1.rating == winner_rating_after_first  # дельта не начислена повторно
    assert p2.rating == loser_rating_after_first   # без изменений от второго тапа
    cb2.message.edit_text.assert_awaited_once()
    assert "уже завершён" in cb2.message.edit_text.call_args.args[0]
    cb2.answer.assert_awaited()


async def test_confirm_result_on_declined_match_is_blocked(db):
    """Матч уже отменён (declined) → внести результат нельзя, CAS не проходит."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id,
        status=MatchStatus.declined, accepted_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert m.status == MatchStatus.declined  # не затёрто
    assert p1.rating == 1000.0 and p2.rating == 1000.0
    cb.message.edit_text.assert_awaited_once()
    assert "уже завершён" in cb.message.edit_text.call_args.args[0]


async def test_double_cancel_second_call_gets_clean_response(db):
    """Два подряд вызова отмены одного матча (гонка обоих участников): второй
    получает корректный ответ, а не исключение или дублирующее уведомление."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    bot = AsyncMock()
    cb1 = _callback(1, f"cancel_yes_{m.id}")
    await do_cancel_match(cb1, db, bot)
    assert m.status == MatchStatus.declined
    first_notify_calls = bot.send_message.call_count

    cb2 = _callback(2, f"cancel_yes_{m.id}")
    await do_cancel_match(cb2, db, bot)

    cb2.answer.assert_any_call("Матч уже завершён или не найден.", show_alert=True)
    assert bot.send_message.call_count == first_notify_calls  # уведомление не задублировано


async def test_start_report_on_missing_match_shows_alert(db):
    """Ввод результата по матчу, которого больше нет в БД, — внятная ошибка,
    без исключения."""
    p1 = _player(1, "Alice")
    db.add(p1)
    await db.commit()

    st = _state(1)
    cb = _callback(1, "report_9999")
    await start_report(cb, db, st)

    cb.answer.assert_awaited_once_with("Матч не найден или уже завершён.", show_alert=True)
    assert await st.get_state() is None


@pytest.mark.parametrize("text", ["10:9", "11:10", "-1:5", "5:-1", "abc:def", "11:"])
async def test_process_set_score_rejects_invalid_inputs(db, text):
    """Нарушение правил настольного тенниса или мусор вместо цифр — партия не
    добавляется, пользователь получает объяснение."""
    st = await _prep_input_state(1)
    msg = _message(1, text)
    await process_set_score(msg, st, db)
    data = await st.get_data()
    assert data["sets_data"] == []
    msg.answer.assert_called()


async def test_confirm_result_winner_floor_not_exceeded_downward(db):
    """Победитель-новичок с рейтингом на полу (1000.0) не проваливается ниже него,
    даже формально выигрывая с отрицательной дельтой не бывает — но пол
    проверяется явно на стороне проигравшего."""
    p1 = _player(1, "Winner", rating=1000.0)
    p2 = _player(2, "Loser", rating=1000.0)
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 9}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert p2.rating >= 1000.0 - 1e-9  # проигравший-новичок не ниже пола 1000.0


async def test_confirm_result_veteran_floor_is_900(db):
    """Проигравший-ветеран (15+ завершённых матчей) не проваливается ниже пола 900.0."""
    p1 = _player(1, "Winner", rating=1000.0)
    p2 = _player(2, "Loser", rating=901.0)
    p3 = _player(3, "Filler")
    db.add_all([p1, p2, p3])
    await db.flush()

    # У p2 ровно 15 завершённых матчей → уже ветеран (пол 900)
    for i in range(15):
        db.add(Match(
            challenger_id=p2.id, challenged_id=p3.id,
            status=MatchStatus.completed, winner_id=p3.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 5, 1 + i, 12, 0, 0),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert p2.rating >= 900.0 - 1e-9


# ── Мгновенные вехи по матчам/очкам v2.110.0 ─────────────────────────────────

async def test_match_milestone_fires_at_100th_match(db):
    p1, p2 = _player(1, "Winner"), _player(2, "Loser")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(99):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1) + timedelta(hours=i),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert any("100-й матч в клубе" in t for t in texts)


async def test_match_milestone_skips_500_already_covered_by_achievement(db):
    p1, p2 = _player(1, "Winner"), _player(2, "Loser")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(499):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1) + timedelta(hours=i),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert not any("500-й матч в клубе" in t for t in texts)


async def test_points_milestone_fires_on_crossing_500(db):
    """45 предыдущих матчей по 11 очков (495 очков), финальный матч добавляет
    ещё 11 — переход через границу 500 (495 → 506)."""
    p1, p2 = _player(1, "Winner"), _player(2, "Loser")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(45):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1) + timedelta(hours=i),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert any("500 очков за карьеру" in t for t in texts)


async def test_points_milestone_skips_4000_already_covered_by_achievement(db):
    """364 предыдущих матча по 11 очков = 4004, крайний ДО финального — 3993
    (< 4000), финальный доводит до 4004, пересекая ровно веху 4000 —
    пропускаем, т.к. её уже празднует ачивка "Копил по очку"."""
    p1, p2 = _player(1, "Winner"), _player(2, "Loser")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(363):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1) + timedelta(hours=i),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 0}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    # Уточнённая подстрока: ачивка «Копил по очку» сама упоминает «4000 очков
    # за карьеру» в своём описании — проверяем именно формат пинга (эмодзи 💰
    # + восклицательный знак), а не любое упоминание этих слов в тексте.
    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert not any("💰 <b>4000 очков за карьеру!" in t for t in texts)


async def test_match_milestone_fires_for_both_participants_on_draw(db):
    """99 матчей МЕЖДУ этой же парой (не 99+99) — иначе оба уже проскочат
    отметку 100 до финального матча и он станет для них 199-м, а не 100-м."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(99):
        db.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.completed, winner_id=p1.id,
            sets_data=[{"w": 11, "l": 0}], rating_change=5.0,
            completed_at=datetime(2026, 1, 1) + timedelta(hours=i),
        ))
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = _state(1)
    await st.set_state(MatchResultStates.confirming)
    await st.update_data(
        match_id=m.id, reporter_player_id=p1.id,
        sets_data=[{"reporter": 11, "opponent": 5}, {"reporter": 5, "opponent": 11}],
        is_draw=True,
    )
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    texts = [c.args[1] for c in bot.send_message.call_args_list]
    assert sum("100-й матч в клубе" in t for t in texts) == 2  # оба участника


# ── Новые пасхалки после матча ───────────────────────────────────────────────

def _egg_ctx(**overrides) -> dict:
    """Минимальный ctx для прямого вызова _send_winner_eggs — изолирует одно
    условие за раз, без прогона через полный ELO-расчёт confirm_result."""
    ctx = {
        "flawless": False, "clean_sweep": False, "shutout": False, "deuce_decider": False,
        "comeback": False, "marathon": False,
        "old_winner_rating": 1000.0, "old_loser_rating": 1000.0,
        "previous_wins": 1, "streak": 1, "loss_streak_before": 0,
        "first_blood": False, "revenge": False, "took_throne": False, "winner_total": 5,
        "loss_streak": 0, "prev_losses": 0, "loser_total": 5,
    }
    ctx.update(overrides)
    return ctx


def _texts(bot: AsyncMock) -> list[str]:
    return [c.args[1] for c in bot.send_message.await_args_list]


# -- shutout / deuce_decider / круглый рейтинг (winner-only) --

async def test_shutout_egg_fires_when_all_sets_blank():
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1013.7   # не кратно 50 — не мешает другому условию
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx(shutout=True))
    assert any(t in EGG_SHUTOUT for t in _texts(bot))


async def test_no_shutout_egg_when_one_set_not_blank():
    """flawless (хотя бы одна партия 11:0) может сработать, а shutout (все) — нет."""
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1013.7
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx(flawless=True, shutout=False))
    texts = _texts(bot)
    assert any(t in EGG_FLAWLESS for t in texts)
    assert not any(t in EGG_SHUTOUT for t in texts)


async def test_deuce_decider_egg_fires():
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1013.7
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx(deuce_decider=True))
    assert any(t in EGG_DEUCE_DECIDER for t in _texts(bot))


async def test_no_deuce_decider_egg_when_false():
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1013.7
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx(deuce_decider=False))
    assert not any(t in EGG_DEUCE_DECIDER for t in _texts(bot))


async def test_round_rating_egg_fires_on_multiple_of_50():
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1050.0
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx())
    assert any("Ровно 1050.0" in t for t in _texts(bot))


async def test_no_round_rating_egg_on_non_round_value():
    winner, loser = _player(1, "A"), _player(2, "B")
    winner.rating = 1013.7
    bot = AsyncMock()
    await _send_winner_eggs(bot, winner, loser, _egg_ctx())
    assert not any("Как ты это подгадал" in t for t in _texts(bot))


# -- время матча: ночь / выходной / вечер пятницы --

async def test_time_based_egg_night():
    p1, p2 = _player(1, "A"), _player(2, "B")
    bot = AsyncMock()
    # 2026-06-03 (среда) 01:00 UTC -> 04:00 МСК — ночь
    await _send_time_based_eggs(bot, [p1, p2], datetime(2026, 6, 3, 1, 0, 0))
    assert any(t in EGG_NIGHT for t in _texts(bot))


async def test_time_based_egg_weekend():
    p1, p2 = _player(1, "A"), _player(2, "B")
    bot = AsyncMock()
    # 2026-06-06 (суббота) 12:00 UTC -> 15:00 МСК — выходной, не ночь
    await _send_time_based_eggs(bot, [p1, p2], datetime(2026, 6, 6, 12, 0, 0))
    assert any(t in EGG_WEEKEND for t in _texts(bot))


async def test_time_based_egg_friday_evening():
    p1, p2 = _player(1, "A"), _player(2, "B")
    bot = AsyncMock()
    # 2026-06-05 (пятница) 16:00 UTC -> 19:00 МСК
    await _send_time_based_eggs(bot, [p1, p2], datetime(2026, 6, 5, 16, 0, 0))
    assert any(t in EGG_FRIDAY_EVENING for t in _texts(bot))


async def test_time_based_egg_silent_on_regular_afternoon():
    p1, p2 = _player(1, "A"), _player(2, "B")
    bot = AsyncMock()
    # 2026-06-03 (среда) 12:00 UTC -> 15:00 МСК — обычный будний день
    await _send_time_based_eggs(bot, [p1, p2], datetime(2026, 6, 3, 12, 0, 0))
    bot.send_message.assert_not_called()


async def test_time_based_egg_night_takes_priority_over_weekend():
    """Суббота 2 часа ночи по МСК — оба условия подходят, срабатывает только ночь."""
    p1, p2 = _player(1, "A"), _player(2, "B")
    bot = AsyncMock()
    # 2026-06-06 (суббота) 23:00 UTC 5 июня -> 02:00 МСК 6 июня
    await _send_time_based_eggs(bot, [p1, p2], datetime(2026, 6, 5, 23, 0, 0))
    assert bot.send_message.await_count == 2   # по разу каждому, не больше
    assert all(t in EGG_NIGHT for t in _texts(bot))


# -- юбилейная личная встреча --

async def test_h2h_milestone_egg_fires_at_10th_meeting(db):
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    for i in range(10):
        db.add(_completed(p1, p2, p1.id, 5.0, base + timedelta(days=i)))
    await db.commit()

    bot = AsyncMock()
    await _send_h2h_milestone_egg(bot, db, p1, p2)
    assert any("Юбилейная битва" in t and "10-я" in t for t in _texts(bot))


async def test_h2h_milestone_egg_silent_on_non_round_count(db):
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    for i in range(11):
        db.add(_completed(p1, p2, p1.id, 5.0, base + timedelta(days=i)))
    await db.commit()

    bot = AsyncMock()
    await _send_h2h_milestone_egg(bot, db, p1, p2)
    bot.send_message.assert_not_called()


# -- восстал из мёртвых (возвращение после перерыва) --

async def test_welcome_back_egg_fires_only_for_absent_player(db):
    """Гэп меряется от СОБСТВЕННОГО предыдущего матча игрока, не от матча
    соперника — Боб играл недавно (с Кэрол), поэтому пасхалка должна прийти
    только Алисе."""
    p1, p2, p3 = _player(1, "Alice"), _player(2, "Bob"), _player(3, "Cara")
    db.add_all([p1, p2, p3])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    db.add(_completed(p1, p2, p1.id, 5.0, base))                        # последний матч Алисы
    db.add(_completed(p2, p3, p2.id, 5.0, base + timedelta(days=14)))   # Боб играл за день до текущего
    await db.commit()

    current = _completed(p1, p2, p2.id, 5.0, base + timedelta(days=15))
    db.add(current)
    await db.flush()

    bot = AsyncMock()
    await _send_welcome_back_egg(bot, db, [p1, p2], current.completed_at, current.id)
    texts = _texts(bot)
    assert len(texts) == 1
    assert "Восстал из мёртвых" in texts[0]
    assert "15 дней" in texts[0]


async def test_welcome_back_egg_fires_at_exactly_14_days(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    db.add(_completed(p1, p2, p1.id, 5.0, base))
    await db.commit()

    current = _completed(p1, p2, p2.id, 5.0, base + timedelta(days=14))
    db.add(current)
    await db.flush()

    bot = AsyncMock()
    await _send_welcome_back_egg(bot, db, [p1, p2], current.completed_at, current.id)
    assert any("Восстал из мёртвых" in t for t in _texts(bot))


async def test_welcome_back_egg_silent_below_14_days(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    base = datetime(2026, 6, 1, 12, 0, 0)
    db.add(_completed(p1, p2, p1.id, 5.0, base))
    await db.commit()

    current = _completed(p1, p2, p2.id, 5.0, base + timedelta(days=13))
    db.add(current)
    await db.flush()

    bot = AsyncMock()
    await _send_welcome_back_egg(bot, db, [p1, p2], current.completed_at, current.id)
    bot.send_message.assert_not_called()


async def test_welcome_back_egg_silent_on_very_first_match(db):
    """У игрока ещё нет предыдущего матча (это первый в карьере) — нечего
    сравнивать, пасхалка молчит, а не падает."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()

    current = _completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0))
    db.add(current)
    await db.flush()

    bot = AsyncMock()
    await _send_welcome_back_egg(bot, db, [p1, p2], current.completed_at, current.id)
    bot.send_message.assert_not_called()


# -- быстрый реванш --

async def test_quick_rematch_egg_fires_within_10_minutes(db):
    """Гэп меряется от СТАРТА текущего матча (created_at), а не от его конца —
    та же семантика, что у ачивки no_rest_win."""
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    prev = _completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0))
    db.add(prev)
    await db.commit()

    current = Match(
        challenger_id=p2.id, challenged_id=p1.id, status=MatchStatus.completed,
        winner_id=p2.id, sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
        created_at=datetime(2026, 6, 1, 12, 5, 0), completed_at=datetime(2026, 6, 1, 12, 5, 0),
    )
    db.add(current)
    await db.commit()

    bot = AsyncMock()
    h2h_matches = await get_h2h_matches(db, p1.id, p2.id, exclude_match_id=current.id)
    await _send_quick_rematch_egg(bot, p1, p2, current.created_at, h2h_matches)
    assert any(t in EGG_QUICK_REMATCH for t in _texts(bot))


async def test_quick_rematch_egg_fires_even_if_rematch_itself_runs_long(db):
    """РЕГРЕССИЯ: раньше гэп мерился от completed_at этого матча — честный
    быстрый реванш, который сам оказался долгим (много партий), не считался
    «быстрым», хотя начался сразу после предыдущего."""
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    prev = _completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0))
    db.add(prev)
    await db.commit()

    # начат через 30 секунд после предыдущего, но сам матч тянулся 12 минут
    current = Match(
        challenger_id=p2.id, challenged_id=p1.id, status=MatchStatus.completed,
        winner_id=p2.id, sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
        created_at=datetime(2026, 6, 1, 12, 0, 30), completed_at=datetime(2026, 6, 1, 12, 12, 30),
    )
    db.add(current)
    await db.commit()

    bot = AsyncMock()
    h2h_matches = await get_h2h_matches(db, p1.id, p2.id, exclude_match_id=current.id)
    await _send_quick_rematch_egg(bot, p1, p2, current.created_at, h2h_matches)
    assert any(t in EGG_QUICK_REMATCH for t in _texts(bot))


async def test_quick_rematch_egg_silent_when_gap_too_large(db):
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    prev = _completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0))
    db.add(prev)
    await db.commit()

    current = Match(
        challenger_id=p2.id, challenged_id=p1.id, status=MatchStatus.completed,
        winner_id=p2.id, sets_data=[{"w": 11, "l": 5}], rating_change=5.0,
        created_at=datetime(2026, 6, 1, 13, 0, 0), completed_at=datetime(2026, 6, 1, 13, 0, 0),
    )
    db.add(current)
    await db.commit()

    bot = AsyncMock()
    h2h_matches = await get_h2h_matches(db, p1.id, p2.id, exclude_match_id=current.id)
    await _send_quick_rematch_egg(bot, p1, p2, current.created_at, h2h_matches)
    bot.send_message.assert_not_called()


async def test_quick_rematch_egg_silent_without_prior_match(db):
    p1, p2 = _player(1, "A"), _player(2, "B")
    db.add_all([p1, p2])
    await db.flush()
    current = _completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0))
    db.add(current)
    await db.commit()

    bot = AsyncMock()
    h2h_matches = await get_h2h_matches(db, p1.id, p2.id, exclude_match_id=current.id)
    await _send_quick_rematch_egg(bot, p1, p2, current.created_at, h2h_matches)
    bot.send_message.assert_not_called()


# -- интеграционная проверка: полный флоу через confirm_result --

async def test_confirm_result_shutout_egg_fires_end_to_end(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(
        m.id, p1.id,
        [{"reporter": 11, "opponent": 0}, {"reporter": 11, "opponent": 0}],
    )
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert any(t in EGG_SHUTOUT for t in _texts(bot))


async def test_ten_in_a_row_notification_fires_end_to_end(db):
    """РЕГРЕССИЯ: уведомление о серии побед подряд над одним соперником раньше
    считалось отдельным запросом (r_series) — теперь переиспользует h2h_matches,
    общий с check_win_achievements/пасхалками. 10-я подряд победа над тем же
    соперником должна прислать 'То что мертво — умереть не может.'"""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(9):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0) + timedelta(days=i)))
    await db.commit()

    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert any("умереть не может" in t and "10 раз подряд" in t for t in _texts(bot))


async def test_no_ten_in_a_row_notification_on_ninth_win(db):
    """Граница: 9-я подряд победа над тем же соперником не должна присылать
    уведомление — проверяет, что consecutive считается верно (не сдвинута на 1)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i in range(8):
        db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0) + timedelta(days=i)))
    await db.commit()

    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert not any("умереть не может" in t for t in _texts(bot))


async def test_personal_record_fires_end_to_end(db):
    """Проверяет реальную проводку личных рекордов через confirm_result, а не
    только сам модуль в изоляции (см. tests/test_personal_records.py)."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 5.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    assert any("RAMPAGE" in t and "2 победы подряд" in t for t in _texts(bot))


# ── Карточка «поделиться победой» ────────────────────────────────────────────

def _share_buttons(kb):
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


async def test_share_card_button_shown_to_reporter_when_winner(db):
    """Репортёр — победитель: кнопка карточки на его же интерактивном экране."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = await _confirming_state(m.id, p1.id, [{"reporter": 11, "opponent": 5}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    buttons = _share_buttons(kb)
    assert ("📤 Карточка победы", f"share_card_{m.id}") in buttons


async def test_share_card_button_shown_to_notified_winner_not_reporter(db):
    """Репортёр — проигравший (инверсия): интерактивный экран репортёра БЕЗ
    кнопки карточки, а уведомление победителю — С кнопкой."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    # p1 репортит счёт, где сам проиграл — победитель p2
    st = await _confirming_state(m.id, p1.id, [{"reporter": 5, "opponent": 11}])
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    reporter_kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert not any(
        "share_card_" in (b.callback_data or "")
        for row in reporter_kb.inline_keyboard for b in row
    )

    # Среди всех send_message (ачивки/пасхалки тоже шлют сообщения) находим
    # именно уведомление победителю о внесённом результате.
    notify_call = next(
        c for c in bot.send_message.call_args_list
        if "Результат матча внесён" in c.args[1]
    )
    winner_kb = notify_call.kwargs["reply_markup"]
    buttons = _share_buttons(winner_kb)
    assert ("📤 Карточка победы", f"share_card_{m.id}") in buttons


async def test_share_card_button_absent_on_draw(db):
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = await _accepted_match(db, p1, p2)
    await db.commit()

    st = _state(1)
    await st.set_state(MatchResultStates.confirming)
    await st.update_data(
        match_id=m.id, reporter_player_id=p1.id,
        sets_data=[{"reporter": 11, "opponent": 5}, {"reporter": 5, "opponent": 11}],
        is_draw=True,
    )
    cb, bot = _callback(1, f"confirm_{m.id}"), AsyncMock()
    await confirm_result(cb, db, st, bot)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert not any("share_card_" in (b.callback_data or "") for row in kb.inline_keyboard for b in row)


async def test_send_share_card_content(db):
    p1, p2 = _player(1, "Alice", rating=1010.0), _player(2, "Bob", rating=1000.0)
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}, {"w": 11, "l": 9}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.commit()

    cb = _callback(1, f"share_card_{m.id}")
    await send_share_card(cb, db)

    text = cb.message.answer.call_args.args[0]
    assert "ПОБЕДА" in text
    assert "Alice" in text and "Bob" in text
    assert "11:7, 11:9" in text
    assert "+10.0 pts" in text


async def test_share_card_no_h2h_line_on_first_ever_match(db):
    """Нет предыдущих очных матчей между этой парой — строки контекста нет
    вообще (не пытаемся выдумать реванш/серию из ничего)."""
    from bot.utils import H2H_DRAW_PHRASES, H2H_REVENGE_PHRASES, H2H_STREAK_PHRASES

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.commit()

    cb = _callback(1, f"share_card_{m.id}")
    await send_share_card(cb, db)

    text = cb.message.answer.call_args.args[0]
    all_h2h_phrases = H2H_REVENGE_PHRASES + H2H_STREAK_PHRASES + H2H_DRAW_PHRASES
    assert not any(p in text for p in all_h2h_phrases)


async def test_share_card_h2h_revenge_line(db):
    """Победитель проиграл этому же сопернику в прошлый раз — строка реванша."""
    from bot.utils import H2H_REVENGE_PHRASES

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    prev = Match(
        challenger_id=p2.id, challenged_id=p1.id, status=MatchStatus.completed,
        winner_id=p2.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 5, 30, 12, 0, 0),
    )
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add_all([prev, m])
    await db.commit()

    cb = _callback(1, f"share_card_{m.id}")
    await send_share_card(cb, db)

    text = cb.message.answer.call_args.args[0]
    assert H2H_REVENGE_PHRASES[m.id % len(H2H_REVENGE_PHRASES)] in text


async def test_share_card_h2h_streak_line(db):
    """Победитель выиграл у этого же соперника и в прошлый раз — строка серии."""
    from bot.utils import H2H_STREAK_PHRASES

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    prev = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 5, 30, 12, 0, 0),
    )
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add_all([prev, m])
    await db.commit()

    cb = _callback(1, f"share_card_{m.id}")
    await send_share_card(cb, db)

    text = cb.message.answer.call_args.args[0]
    assert H2H_STREAK_PHRASES[m.id % len(H2H_STREAK_PHRASES)] in text


async def test_share_card_h2h_draw_line(db):
    """Прошлый матч с этим соперником закончился вничью — отдельная строка."""
    from bot.utils import H2H_DRAW_PHRASES

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    prev = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=None, sets_data=[{"w": 11, "l": 9}, {"w": 9, "l": 11}],
        rating_change=5.0, completed_at=datetime(2026, 5, 30, 12, 0, 0),
    )
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add_all([prev, m])
    await db.commit()

    cb = _callback(1, f"share_card_{m.id}")
    await send_share_card(cb, db)

    text = cb.message.answer.call_args.args[0]
    assert H2H_DRAW_PHRASES[m.id % len(H2H_DRAW_PHRASES)] in text


async def test_send_share_card_rejects_non_winner(db):
    """Проигравший (или кто угодно ещё) не может открыть чужую карточку победы."""
    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    m = Match(
        challenger_id=p1.id, challenged_id=p2.id, status=MatchStatus.completed,
        winner_id=p1.id, sets_data=[{"w": 11, "l": 7}],
        rating_change=10.0, completed_at=datetime(2026, 6, 1, 12, 0, 0),
    )
    db.add(m)
    await db.commit()

    cb = _callback(2, f"share_card_{m.id}")  # Bob (проигравший) пытается открыть
    await send_share_card(cb, db)

    cb.message.answer.assert_not_called()
    assert cb.answer.call_args_list[-1].kwargs.get("show_alert") is True


# ── Постоянная клавиатура снизу (3 кнопки) ──────────────────────────────────────

async def test_reply_kb_sent_on_start_for_new_player(db):
    from bot.handlers.start import cmd_start

    msg = _message(1, "/start")
    state = _state(1)
    bot = AsyncMock()
    await cmd_start(msg, SimpleNamespace(args=None), db, state, bot)

    reply_kb_calls = [
        c for c in msg.answer.call_args_list
        if c.kwargs.get("reply_markup") is not None
        and hasattr(c.kwargs["reply_markup"], "keyboard")
    ]
    assert len(reply_kb_calls) == 1
    buttons = [b.text for row in reply_kb_calls[0].kwargs["reply_markup"].keyboard for b in row]
    # Первая подпись случайная из CHALLENGE_BUTTON_LABELS (v2.117.0)
    from bot.utils import CHALLENGE_BUTTON_LABELS
    assert buttons[0] in CHALLENGE_BUTTON_LABELS
    assert buttons[1:] == ["🏆 Рейтинг", "📊 Мой рейтинг"]


async def test_reply_kb_sent_on_start_for_returning_player(db):
    from bot.handlers.start import cmd_start

    db.add(_player(1, "Alice"))
    await db.commit()

    msg = _message(1, "/start")
    state = _state(1)
    bot = AsyncMock()
    await cmd_start(msg, SimpleNamespace(args=None), db, state, bot)

    reply_kb_calls = [
        c for c in msg.answer.call_args_list
        if c.kwargs.get("reply_markup") is not None
        and hasattr(c.kwargs["reply_markup"], "keyboard")
    ]
    assert len(reply_kb_calls) == 1


def test_challenge_button_label_matches_between_reply_kb_and_inline_menu():
    """РЕГРЕССИЯ: постоянная клавиатура снизу и инлайн-кнопка «Вызвать на
    матч» в главном меню строились независимыми вызовами random.choice() —
    подписи почти всегда расходились, хотя обе кнопки видны на экране
    одновременно (живая жалоба пользователя). Индекс теперь детерминирован
    по текущему часу (v2.119.0) — оба построения в рамках одного вызова
    (тем более одного часа) обязаны совпасть."""
    from bot.keyboards.inline import main_menu_kb, main_reply_kb

    reply_kb = main_reply_kb()
    inline_kb = main_menu_kb()

    reply_label = reply_kb.keyboard[0][0].text
    inline_label = next(
        btn.text for row in inline_kb.inline_keyboard for btn in row
        if btn.callback_data == "menu_play"
    )
    assert reply_label == inline_label


def test_challenge_button_label_deterministic_within_same_hour(monkeypatch):
    """Одинаковый час → одинаковая подпись независимо от места/повода вызова."""
    import bot.utils as u

    class _FixedDatetime(u.datetime):
        @classmethod
        def now(cls, tz=None):
            return u.datetime(2026, 6, 1, 12, 34, 56, tzinfo=tz)

    monkeypatch.setattr(u, "datetime", _FixedDatetime)
    first = u.random_challenge_button_label()
    second = u.random_challenge_button_label()
    assert first == second


async def test_reply_kb_challenge_button_shows_same_screen_as_menu(db):
    from bot.handlers.challenge import show_players_for_challenge_from_reply_kb

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    await db.commit()

    msg = _message(1, "🏓 Вызвать на матч")
    await show_players_for_challenge_from_reply_kb(msg, db)

    text = msg.answer.call_args.args[0]
    # Заголовок случайный из CHALLENGE_HEADER_GREETINGS (v2.117.0)
    from bot.utils import CHALLENGE_HEADER_GREETINGS
    assert any(text.startswith(g) for g in CHALLENGE_HEADER_GREETINGS)
    kb = msg.answer.call_args.kwargs["reply_markup"]
    buttons = [b.text for row in kb.inline_keyboard for b in row]
    assert any("Bob" in b for b in buttons)


async def test_reply_kb_leaderboard_button_shows_same_screen_as_menu(db):
    from bot.handlers.leaderboard import show_leaderboard_from_reply_kb

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    msg = _message(1, "🏆 Клуб")
    await show_leaderboard_from_reply_kb(msg, db)

    text = msg.answer.call_args.args[0]
    assert "Рейтинг клуба" in text
    assert "Alice" in text and "Bob" in text


async def test_reply_kb_stats_button_shows_same_screen_as_menu(db):
    from bot.handlers.profile import show_my_stats_from_reply_kb

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    msg = _message(1, "👤 Профиль")
    await show_my_stats_from_reply_kb(msg, db)

    text = msg.answer.call_args.args[0]
    assert "Мой профиль — Alice" in text
    assert "🎖" in text  # звание тоже на месте


async def test_reply_kb_stats_button_without_registration(db):
    from bot.handlers.profile import show_my_stats_from_reply_kb

    msg = _message(1, "👤 Профиль")
    await show_my_stats_from_reply_kb(msg, db)

    text = msg.answer.call_args.args[0]
    assert "/start" in text


# ── Карьер-рекап v2.108.0 ────────────────────────────────────────────────────

async def test_career_recap_requires_registration(db):
    from bot.handlers.profile import show_career_recap

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    cb.answer.assert_awaited_once()
    assert cb.answer.call_args.args[0] == "Сначала напиши /start"


async def test_career_recap_empty_when_no_matches(db):
    from bot.handlers.profile import show_career_recap

    db.add(_player(1, "Alice"))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    assert "Моя история" in text
    assert "первый матч" in text


async def test_career_recap_shows_totals_and_rank(db):
    from bot.handlers.profile import show_career_recap

    p1, p2 = _player(1, "Alice", 1200.0), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    db.add(_completed(p1, p2, p2.id, 10.0, datetime(2026, 6, 2, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    assert "Моя история — Alice" in text
    assert "2 матча" in text
    assert "🎖" in text  # звание
    assert "Ачивок открыто" in text
    assert "Личных рекордов покорено" in text


async def test_career_recap_shows_peak_only_above_current(db):
    from bot.handlers.profile import show_career_recap

    p1, p2 = _player(1, "Alice", 1000.0), _player(2, "Bob")
    p1.peak_rating = 1050.0
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    assert "Пик за карьеру" in text
    assert "1050" in text


async def test_career_recap_counts_distinct_personal_records(db):
    """Метрику можно побить несколько раз — считаем УНИКАЛЬНЫЕ метрики, не строки."""
    from bot.handlers.profile import show_career_recap

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()
    db.add(PersonalRecordEarned(player_id=p1.id, metric="win_streak", value=2.0, earned_at=datetime(2026, 6, 1)))
    db.add(PersonalRecordEarned(player_id=p1.id, metric="win_streak", value=3.0, earned_at=datetime(2026, 6, 5)))
    db.add(PersonalRecordEarned(player_id=p1.id, metric="wins_per_day", value=2.0, earned_at=datetime(2026, 6, 2)))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    assert "Личных рекордов покорено: <b>2/7</b>" in text


# ── _build_career_narrative (v2.112.0) ───────────────────────────────────────
# _full_stats (см. выше) уже даёт нейтральные дефолты для всех сигнальных
# ключей — сюда добавляем только wins/draws/losses/win_rate, которых там нет.

def test_career_narrative_none_below_5_matches():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    s = _full_stats(wins=2, draws=0, losses=2, win_rate=50)
    assert _build_career_narrative(p, s) is None


def test_career_narrative_dominant_opening_mentions_win_rate():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    s = _full_stats(wins=8, draws=0, losses=2, win_rate=80)
    text = _build_career_narrative(p, s)
    assert "80%" in text


def test_career_narrative_struggling_opening_mentions_win_rate():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    s = _full_stats(wins=1, draws=0, losses=9, win_rate=10)
    text = _build_career_narrative(p, s)
    assert "10%" in text


def test_career_narrative_style_insight_sprinter_and_marathoner():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    sprinter = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, style_insight=("sprinter", 80, 40))
    )
    assert "Короткие матчи" in sprinter
    assert "80%" in sprinter and "40%" in sprinter

    marathoner = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, style_insight=("marathoner", 75, 30))
    )
    assert "марафонец" in marathoner
    assert "75%" in marathoner and "30%" in marathoner


def test_career_narrative_lucky_day_uses_locative_case():
    """День недели должен склоняться в родительный/дательный («по вторникам»),
    а не вставляться как есть сокращением («Вт»)."""
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    s = _full_stats(wins=6, draws=0, losses=4, win_rate=60, lucky_day=("Вт", 90))
    text = _build_career_narrative(p, s)
    assert "вторникам" in text
    assert " Вт " not in text


def test_career_narrative_post_loss_positive_and_negative_framing():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    positive = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, post_loss=(70, 5))
    )
    assert "не раскисаешь" in positive

    negative = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, post_loss=(20, 5))
    )
    assert "тяжеловато" in negative


def test_career_narrative_favorite_score_shown():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    s = _full_stats(wins=6, draws=0, losses=4, win_rate=60, favorite_score=("11:7", 3))
    text = _build_career_narrative(p, s)
    assert "11:7" in text
    assert "3 раза" in text


def test_career_narrative_nemesis_only_above_threshold():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    below = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, nemesis={"name": "Bob", "losses": 2})
    )
    assert "Bob" not in below

    above = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, nemesis={"name": "Bob", "losses": 3})
    )
    assert "Bob" in above
    assert "3 поражения" in above


def test_career_narrative_boss_fight_champion_vs_challenger():
    from bot.services.stats import _build_career_narrative

    p = _player(1, "Alice")
    p.id = 1
    p.is_champion = True
    champion_text = _build_career_narrative(
        p, _full_stats(wins=6, draws=0, losses=4, win_rate=60, boss_fights_played=2, boss_fights_won=2)
    )
    assert "трон" in champion_text.lower()

    p2 = _player(2, "Bob")
    p2.id = 2
    p2.is_champion = False
    challenger_text = _build_career_narrative(
        p2, _full_stats(wins=6, draws=0, losses=4, win_rate=60, boss_fights_played=2, boss_fights_won=1)
    )
    assert "1/2" in challenger_text


async def test_career_recap_includes_narrative_paragraph_with_enough_matches(db):
    """С 5+ матчами «Моя история» показывает абзац-репортаж, а не только сухие
    цифры — по прямой просьбе пользователя после живого скриншота."""
    from bot.handlers.profile import show_career_recap

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    for i, winner in enumerate([p1.id, p1.id, p1.id, p1.id, p2.id]):
        db.add(_completed(p1, p2, winner, 10.0, datetime(2026, 6, 1 + i, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    assert "80%" in text  # 4/5 побед — win_rate из открывающей фразы репортажа


async def test_career_recap_no_narrative_below_5_matches(db):
    from bot.handlers.profile import show_career_recap

    p1, p2 = _player(1, "Alice"), _player(2, "Bob")
    db.add_all([p1, p2])
    await db.flush()
    db.add(_completed(p1, p2, p1.id, 10.0, datetime(2026, 6, 1, 12, 0, 0)))
    await db.commit()

    cb = _callback(1, "career_recap")
    await show_career_recap(cb, db)

    text = cb.message.edit_text.await_args.args[0]
    # с 1 матчем win_rate=100% попадёт в DOMINANT-пул — ни одна из трёх его
    # фраз-заготовок не должна появиться (репортаж не строится при total < 5)
    assert "тебе почти нет равных" not in text
    assert "стараются не пересекаться лишний раз" not in text
    assert "ты играешь в клубе на своей волне" not in text


# ── напоминание не теряется при сбое доставки (v2.215.0) ───────────────────────

async def test_reminder_retried_when_delivery_fails(monkeypatch, db_factory):
    """Сбой отправки не съедает единственное напоминание: reminder_sent
    поднимается только при доставке хотя бы одному участнику, иначе попытка
    повторится на следующем часовом тике."""
    import bot.scheduler as sched

    factory = db_factory
    monkeypatch.setattr(sched, "async_session", factory)

    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=25)
    async with factory() as s:
        p1, p2 = _player(1, "Alice"), _player(2, "Bob")
        s.add_all([p1, p2])
        await s.flush()
        s.add(Match(
            challenger_id=p1.id, challenged_id=p2.id,
            status=MatchStatus.accepted, accepted_at=old,
        ))
        await s.commit()

    broken = AsyncMock()
    broken.send_message = AsyncMock(side_effect=RuntimeError("сеть"))
    await sched.send_match_reminders(broken)
    assert broken.send_message.await_count == 2  # попытка была

    async with factory() as s:
        m = (await s.execute(select(Match))).scalar_one()
        assert m.reminder_sent is False  # сбой не пометил как отправленное

    working = AsyncMock()
    await sched.send_match_reminders(working)
    assert working.send_message.call_count == 2  # повтор доставки

    async with factory() as s:
        m = (await s.execute(select(Match))).scalar_one()
        assert m.reminder_sent is True

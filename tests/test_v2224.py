"""Сценарии повседневной игры."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from bot.db.models import MatchStatus
from bot.handlers.challenge import _build_challenge_screen
from bot.handlers.leaderboard import _build_leaderboard_screen
from bot.handlers.match_result import confirm_result, edit_result, process_set_score
from bot.handlers.notifications import NOTIFICATIONS_TEXT
from bot.states.states import MatchResultStates
from bot.utils import msk_day_start
from bot.webapp.api import _last_session, notifications_payload, player_payload
from tests.conftest import _callback, _completed, _player
from tests.test_handlers import _accepted_match, _message, _prep_input_state


async def players(db):
    a, b = _player(1, "A"), _player(2, "<B>")
    db.add_all([a, b])
    await db.flush()
    return a, b


async def form(db, score="11:7 9:11 11:5"):
    a, b = await players(db)
    m = await _accepted_match(db, a, b)
    st = await _prep_input_state(m.id)
    msg = _message(1, score)
    await process_set_score(msg, st, db)
    return m, st, msg


def button(data):
    cb = _callback(1, data)
    cb.message.message_id = 999
    return cb


async def test_swap_preview_and_confirm_once(db):
    m, st, msg = await form(db)
    assert "Соперник: &lt;B&gt;" in msg.answer.call_args.args[0]
    cb = button(f"swap_{m.id}")
    await edit_result(cb, st, db)
    assert "7:11  11:9  5:11" in cb.message.edit_text.call_args.args[0]
    assert m.status == MatchStatus.accepted
    before = await st.get_data()
    await confirm_result(button(f"confirm_{m.id}"), db, st, AsyncMock())
    assert m.winner_id == m.challenged_id and m.challenger_delta == 0
    assert m.challenged_delta == m.rating_change > 0
    await st.set_data(before)
    await confirm_result(button(f"confirm_{m.id}"), db, st, AsyncMock())
    await db.refresh(m, ['challenged'])
    assert m.challenged.rating == 1000 + m.rating_change


async def test_edit_one_preserves_others_and_recalculates_draw(db):
    m, st, _ = await form(db, "11:7 11:8")
    cb = button(f"redo_{m.id}")
    await edit_result(cb, st, db)
    assert "Какую партию" in cb.message.edit_text.call_args.args[0]
    await edit_result(button(f"fix_{m.id}_1"), st, db)
    for invalid in ("11:10", "9:9", "11:5 11:4", " "):
        await process_set_score(_message(1, invalid), st, db)
        assert (await st.get_data())["editing"] == 1
    msg = _message(1, "8-11")
    await process_set_score(msg, st, db)
    assert "11:7  8:11" in msg.answer.call_args.args[0]
    assert (await st.get_data())["is_draw"]
    assert m.status == MatchStatus.accepted
    await confirm_result(button(f"confirm_{m.id}"), db, st, AsyncMock())
    assert m.status == MatchStatus.completed and m.winner_id is None
    assert m.challenged_delta == m.challenger_delta == 0


async def test_edit_boss_draw_requires_decider(db):
    m, st, _ = await form(db, "11:7 11:8")
    m.is_boss_fight = True
    await edit_result(button(f"fix_{m.id}_0"), st, db)
    msg = _message(1, "7:11")
    await process_set_score(msg, st, db)
    assert "решающую" in msg.answer.call_args.args[0]
    assert await st.get_state() == MatchResultStates.entering_set_score.state
    assert len((await st.get_data())["sets_data"]) == 2


async def test_back_restart_and_stale_buttons(db):
    m, st, _ = await form(db)
    old = (await st.get_data())["sets_data"]
    for cb in (button("swap_9999"), _callback(1, f"swap_{m.id}"), button(f"fix_{m.id}_99")):
        await edit_result(cb, st, db)
        cb.message.edit_text.assert_not_called()
    await edit_result(button(f"fix_{m.id}_0"), st, db)
    await edit_result(button(f"review_{m.id}"), st, db)
    assert (await st.get_data())["sets_data"] == old
    await edit_result(button(f"restart_{m.id}"), st, db)
    assert (await st.get_data())["sets_data"] == []


async def test_daily_moscow_and_floor(db):
    a, b = await players(db)
    db.add(_completed(a, b, b.id, 12, msk_day_start() - timedelta(seconds=1)))
    m = _completed(a, b, a.id, 7.5, msk_day_start())
    m.challenged_delta = -1.5
    db.add(m)
    await db.commit()
    text, _ = await _build_leaderboard_screen(db, 1)
    assert "🟢 +7.5" in text and "🔴 −1.5" in text


async def test_last_opponent_unique_and_not_busy(db):
    a, b = await players(db)
    c = _player(3, "C")
    db.add_all([c, _completed(b, a, b.id, 5, msk_day_start())])
    await db.commit()
    title, kb = await _build_challenge_screen(db, 1)
    assert "Кого вызываем?" in title
    buttons = [x for row in kb.inline_keyboard for x in row]
    assert "Последний соперник" in buttons[0].text
    assert sum(x.callback_data == f"challenge_{b.id}" for x in buttons) == 1
    await _accepted_match(db, b, c)
    _, kb = await _build_challenge_screen(db, 1)
    assert not any("Последний соперник" in x.text for row in kb.inline_keyboard for x in row)


@pytest.mark.parametrize("gap", [60, 61])
async def test_session_boundary_private_and_draw(db, gap):
    a, b = await players(db)
    now = msk_day_start()
    loss = _completed(a, b, b.id, 7, now - timedelta(minutes=gap))
    loss.challenger_delta = 0
    draw = _completed(a, b, None, 2, now)
    db.add_all([loss, draw])
    await db.commit()
    own = (await player_payload(db, a, a))["session"]
    assert (await player_payload(db, a, b))["session"] is None
    if gap == 61:
        assert own is None
    else:
        assert "1 ничья" in own["summary"]
        assert "998.0 → 1000.0" in own["lines"][0]
        assert "<B>" in own["lines"][-1]
        assert len(own["matches"]) == 2


async def test_session_streak_largest_and_no_losses(db):
    a, b = await players(db)
    group = [_completed(a, b, a.id, 5, msk_day_start() - timedelta(minutes=n)) for n in (0, 40, 80, 145)]
    for m in group:
        m.challenged = b
    group[1].sets_data = [{"w": 11, "l": 1}]
    data = _last_session(group, a)
    assert "3 победы" in data["lines"][2]
    assert "11:1" in data["lines"][-1]
    assert len(data["matches"]) == 3


def test_schedule_in_both_clients():
    payload = notifications_payload(_player(1, "A"))
    for item in payload["items"]:
        assert item["schedule"] in NOTIFICATIONS_TEXT
    assert "21:30" in payload["note"] and "московское" in payload["note"]


async def test_migrate_old_scores_twice(monkeypatch, tmp_path):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from bot.db import database
    from bot.db.models import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    monkeypatch.setattr(database, "engine", engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE matches DROP COLUMN challenger_delta"))
        await conn.execute(text("ALTER TABLE matches DROP COLUMN challenged_delta"))
        await conn.execute(text("INSERT INTO matches (challenger_id, challenged_id, status, rating_change,"
                                " reminder_sent, is_boss_fight) VALUES (1, 2, 'completed', 7, 0, 0)"))
    await database._migrate_db()
    await database._migrate_db()
    async with engine.begin() as conn:
        row = (await conn.execute(text("SELECT rating_change, challenger_delta, challenged_delta FROM matches"))).one()
        assert tuple(row) == (7, None, None)
    await engine.dispose()

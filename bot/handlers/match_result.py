import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from functools import partial
from html import escape as h

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import and_, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.models import ChampionReign, Match, MatchStatus, Player
from bot.keyboards.inline import after_set_kb, back_to_menu_kb, main_menu_kb, rematch_kb
from bot.phrases import (
    EGG_CLEAN_SWEEP,
    EGG_COMEBACK,
    EGG_DEUCE_DECIDER,
    EGG_FIRST_LOSS,
    EGG_FLAWLESS,
    EGG_FRIDAY_EVENING,
    EGG_LOSS_STREAK_3,
    EGG_NIGHT,
    EGG_QUICK_REMATCH,
    EGG_REVENGE,
    EGG_SHUTOUT,
    EGG_WEEKEND,
)
from bot.services.achievements import (
    _career_points_and_sets,
    check_boss_fight_challenger_defeat_achievement,
    check_boss_fight_defense_achievement,
    check_boss_fight_fortress_achievement,
    check_boss_fight_guard_change_achievement,
    check_chance_blown_achievement,
    check_draw_achievements,
    check_loss_achievements,
    check_win_achievements,
    notify_new_achievements,
    record_achievements_earned,
)
from bot.services.club_records import Snapshot, send_record_pings, snapshot_club_records
from bot.services.personal_records import (
    check_personal_records_on_draw,
    check_personal_records_on_loss,
    check_personal_records_on_win,
)
from bot.services.rating import calculate_draw_rating_change, calculate_rating_change
from bot.services.validation import validate_set_score
from bot.states.states import MatchResultStates
from bot.utils import (
    CHAMPION_OVERTAKE_COOLDOWN,
    NEWCOMER_THRESHOLD,
    StandingRow,
    _stable_pool_index,
    cb_data,
    cb_msg,
    get_career_matches,
    get_challenger,
    get_champion,
    get_h2h_matches,
    get_player,
    match_report,
    msg_user,
    msk_day_start,
    msk_hour_and_weekday,
    notify_all_players,
    pluralize_days,
    previous_h2h_line,
    ranking_block,
    rating_tenths,
    safe_send,
    snapshot_ranks,
    snapshot_standings,
    try_transfer_champion,
)
from bot.webapp.config import webapp_link

logger = logging.getLogger(__name__)

router = Router()

# ── Константы рейтинговой системы ─────────────────────────────────────────────
# NEWCOMER_THRESHOLD (порог новичок/ветеран, он же порог права на босс-файт) — в utils.py
NEWCOMER_FLOOR = 1000.0   # пол рейтинга для новичков (<15 матчей)
VETERAN_FLOOR = 900.0     # пол рейтинга для ветеранов (15+ матчей)
NEWCOMER_BONUS = 1.2      # бонус к победам новичка
REPEAT_MIN = 0.5          # минимальный множитель за повтор
MAX_SETS = 10             # максимальное число партий в матче

# ── Мгновенные вехи по матчам/очкам за карьеру (v2.110.0) ─────────────────────
# НЕ ачивки — разовый мгновенный пинг сразу после матча на круглых цифрах,
# отдельно от постоянной коллекции достижений. Круглые числа, которые уже
# празднует своя ачивка (500/1000 матчей — «Стахановец»/«Суперстар»; 4000/8000/
# 12000 очков — «Копил по очку»/«Крепкий середняк»/«Нафармил очков»), намеренно
# пропускаются — иначе одно и то же событие поздравлялось бы дважды подряд.

MATCH_MILESTONE_STEP = 100
POINTS_MILESTONE_STEP = 500
_MATCH_MILESTONE_SKIP = {500, 1000}
_POINTS_MILESTONE_SKIP = {4000, 8000, 12000}

MATCH_MILESTONE_PHRASES = [
    "Ты либо очень любишь теннис, либо не любишь работать.",
    "Ещё чуть-чуть и придётся вписывать это в трудовую книжку.",
    "Стол уже узнаёт твои шаги.",
    "Хорошо что у нас нет HR.",
    "Продуктивность отдела упала, зато рейтинг вырос.",
    "Это уже не хобби, это вторая работа.",
    "Число матчей растёт быстрее квартальных показателей.",
    "Легенда стола продолжает писать историю.",
]

POINTS_MILESTONE_PHRASES = [
    "Очков больше, чем в KPI на квартал.",
    "Каждое очко в копилку новых достижений.",
    "Такими темпами скоро придётся вести бухгалтерию очков.",
    "Число на табло растёт быстрее курса доллара.",
    "Выпьем за ваше здоровье и за моё очко.",
    "Ты играешь или очки майнишь?",
    "Такой актив даже в резюме можно вписать.",
    "Ещё немного — и попросишь премию за очки.",
]


async def _check_and_send_milestones(session: AsyncSession, bot: Bot, player: Player, match: Match) -> None:
    """Проверяет и шлёт мгновенный пинг на круглых вехах по матчам (каждые 100)
    и очкам за карьеру (каждые 500) — для ОБОИХ участников любого матча
    (победа/поражение/ничья одинаково растят оба счётчика). match — только что
    завершённый (нужен для points_this_match — очки, набранные именно в нём, с
    перспективы player, чтобы вычислить points ДО матча и поймать пересечение
    границы 500, а не только точное попадание в неё)."""
    matches = await get_career_matches(session, player.id)
    total = len(matches)
    points, _sets_won, _points_conceded = _career_points_and_sets(matches, player.id)

    if total % MATCH_MILESTONE_STEP == 0 and total not in _MATCH_MILESTONE_SKIP:
        idx = (total // MATCH_MILESTONE_STEP - 1) % len(MATCH_MILESTONE_PHRASES)
        await safe_send(
            bot,
            player.telegram_id,
            f"🎯 <b>{total}-й матч в клубе!</b>\n{MATCH_MILESTONE_PHRASES[idx]}",
        )

    points_this_match = 0
    if match.sets_data:
        i_am_ch = match.challenger_id == player.id
        i_am_winner = match.winner_id == player.id
        i_am_favored = i_am_ch if match.winner_id is None else i_am_winner
        for s in match.sets_data:
            points_this_match += s["w"] if i_am_favored else s["l"]
    points_before = points - points_this_match
    if points // POINTS_MILESTONE_STEP != points_before // POINTS_MILESTONE_STEP:
        milestone = (points // POINTS_MILESTONE_STEP) * POINTS_MILESTONE_STEP
        if milestone > 0 and milestone not in _POINTS_MILESTONE_SKIP:
            idx = (milestone // POINTS_MILESTONE_STEP - 1) % len(POINTS_MILESTONE_PHRASES)
            await safe_send(
                bot,
                player.telegram_id,
                f"💰 <b>{milestone} очков за карьеру!</b>\n{POINTS_MILESTONE_PHRASES[idx]}",
            )
BOSS_FIGHT_MULT = 2.0     # множитель дельты в босс-файте


def _fmt_delta(d: float) -> str:
    """Форматирует дельту рейтинга: +8.5 или -3.2"""
    return f"+{d}" if d >= 0 else str(d)


async def _send_quiet(bot: Bot, chat_id: int, text: str) -> bool:
    """Пасхалки и личные рекорды — без звука (v2.212.0): сообщение остаётся в чате,
    но телефон не пищит на каждую фразу после матча."""
    return await safe_send(bot, chat_id, text, disable_notification=True)


async def _send_personal_records(bot: Bot, player: Player, messages: list[str]) -> None:
    """Отправляет игроку сработавшие личные рекорды (bot/services/personal_records.py)
    одним сообщением без звука (v2.212.0; раньше — по сообщению на рекорд, до пяти
    за матч). Один рекорд — его текст как есть, несколько — под общей шапкой."""
    if not messages:
        return
    gap = chr(10) * 2
    text = messages[0] if len(messages) == 1 else "💎 <b>Личные рекорды</b>" + gap + gap.join(messages)
    await _send_quiet(bot, player.telegram_id, text)


def _pick_egg(pool: list[str], match_id: int, salt: str) -> str:
    """Фраза пасхалки из пула (v2.153.0): индекс стабилен по номеру матча и разный у
    разных пасхалок (соль), чтобы две пасхалки одного матча не выпадали «синхронно»."""
    return pool[_stable_pool_index(match_id, salt, len(pool))]


async def _collect_egg_context(
    session: AsyncSession,
    winner: Player,
    loser: Player,
    final_sets: list[dict],
    match_id: int,
    old_winner_rating: float,
    old_loser_rating: float,
    h2h_matches: list[Match],
    completed_at: datetime | None = None,
) -> dict:
    """Собирает все данные для пасхалок из БД. Возвращает контекст.

    h2h_matches — завершённые матчи winner/loser ДО текущего (desc по
    completed_at), уже загруженные вызывающим через bot.utils.get_h2h_matches()
    — раньше здесь были ещё 2 отдельных запроса за той же историей.
    """

    # ── Матчи победителя ─────────────────────────────────────────────────────
    w_r = await session.execute(
        select(Match)
        .where(
            or_(Match.challenger_id == winner.id, Match.challenged_id == winner.id),
            Match.status == MatchStatus.completed,
        )
        .order_by(desc(Match.completed_at))
    )
    w_matches = w_r.scalars().all()

    previous_wins = sum(1 for m in w_matches if m.winner_id == winner.id and m.id != match_id)
    streak = 0
    for m in w_matches:
        if m.winner_id == winner.id:
            streak += 1
        else:
            break

    loss_streak_before = 0
    for m in w_matches:
        if m.id == match_id:
            continue
        if m.winner_id is not None and m.winner_id != winner.id:
            loss_streak_before += 1
        else:
            break

    # ── H2H: первая кровь и реванш ───────────────────────────────────────────
    first_blood = not any(m.winner_id == winner.id for m in h2h_matches)
    revenge = bool(h2h_matches) and h2h_matches[0].winner_id == loser.id

    # ── Трон взят в этом матче ───────────────────────────────────────────────
    # «Первое место» — это чемпион (Player.is_champion), а не лидер по очкам: обгон
    # чемпиона по рейтингу трон не даёт, его отдаёт только победа в босс-файте.
    # Перенос трона открывает правление ровно в момент завершения матча
    # (try_transfer_champion(at=match.completed_at)), по нему и узнаём, что трон
    # перешёл именно сейчас: защита трона и обычные матчи чемпиона правление не открывают.
    took_throne = False
    if completed_at is not None:
        reign_r = await session.execute(
            select(ChampionReign.id).where(
                ChampionReign.player_id == winner.id,
                ChampionReign.ended_at.is_(None),
                ChampionReign.started_at == completed_at,
            )
        )
        took_throne = reign_r.first() is not None

    # ── Матчи проигравшего ───────────────────────────────────────────────────
    l_r = await session.execute(
        select(Match)
        .where(
            or_(Match.challenger_id == loser.id, Match.challenged_id == loser.id),
            Match.status == MatchStatus.completed,
        )
        .order_by(desc(Match.completed_at))
    )
    l_matches = l_r.scalars().all()

    loss_streak = 0
    for m in l_matches:
        if m.winner_id is not None and m.winner_id != loser.id:
            loss_streak += 1
        else:
            break

    prev_losses = sum(
        1 for m in l_matches
        if m.winner_id is not None and m.winner_id != loser.id and m.id != match_id
    )

    return {
        # факты матча
        "flawless":          any(s["l"] == 0 for s in final_sets),
        "clean_sweep":       len(final_sets) >= 2 and all(s["w"] > s["l"] for s in final_sets),
        "shutout":           all(s["l"] == 0 for s in final_sets),
        "deuce_decider":     final_sets[-1]["w"] >= 12 and final_sets[-1]["w"] - final_sets[-1]["l"] == 2,
        "comeback":          len(final_sets) >= 3 and final_sets[0]["w"] < final_sets[0]["l"],
        "marathon":          len(final_sets) >= 5,
        "old_winner_rating": old_winner_rating,
        "old_loser_rating":  old_loser_rating,
        "match_id":          match_id,
        # победитель
        "previous_wins":     previous_wins,
        "streak":            streak,
        "loss_streak_before": loss_streak_before,
        "first_blood":       first_blood,
        "revenge":           revenge,
        "took_throne":       took_throne,
        "winner_total":      len(w_matches),
        # проигравший
        "loss_streak":       loss_streak,
        "prev_losses":       prev_losses,
        "loser_total":       len(l_matches),
    }


async def _send_winner_eggs(bot: Bot, winner: Player, loser: Player, ctx: dict) -> None:
    """Отправляет пасхалки победителю."""

    async def _msg(text: str, **kw) -> None:
        await _send_quiet(bot, winner.telegram_id, text)

    mid = ctx.get("match_id", 0)
    if ctx["flawless"]:
        await _msg(_pick_egg(EGG_FLAWLESS, mid, "egg_flawless"))
    if ctx["clean_sweep"]:
        await _msg(_pick_egg(EGG_CLEAN_SWEEP, mid, "egg_clean_sweep"))
    if ctx["shutout"]:
        await _msg(_pick_egg(EGG_SHUTOUT, mid, "egg_shutout"))
    if ctx["deuce_decider"]:
        await _msg(_pick_egg(EGG_DEUCE_DECIDER, mid, "egg_deuce"))
    if rating_tenths(winner.rating) % 500 == 0:
        await _msg(f"🎯 Ровно {round(winner.rating, 1)}. Как ты это подгадал?")

    # Серийная пасхалка (по приоритету)
    streak, previous_wins = ctx["streak"], ctx["previous_wins"]
    if previous_wins == 0:
        egg = "🎮 First kill"
    elif streak == 10:
        egg = "😤 Пососано нахуй"
    elif streak == 5:
        egg = "🔥 Я горяч нахуй"
    elif streak == 3:
        egg = "💪 Абать ты хорош"
    elif ctx["old_loser_rating"] - ctx["old_winner_rating"] >= 100:
        egg = "🤖 Аста лависта бэйби!"
    else:
        egg = None
    if egg:
        await _msg(egg)

    if ctx["revenge"]:
        await _msg(_pick_egg(EGG_REVENGE, mid, "egg_revenge"))
    if ctx["comeback"]:
        await _msg(_pick_egg(EGG_COMEBACK, mid, "egg_comeback"))
    if ctx["took_throne"]:
        await _msg("👑 Трон твой. Пока.")
    if ctx["first_blood"] and not ctx.get("career_first_win"):
        await _msg(f"🩸 Первая кровь — <b>{h(loser.display_name)}</b>")
    if ctx["loss_streak_before"] >= 3:
        await _msg("💪 Вылез из жопы")

    total = ctx["winner_total"]
    if total in range(25, 501, 25):
        milestone = (
            f"🤯 {total}-й матч. Дальше уже считать бессмысленно."
            if total == 500
            else f"🎯 Юбилей! Это твой <b>{total}-й</b> матч!"
        )
        await _msg(milestone)


async def _send_loser_eggs(
    bot: Bot, loser: Player, winner: Player, ctx: dict, old_loser_rating: float
) -> None:
    """Отправляет пасхалки проигравшему."""

    async def _msg(text: str, **kw) -> None:
        await _send_quiet(bot, loser.telegram_id, text)

    mid = ctx.get("match_id", 0)
    if ctx["prev_losses"] == 0:
        await _msg(_pick_egg(EGG_FIRST_LOSS, mid, "egg_first_loss"))
    if ctx["loss_streak"] == 3:
        await _msg(_pick_egg(EGG_LOSS_STREAK_3, mid, "egg_loss_streak"))
    if loser.rating < 1000.0 and ctx["loser_total"] >= NEWCOMER_THRESHOLD and old_loser_rating >= 1000.0:
        await _msg("🕳 Добро пожаловать на дно")

    total = ctx["loser_total"]
    if total in range(25, 501, 25):
        milestone = (
            f"🤯 {total}-й матч. Дальше уже считать бессмысленно."
            if total == 500
            else f"🎯 Юбилей! Это твой <b>{total}-й</b> матч!"
        )
        await _msg(milestone)


async def _send_time_based_eggs(
    bot: Bot, players: list[Player], completed_at: datetime, match_id: int = 0,
) -> None:
    """Пасхалки по времени завершения матча (ночь / выходной / вечер пятницы) —
    обоим участникам. Взаимоисключающие (приоритет сверху вниз), чтобы на один
    матч не сыпалось сразу несколько сообщений об одном и том же факте времени."""
    if completed_at is None:
        return
    hour, weekday = msk_hour_and_weekday(completed_at)
    if 0 <= hour < 6:
        text = _pick_egg(EGG_NIGHT, match_id, "egg_night")
    elif weekday >= 5:
        text = _pick_egg(EGG_WEEKEND, match_id, "egg_weekend")
    elif weekday == 4 and hour >= 18:
        text = _pick_egg(EGG_FRIDAY_EVENING, match_id, "egg_friday")
    else:
        return
    for p in players:
        await _send_quiet(bot, p.telegram_id, text)


async def _send_welcome_back_egg(
    bot: Bot, session: AsyncSession, players: list[Player], completed_at: datetime, match_id: int,
) -> None:
    """«Восстал из мёртвых» (v2.129.0) — если у игрока был перерыв 14+ дней
    перед ЭТИМ матчем. Сравниваем не с матчем соперника, а с СОБСТВЕННЫМ
    предыдущим завершённым матчем игрока (Match.id != match_id, чтобы не
    сравнить только что сохранённый матч сам с собой) — так пасхалка бьёт
    только тому, кто реально долго отсутствовал, а не обоим участникам сразу."""
    for p in players:
        prev_r = await session.execute(
            select(Match.completed_at)
            .where(
                or_(Match.challenger_id == p.id, Match.challenged_id == p.id),
                Match.status == MatchStatus.completed,
                Match.id != match_id,
            )
            .order_by(desc(Match.completed_at))
            .limit(1)
        )
        prev_completed_at = prev_r.scalar_one_or_none()
        if prev_completed_at is None:
            continue
        gap_days = (completed_at - prev_completed_at).days
        if gap_days >= 14:
            await _send_quiet(
                bot,
                p.telegram_id,
                f"🧟 Восстал из мёртвых. Рейтинг за {pluralize_days(gap_days)} успел заскучать без тебя.",
            )


async def _send_h2h_milestone_egg(bot: Bot, session: AsyncSession, p1: Player, p2: Player) -> None:
    """Пасхалка на круглую цифру личных встреч между этой парой (эта — включительно)."""
    r = await session.execute(
        select(func.count()).select_from(Match).where(
            Match.status == MatchStatus.completed,
            or_(
                and_(Match.challenger_id == p1.id, Match.challenged_id == p2.id),
                and_(Match.challenger_id == p2.id, Match.challenged_id == p1.id),
            ),
        )
    )
    total = r.scalar()
    if total not in (10, 25, 50, 100):
        return
    text = f"🎉 Юбилейная битва — {total}-я встреча между вами!"
    for p in (p1, p2):
        await _send_quiet(bot, p.telegram_id, text)


async def _send_quick_rematch_egg(
    bot: Bot, p1: Player, p2: Player, created_at: datetime | None, h2h_matches: list[Match],
    match_id: int = 0,
) -> None:
    """Пасхалка: та же пара сыграла повторно в течение 10 минут после предыдущего матча.

    Сравнивает СТАРТ этого матча (created_at) с ОКОНЧАНИЕМ предыдущего —
    та же семантика, что у ачивки no_rest_win (achievements.py). Раньше тут
    ошибочно использовался completed_at этого матча — из-за этого пасхалка
    могла не сработать для честного быстрого реванша, если сам матч-реванш
    оказался долгим (гэп мерился от конца затянувшегося матча, а не от его
    старта сразу после предыдущего).

    h2h_matches — завершённые матчи между p1/p2 ДО текущего (desc completed_at),
    из общего bot.utils.get_h2h_matches() — раньше запрашивались здесь же отдельно.
    """
    if created_at is None:
        return
    prev = h2h_matches[0] if h2h_matches else None
    if prev is None or not prev.completed_at:
        return
    gap = (created_at - prev.completed_at).total_seconds()
    if not (0 <= gap <= 600):
        return
    text = _pick_egg(EGG_QUICK_REMATCH, match_id, "egg_quick_rematch")
    for p in (p1, p2):
        await _send_quiet(bot, p.telegram_id, text)


async def _send_easter_eggs(
    bot: Bot,
    session: AsyncSession,
    winner: Player,
    loser: Player,
    old_winner_rating: float,
    old_loser_rating: float,
    final_sets: list[dict],
    match_id: int,
    h2h_matches: list[Match],
    completed_at: datetime | None = None,
    created_at: datetime | None = None,
    winner_new_achievements: list[str] | None = None,
) -> None:
    """Пасхалки после матча — победителю, проигравшему и обоим."""
    ctx = await _collect_egg_context(
        session, winner, loser, final_sets, match_id, old_winner_rating, old_loser_rating, h2h_matches,
        completed_at=completed_at,
    )
    # Первая победа в карьере уже получила ачивку «Первая кровь» (v2.212.0) — пасхалку
    # «Первая кровь — Имя» следом не шлём: это тот же повод, два сообщения подряд.
    ctx["career_first_win"] = "first_blood" in (winner_new_achievements or [])
    await _send_winner_eggs(bot, winner, loser, ctx)
    await _send_loser_eggs(bot, loser, winner, ctx, old_loser_rating)

    # ── Обоим игрокам ─────────────────────────────────────────────────────────
    if ctx["marathon"]:
        for p in (winner, loser):
            await _send_quiet(bot, p.telegram_id, "🕰 Три часа спустя…")

    today_start = msk_day_start()
    for p in (winner, loser):
        today_r = await session.execute(
            select(func.count()).select_from(Match).where(
                or_(Match.challenger_id == p.id, Match.challenged_id == p.id),
                Match.status == MatchStatus.completed,
                Match.completed_at >= today_start,
            )
        )
        if today_r.scalar() == 7:
            await _send_quiet(bot, p.telegram_id, "7 матчей за сегодня! А поработать не хочешь? 😄")

    if completed_at is not None:
        await _send_time_based_eggs(bot, [winner, loser], completed_at, match_id)
        await _send_h2h_milestone_egg(bot, session, winner, loser)
        await _send_welcome_back_egg(bot, session, [winner, loser], completed_at, match_id)
    if created_at is not None:
        await _send_quick_rematch_egg(bot, winner, loser, created_at, h2h_matches, match_id)


def _restart_notice_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🎯 С кем сыграть?", callback_data="menu_matches"))
    return b.as_markup()


def _confirm_kb(match_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(text="✅ Всё верно", callback_data=f"confirm_{match_id}"),
        InlineKeyboardButton(text="✏️ Исправить", callback_data=f"redo_{match_id}"),
    )
    b.row(InlineKeyboardButton(text="🔃 Поменять счёт местами", callback_data=f"swap_{match_id}"))
    b.row(InlineKeyboardButton(text="✖ Отменить", callback_data="cancel_report"))
    return b.as_markup()


# ── Cancel ────────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "cancel_report")
async def cancel_report(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await cb_msg(callback).edit_text("Отменено.", reply_markup=back_to_menu_kb())


# ── Сброс FSM рестартом бота ──────────────────────────────────────────────────
# MemoryStorage теряет все состояния при рестарте (в т.ч. после автодеплоя).
# Без этого фолбэка нажатие кнопки шага ввода/подтверждения при пустом состоянии
# просто не находит хендлер — колбэк не отвечен, спиннер висит ~15с до "query is
# too old". Регистрируем ПОСЛЕ специфичных хендлеров тех же callback_data: они
# требуют конкретное состояние и не пересекаются с StateFilter(None) на одном апдейте.

@router.callback_query(
    F.data.startswith(("finish_sets_", "undo_set_", "redo_", "confirm_", "fix_", "swap_", "review_", "restart_")),
    StateFilter(None),
)
async def fsm_reset_notice(callback: CallbackQuery):
    await callback.answer()
    await cb_msg(callback).edit_text(
        "⚠️ Бот перезапускался, ввод результата сбросился.\n\n"
        "Начни заново: просто напиши счёт сюда, например <code>11:7 9:11</code>.",
        reply_markup=_restart_notice_kb(),
    )


# ── Step 1: "Я победил" ───────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("report_"))
async def start_report(callback: CallbackQuery, session: AsyncSession, state: FSMContext):
    try:
        match_id = int(cb_data(callback).split("_")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректные данные.", show_alert=True)
        return

    r = await session.execute(select(Match).where(Match.id == match_id))
    match = r.scalar_one_or_none()

    if not match or match.status != MatchStatus.accepted:
        await callback.answer("Матч не найден или уже завершён.", show_alert=True)
        return

    player = await get_player(session, callback.from_user.id)
    if not player or player.id not in (match.challenger_id, match.challenged_id):
        await callback.answer("Это не твой матч.", show_alert=True)
        return

    await state.clear()
    await state.set_state(MatchResultStates.entering_set_score)
    await state.update_data(
        match_id=match_id,
        reporter_player_id=player.id,
        sets_data=[],
        fsm_chat_id=cb_msg(callback).chat.id,
        fsm_bot_message_id=cb_msg(callback).message_id,
    )

    await cb_msg(callback).edit_text(
        "🏓 <b>Вносим результат</b>\n\n"
        "Введи счёт <b>партии 1</b> — <b>твои:соперника</b>\n"
        "Например: <code>11:7</code>\n"
        "<i>Или сразу все партии: <code>11:7 9:11 11:8</code></i>",
        reply_markup=after_set_kb(match_id, has_sets=False),
    )
    await callback.answer()


# ── Вспомогательная функция: текст прогресса ввода партий ────────────────────

def _sets_progress_text(sets_data: list) -> str:
    """Форматирует текущее состояние ввода партий."""
    next_set_num = len(sets_data) + 1
    if sets_data:
        lines = []
        for i, s in enumerate(sets_data, 1):
            icon = "✅" if s["reporter"] > s["opponent"] else "❌"
            lines.append(f"  Партия {i}: {s['reporter']}:{s['opponent']} {icon}")
        sets_block = "\n".join(lines)

        my_sets = sum(1 for s in sets_data if s["reporter"] > s["opponent"])
        opp_sets = sum(1 for s in sets_data if s["opponent"] > s["reporter"])
        if my_sets > opp_sets:
            score_line = f"Счёт: <b>ты ведёшь {my_sets}–{opp_sets}</b>"
        elif opp_sets > my_sets:
            score_line = f"Счёт: <b>соперник ведёт {opp_sets}–{my_sets}</b>"
        else:
            score_line = f"Счёт: <b>{my_sets}–{opp_sets}</b>"

        return (
            f"🏓 <b>Вносим результат</b>\n\n"
            f"Партии:\n{sets_block}\n"
            f"{score_line}\n\n"
            f"Введи счёт <b>партии {next_set_num}</b> — <b>твои:соперника</b>\n"
            f"Например: <code>11:7</code>"
        )
    return (
        "🏓 <b>Вносим результат</b>\n\n"
        "Введи счёт <b>партии 1</b> — <b>твои:соперника</b>\n"
        "Например: <code>11:7</code>\n"
        "<i>Или сразу все партии: <code>11:7 9:11 11:8</code></i>"
    )


def _match_link(telegram_id: int, match_id: int) -> str | None:
    """Экран матча в приложении (v2.179.0): партии, реакции. None — приложения нет."""
    return webapp_link(telegram_id, f"match/{match_id}")


def _rating_link(telegram_id: int, ranks_before: dict | None, player_id: int) -> str | None:
    """Ссылка на рейтинг в приложении с местом до матча — страница анимирует
    подъём (v2.167.0). None — приложения у игрока нет, кнопки не будет."""
    return webapp_link(telegram_id, "rating", **{"from": (ranks_before or {}).get(player_id)})


# ── Завершить ввод партий ─────────────────────────────────────────────────────

MATCH_GONE_TEXT = "⚠️ Матч уже завершён или отменён — возможно, соперник внёс результат раньше тебя."
BOSS_DRAW_TEXT = (
    "⚔️ В босс-файте не может быть ничьей — играйте решающую партию. "
    "В конце останется только один."
)


async def _confirmation(session: AsyncSession, match_id: int, sets_data: list, reporter_id: int | None) -> tuple[str, bool] | str:
    """Текст экрана «Проверь результат» и признак ничьей, либо причина отказа:
    "gone" — матч уже не активен, "boss_draw" — ничья в боссфайте. Общая часть
    кнопки «Завершить матч» и ввода всего счёта одним сообщением (v2.166.0)."""
    match = (await session.execute(select(Match).where(Match.id == match_id))).scalar_one_or_none()
    if not match or match.status != MatchStatus.accepted:
        return "gone"

    reporter_sets_won = sum(1 for s in sets_data if s["reporter"] > s["opponent"])
    opponent_sets_won = sum(1 for s in sets_data if s["opponent"] > s["reporter"])
    is_draw = reporter_sets_won == opponent_sets_won
    if is_draw and match.is_boss_fight:
        return "boss_draw"

    if reporter_id not in (match.challenger_id, match.challenged_id):
        return "gone"
    opponent_id = match.challenged_id if reporter_id == match.challenger_id else match.challenger_id
    opponent = await session.get(Player, opponent_id)
    if opponent is None:
        return "gone"
    sets_preview = "  ".join(f"{s['reporter']}:{s['opponent']}" for s in sets_data)
    if is_draw:
        summary = f"🤝 <b>Ничья</b> — {reporter_sets_won}:{opponent_sets_won} по партиям"
    elif reporter_sets_won > opponent_sets_won:
        summary = f"🏆 Ты победил — {reporter_sets_won}:{opponent_sets_won} по партиям"
    else:
        summary = (
            f"😔 Ты проиграл — {reporter_sets_won}:{opponent_sets_won} по партиям\n"
            f"<i>(Результат будет записан корректно)</i>"
        )
    text = (
        f"📋 <b>Проверь результат</b>\n\n"
        f"🏓 Соперник: {h(opponent.display_name)}\n"
        f"Счёт партий: <b>{sets_preview}</b>\n"
        f"{summary}\n\n"
        f"Всё верно?"
    )
    return text, is_draw


@router.callback_query(F.data.startswith("finish_sets_"), MatchResultStates.entering_set_score)
async def finish_sets(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    if not _current_form(callback, data) or data.get("editing") is not None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    sets_data: list = data["sets_data"]
    match_id: int = data["match_id"]

    if not sets_data:
        await callback.answer("Нет ни одной партии!", show_alert=True)
        return

    result = await _confirmation(session, match_id, sets_data, data.get("reporter_player_id"))
    if result == "gone":
        await state.clear()
        await cb_msg(callback).edit_text(
            MATCH_GONE_TEXT,
            reply_markup=main_menu_kb(viewer_telegram_id=callback.from_user.id),
        )
        await callback.answer()
        return
    if result == "boss_draw":
        await callback.answer(BOSS_DRAW_TEXT, show_alert=True)
        return

    text, is_draw = result
    await state.update_data(is_draw=is_draw)
    await state.set_state(MatchResultStates.confirming)
    await cb_msg(callback).edit_text(text, reply_markup=_confirm_kb(match_id))
    await callback.answer()


# ── Убрать последнюю партию ───────────────────────────────────────────────────

@router.callback_query(F.data.startswith("undo_set_"), MatchResultStates.entering_set_score)
async def undo_set(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not _current_form(callback, data) or data.get("editing") is not None:
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    sets_data: list = data["sets_data"]
    match_id: int = data["match_id"]

    if sets_data:
        sets_data.pop()
    await state.update_data(sets_data=sets_data)

    await cb_msg(callback).edit_text(
        _sets_progress_text(sets_data),
        reply_markup=after_set_kb(match_id, has_sets=bool(sets_data)),
    )
    await callback.answer()


# ── Прямой ввод счёта без нажатия кнопки ─────────────────────────────────────

@router.message(
    StateFilter(None),
    F.text.regexp(r'^\d+[:\-]\d+(\s+\d+[:\-]\d+)*$'),
)
async def handle_direct_score(message: Message, session: AsyncSession, state: FSMContext):
    """Игрок пишет счёт напрямую — автоматически стартует FSM для активного матча.

    Срабатывает только вне FSM (StateFilter(None)) — на экране подтверждения
    счёт текстом игнорируется, чтобы случайно не сбросить ввод.
    """
    player = await get_player(session, msg_user(message).id)
    if not player:
        return

    active_r = await session.execute(
        select(Match).where(
            or_(Match.challenger_id == player.id, Match.challenged_id == player.id),
            Match.status == MatchStatus.accepted,
        )
        .order_by(desc(Match.accepted_at))
    )
    active = active_r.scalars().all()
    if not active:
        return  # нет активного матча — молча игнорируем
    if len(active) > 1:
        # Неоднозначно — у игрока несколько активных матчей (при правиле «один активный
        # матч» не бывает; страховка для старых данных) — даём выбрать матч кнопкой
        chooser = InlineKeyboardBuilder()
        for m in active:
            chooser.row(InlineKeyboardButton(
                text=f"📋 Внести результат — матч №{m.id}", callback_data=f"report_{m.id}",
            ))
        await message.answer(
            "У тебя несколько активных матчей. Выбери, для какого вносишь счёт:",
            reply_markup=chooser.as_markup(),
        )
        return
    match = active[0]

    await state.clear()
    await state.set_state(MatchResultStates.entering_set_score)
    await state.update_data(
        match_id=match.id,
        reporter_player_id=player.id,
        sets_data=[],
        fsm_chat_id=message.chat.id,
        fsm_bot_message_id=None,
    )
    await process_set_score(message, state, session)


# ── Step 2: ввод счёта очередной партии ──────────────────────────────────────

@router.message(MatchResultStates.entering_set_score)
async def process_set_score(message: Message, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    sets_data: list = data["sets_data"]
    match_id: int = data["match_id"]

    if not message.text:
        await message.answer("Введи счёт текстом, например <code>11:7</code>:")
        return

    # Принимаем и двоеточие, и дефис как разделитель: 11:7 или 11-7
    tokens = message.text.strip().replace("-", ":").split()

    # ── Пакетный ввод: несколько счётов через пробел ("11:7 9:11 11:8") ──────
    if not tokens or (data.get("editing") is not None and len(tokens) != 1):
        await message.answer("Введи счёт текстом, например <code>11:7</code>:")
        return
    if len(tokens) > 1:
        if len(sets_data) + len(tokens) > MAX_SETS:
            await message.answer(
                f"⚠️ Максимум {MAX_SETS} партий в матче.",
            )
            return
        new_sets = []
        for token in tokens:
            if ":" not in token:
                await message.answer(
                    f"⚠️ Не могу прочитать <code>{token}</code>.\n"
                    f"Формат: <code>11:7 9:11 11:8</code>",
                )
                return
            try:
                my_s, op_s = map(int, token.split(":", 1))
            except ValueError:
                await message.answer(
                    f"⚠️ Только цифры. Проблема в <code>{token}</code>",
                )
                return
            err = validate_set_score(my_s, op_s)
            if err == "negative":
                await message.answer(f"⚠️ Отрицательный счёт: <code>{token}</code>")
                return
            if err == "draw":
                await message.answer(f"⚠️ В партии не может быть ничьей: <code>{token}</code>")
                return
            if err == "invalid":
                await message.answer(
                    f"⚠️ Некорректный счёт <code>{token}</code>\n"
                    f"Партия — до 11 с отрывом ≥2 (дьюс: 12:10, 13:11…)",
                )
                return
            new_sets.append({"reporter": my_s, "opponent": op_s})

        sets_data.extend(new_sets)
        # Весь счёт одним сообщением («11-7 9-11 11-5» — так пишут все) —
        # сразу экран «Проверь результат», без лишнего «Завершить матч»
        # (v2.166.0, разбор usage: два подтверждения подряд на каждом матче).
        result = await _confirmation(session, match_id, sets_data, data.get("reporter_player_id"))
        if result == "gone":
            await state.clear()
            await message.answer(MATCH_GONE_TEXT, reply_markup=main_menu_kb(viewer_telegram_id=msg_user(message).id))
            return
        if isinstance(result, tuple):
            text, is_draw = result
            await state.update_data(sets_data=sets_data, is_draw=is_draw, fsm_chat_id=message.chat.id)
            await state.set_state(MatchResultStates.confirming)
            sent = await message.answer(text, reply_markup=_confirm_kb(match_id))
            await state.update_data(fsm_bot_message_id=sent.message_id)
            return
        # Ничья в боссфайте — нужна решающая партия: остаёмся на вводе
        sent = await message.answer(
            f"{BOSS_DRAW_TEXT}\n\n{_sets_progress_text(sets_data)}",
            reply_markup=after_set_kb(match_id, has_sets=True),
        )
        await state.update_data(
            sets_data=sets_data,
            fsm_chat_id=message.chat.id,
            fsm_bot_message_id=sent.message_id,
        )
        return

    # ── Одиночный счёт ────────────────────────────────────────────────────────
    raw = tokens[0].replace(" ", "")
    if ":" not in raw:
        await message.answer(
            "Неверный формат. Введи счёт через двоеточие, например <code>11:7</code>:",
        )
        return

    try:
        my_score, opp_score = map(int, raw.split(":", 1))
    except ValueError:
        await message.answer("Только цифры, например <code>11:7</code>:")
        return

    error = validate_set_score(my_score, opp_score)
    if error == "negative":
        await message.answer("Счёт не может быть отрицательным.")
        return
    if error == "draw":
        await message.answer("В партии не может быть ничьей. Введи счёт ещё раз:")
        return
    if error == "invalid":
        await message.answer(
            "⚠️ Некорректный счёт партии.\n\n"
            "Партия играется до <b>11 очков</b> с отрывом ≥2.\n"
            "При дьюсе: <code>12:10</code>, <code>13:11</code> и т.д.\n\n"
            "Введи счёт ещё раз:",
        )
        return

    editing = data.get("editing")
    if editing is not None:
        updated = sets_data.copy()
        updated[editing] = {"reporter": my_score, "opponent": opp_score}
        result = await _confirmation(session, match_id, updated, data["reporter_player_id"])
        if result == "gone":
            await state.clear()
            await message.answer(MATCH_GONE_TEXT)
            return
        if result == "boss_draw":
            sent = await message.answer(
                f"{BOSS_DRAW_TEXT}\n\n{_sets_progress_text(updated)}",
                reply_markup=after_set_kb(match_id, has_sets=True),
            )
        else:
            text, is_draw = result
            sent = await message.answer(text, reply_markup=_confirm_kb(match_id))
            await state.update_data(is_draw=is_draw)
            await state.set_state(MatchResultStates.confirming)
        await state.update_data(sets_data=updated, editing=None, fsm_bot_message_id=sent.message_id)
        return

    if len(sets_data) >= MAX_SETS:
        await message.answer(f"⚠️ Максимум {MAX_SETS} партий в матче.")
        return

    sets_data.append({"reporter": my_score, "opponent": opp_score})
    sent = await message.answer(
        _sets_progress_text(sets_data),
        reply_markup=after_set_kb(match_id, has_sets=True),
    )
    await state.update_data(
        sets_data=sets_data,
        fsm_chat_id=message.chat.id,
        fsm_bot_message_id=sent.message_id,
    )


# ── Step 4: подтверждение ─────────────────────────────────────────────────────

def _current_form(callback: CallbackQuery, data: dict) -> bool:
    """Старые кнопки не должны менять другой матч или новую версию счёта."""
    mid = data.get("fsm_bot_message_id")
    action = cb_data(callback)
    parts = action.split("_")
    index = -2 if action.startswith("fix_") else -1
    return (parts[index] == str(data.get("match_id"))
            and (not isinstance(mid, int) or mid == cb_msg(callback).message_id))


@router.callback_query(F.data.startswith(("redo_", "fix_", "swap_", "review_", "restart_")),
                       StateFilter(MatchResultStates.confirming, MatchResultStates.entering_set_score))
async def edit_result(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    action, _, *args = cb_data(callback).split("_")
    match_id = data["match_id"]
    sets = data["sets_data"]
    if (not _current_form(callback, data) or not sets
            or (await state.get_state() != MatchResultStates.confirming.state
                and (action != "review" or data.get("editing") is None))):
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    if action == "redo":
        kb = InlineKeyboardBuilder()
        for i, score in enumerate(sets):
            kb.row(InlineKeyboardButton(
                text=f"{i + 1} партия — {score['reporter']}:{score['opponent']}",
                callback_data=f"fix_{match_id}_{i}",
            ))
        kb.row(InlineKeyboardButton(text="🔄 Ввести всё заново", callback_data=f"restart_{match_id}"))
        kb.row(InlineKeyboardButton(text="« Назад", callback_data=f"review_{match_id}"))
        await cb_msg(callback).edit_text("✏️ <b>Какую партию исправить?</b>", reply_markup=kb.as_markup())
        await callback.answer()
        return
    if action == "fix":
        if len(args) != 1 or not args[0].isdecimal() or int(args[0]) >= len(sets):
            await callback.answer("Некорректные данные.", show_alert=True)
            return
        index = int(args[0])
        score = sets[index]
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="« Назад", callback_data=f"review_{match_id}"))
        await cb_msg(callback).edit_text(
            f"✏️ <b>Исправление партии {index + 1}</b>\n\nСейчас: <b>{score['reporter']}:{score['opponent']}</b>\n\n"
            "Введи новый счёт — твои:соперника\nНапример: <code>11:9</code>", reply_markup=kb.as_markup(),
        )
        await state.update_data(editing=index)
        await state.set_state(MatchResultStates.entering_set_score)
        await callback.answer()
        return
    if action in ("swap", "review"):
        if action == "swap":
            sets = [{"reporter": p["opponent"], "opponent": p["reporter"]} for p in sets]
        result = await _confirmation(session, match_id, sets, data["reporter_player_id"])
        if result == "gone":
            await state.clear()
            await cb_msg(callback).edit_text(MATCH_GONE_TEXT)
        elif result == "boss_draw":
            await callback.answer(BOSS_DRAW_TEXT, show_alert=True)
            return
        else:
            text, is_draw = result
            await cb_msg(callback).edit_text(text, reply_markup=_confirm_kb(match_id))
            await state.update_data(sets_data=sets, is_draw=is_draw, editing=None)
            await state.set_state(MatchResultStates.confirming)
        await callback.answer()
        return

    await state.update_data(sets_data=[])
    await state.set_state(MatchResultStates.entering_set_score)

    await cb_msg(callback).edit_text(
        "🔄 Начинаем заново.\n\n"
        "Введи счёт <b>партии 1</b> — <b>твои:соперника</b>\n"
        "Например: <code>11:7</code>",
        reply_markup=after_set_kb(match_id, has_sets=False),
    )
    await callback.answer()


# ── confirm_result — извлечённые под-блоки ────────────────────────────────────
# Разбито на именованные корутины (не меняя поведения) — сама confirm_result
# разрослась до ~480 строк одним куском (ветка ничьей + победы + трон + ачивки +
# пасхалки), каждое добавление было маленьким и оправданным само по себе, но
# сумма уже плохо читалась. Расчёт рейтинга и мутация Match/Player намеренно
# остаются прямо в confirm_result — самая чувствительная часть, трогать её
# лишний раз не нужно; извлечены только более «листовые» блоки уведомлений/
# ачивок/пасхалок.

async def _handle_boss_fight_outcome(
    session: AsyncSession, bot: Bot, match: Match,
    challenger: Player, challenged: Player, winner: Player, loser: Player,
) -> Callable[[], Awaitable[None]]:
    """Боссфайт: перенос трона + клубное уведомление об исходе + ачивки защиты/поражения претендента.

    Перенос трона и запись ачивок в БД — сразу (места «после» должны учитывать трон), а
    сообщения (ачивки, «Новый чемпион» / «Трон удержан») возвращаются отложенной отправкой
    — вызывающий запускает её ПОСЛЕ сообщений о результате матча (v2.212.0: раньше
    проигравший читал «Мимо трона» и «Трон удержан» раньше, чем «Результат матча внесён»).

    is_champion берём с challenger/challenged ДО этого блока — рейтинги уже
    обновлены и закоммичены выше (в confirm_result), но флаг трона ещё не
    тронут, поэтому тут он всё ещё отражает истинное положение на момент
    старта этого матча.
    """
    champion_role = challenger if challenger.is_champion else (
        challenged if challenged.is_champion else None
    )
    bf_result_text = None
    deferred: list[Callable[[], Awaitable[None]]] = []
    if champion_role is not None:
        if winner.id != champion_role.id:
            # CAS: если трон уже сменился где-то ещё (гонка с авто-освобождением
            # трона, scheduler.py) — не додаём его насильно поверх; исход этого
            # конкретного боссфайта в плане трона устарел, рейтинг уже применён.
            if await try_transfer_champion(
                session, champion_role.id, winner.id, at=match.completed_at
            ):
                await session.commit()
                bf_result_text = f"👑 <b>Новый чемпион — {h(winner.display_name)}!</b>"
                # loser здесь по построению — бывший чемпион (winner уже
                # подтверждён победителем в этой ветке "трон перешёл").
                new_ach_guard = await check_boss_fight_guard_change_achievement(loser)
                if new_ach_guard:
                    record_achievements_earned(session, loser.id, new_ach_guard, match.completed_at)
                    await session.commit()
                    deferred.append(partial(notify_new_achievements, bot, loser, new_ach_guard))
        else:
            bf_result_text = (
                f"🛡 <b>Трон удержан!</b> {h(winner.display_name)} остаётся чемпионом."
            )
            new_ach_defense = await check_boss_fight_defense_achievement(winner)
            if new_ach_defense:
                record_achievements_earned(session, winner.id, new_ach_defense, match.completed_at)
                await session.commit()
                deferred.append(partial(notify_new_achievements, bot, winner, new_ach_defense))
            new_ach_fortress = await check_boss_fight_fortress_achievement(session, winner)
            if new_ach_fortress:
                record_achievements_earned(session, winner.id, new_ach_fortress, match.completed_at)
                await session.commit()
                deferred.append(partial(notify_new_achievements, bot, winner, new_ach_fortress))
            # loser здесь по построению — проигравший претендент (winner
            # уже подтверждён как champion_role в этой ветке "трон удержан")
            new_ach_denied = await check_boss_fight_challenger_defeat_achievement(loser)
            if new_ach_denied:
                record_achievements_earned(session, loser.id, new_ach_denied, match.completed_at)
                await session.commit()
                deferred.append(partial(notify_new_achievements, bot, loser, new_ach_denied))
    if bf_result_text is not None:
        deferred.append(partial(notify_all_players, bot, session, bf_result_text, silent=True))

    async def _flush() -> None:
        for send in deferred:
            await send()

    return _flush


async def _award_draw_achievements_and_eggs(
    session: AsyncSession, bot: Bot, challenger: Player, challenged: Player,
    final_sets: list, match: Match, match_id: int,
) -> None:
    """Достижения обоих участников ничьей + пасхалки (Договорнячок / марафон /
    7 матчей за день / время / H2H-юбилей / быстрый реванш)."""
    new_ch_ach = await check_draw_achievements(
        session, challenger, final_sets, is_challenger=True, rating_delta=match.rating_change,
    )
    new_cd_ach = await check_draw_achievements(
        session, challenged, final_sets, is_challenger=False, rating_delta=-match.rating_change,
    )
    record_achievements_earned(session, challenger.id, new_ch_ach, match.completed_at)
    record_achievements_earned(session, challenged.id, new_cd_ach, match.completed_at)
    await session.commit()
    await notify_new_achievements(bot, challenger, new_ch_ach)
    await notify_new_achievements(bot, challenged, new_cd_ach)

    # Пасхалка — ничья
    for p in (challenger, challenged):
        await _send_quiet(bot, p.telegram_id, "🤝 Договорнячок")

    # Пасхалка — марафон (5+ партий) при ничье
    marathon = len(final_sets) >= 5
    if marathon:
        for p in (challenger, challenged):
            await _send_quiet(bot, p.telegram_id, "🕰 Три часа спустя…")

    # Пасхалка — 7 матчей за день (ничья)
    today_start = msk_day_start()
    for p in (challenger, challenged):
        today_count_r = await session.execute(
            select(func.count()).select_from(Match).where(
                or_(Match.challenger_id == p.id, Match.challenged_id == p.id),
                Match.status == MatchStatus.completed,
                Match.completed_at >= today_start,
            )
        )
        if today_count_r.scalar() == 7:
            await _send_quiet(bot, p.telegram_id, "7 матчей за сегодня! А поработать не хочешь? 😄")

    await _send_time_based_eggs(bot, [challenger, challenged], match.completed_at, match_id)
    await _send_h2h_milestone_egg(bot, session, challenger, challenged)
    h2h_matches = await get_h2h_matches(session, challenger.id, challenged.id, exclude_match_id=match_id)
    await _send_quick_rematch_egg(
        bot, challenger, challenged, match.created_at, h2h_matches, match_id,
    )

    for p in (challenger, challenged):
        personal_records = await check_personal_records_on_draw(session, p, match)
        await _send_personal_records(bot, p, personal_records)


async def _award_win_achievements_and_eggs(
    session: AsyncSession, bot: Bot, winner: Player, loser: Player,
    final_sets: list, match: Match, match_id: int,
    old_winner_rating: float, old_loser_rating: float,
    winner_db_id: int, loser_db_id: int,
) -> None:
    """Достижения победителя/проигравшего, пасхалки после победы, уведомление
    о серии побед над одним соперником, кратной 10.

    h2h-история между winner/loser запрашивается один раз и переиспользуется
    в check_win_achievements (revenge/no_rest_win), пасхалках (_collect_egg_context,
    _send_quick_rematch_egg) и ниже для серии побед подряд — раньше эти 4 места
    независимо запрашивали одну и ту же историю по 4 отдельных запроса.
    """
    h2h_matches = await get_h2h_matches(session, winner.id, loser.id, exclude_match_id=match_id)

    new_ach_winner = await check_win_achievements(
        session, winner, loser, match, old_winner_rating, old_loser_rating, h2h_matches,
    )
    new_ach_loser = await check_loss_achievements(session, loser, final_sets, winner.id, h2h_matches)
    record_achievements_earned(session, winner.id, new_ach_winner, match.completed_at)
    record_achievements_earned(session, loser.id, new_ach_loser, match.completed_at)
    await session.commit()
    await notify_new_achievements(bot, winner, new_ach_winner)
    await notify_new_achievements(bot, loser, new_ach_loser)

    await _send_easter_eggs(
        bot, session, winner, loser, old_winner_rating, old_loser_rating, final_sets, match_id,
        h2h_matches, completed_at=match.completed_at, created_at=match.created_at,
        winner_new_achievements=new_ach_winner,
    )

    personal_records_winner = await check_personal_records_on_win(session, winner, match)
    await _send_personal_records(bot, winner, personal_records_winner)
    personal_records_loser = await check_personal_records_on_loss(session, loser, match)
    await _send_personal_records(bot, loser, personal_records_loser)

    # Проверка серии побед над одним соперником — текущий матч (всегда победа
    # winner_db_id) + трейлинг серия побед в уже загруженном h2h_matches.
    consecutive = 1
    for m in h2h_matches:
        if m.winner_id == winner_db_id:
            consecutive += 1
        else:
            break

    if consecutive % 10 == 0:
        await safe_send(
            bot,
            winner.telegram_id,
            f"💀 <b>То что мертво — умереть не может.</b>\n\n"
            f"Ты победил <b>{h(loser.display_name)}</b> уже {consecutive} раз подряд.\n"
            f"Попробуй выбрать ещё какого-нибудь соперника 😏",
        )


async def _notify_challenger_status_change(
    session: AsyncSession, bot: Bot, match: Match,
    challenger_before: Player | None, challenger_before_id: int | None,
) -> None:
    """Уведомления о смене претендента после матча — «обошёл чемпиона» и «Просран
    шанс» / «ПОТРАЧЕНО». Только если личность претендента РЕАЛЬНО изменилась
    (антиспам) — иначе каждый обычный матч претендента слал бы повторные уведомления.
    """
    champion_after = await get_champion(session)
    challenger_after = await get_challenger(session, champion_after)
    challenger_after_id = challenger_after.id if challenger_after else None
    if challenger_after_id is not None and challenger_after_id != challenger_before_id:
        await safe_send(
            bot,
            challenger_after.telegram_id,
            "⚔️ <b>Ты обошёл чемпиона по очкам!</b>\n"
            "Чтобы занять 1-е место, победи его в босс-файте.",
        )
        # Чемпиону — не чаще раза в сутки и без звука (v2.206.0): претенденты меняются
        # часто, а новость всегда одна — «тебя можно вызвать».
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        warned_at = champion_after.throne_warn_at
        if warned_at is None or now - warned_at >= CHAMPION_OVERTAKE_COOLDOWN:
            champion_after.throne_warn_at = now
            await session.commit()
            await safe_send(
                bot,
                champion_after.telegram_id,
                f"⚔️ Тебя догнал по очкам <b>{h(challenger_after.display_name)}</b> — "
                f"он может вызвать тебя на босс-файт.",
                disable_notification=True,
            )

    # ── Претендент потерял статус, не дойдя до боссфайта — «Просран шанс» ──────
    # Не для боссфайтов: поражение НЕПОСРЕДСТВЕННО в боссфайте уже даёт
    # throne_denied в отдельной ветке выше — не дублируем два уведомления
    # на одно и то же событие. Независимый if (не elif к блоку выше) — оба
    # случая могут сработать за один матч: старый претендент проиграл, а
    # победитель этим же результатом обогнал чемпиона и стал новым претендентом.
    #
    # Осознанно ловит НЕ ТОЛЬКО «чемпион обогнал обратно» и «претендент
    # проиграл» — переиспользует challenger_before/after, который уже
    # пересчитывается после КАЖДОГО завершённого матча в клубе (это фича
    # уведомления «ты обошёл чемпиона» чуть выше). Раз дорогая часть
    # (пересчёт get_challenger) уже оплачена, честный обгон претендента
    # ТРЕТЬЕЙ стороной (двое посторонних сыграли между собой) тоже ловится —
    # без этого пришлось бы искусственно резать до двух случаев без всякой
    # экономии на запросах. См. test_chance_blown_also_fires_on_third_party_overtake.
    if (
        not match.is_boss_fight
        and challenger_before_id is not None
        and challenger_before_id != challenger_after_id
    ):
        new_ach_blown = await check_chance_blown_achievement(challenger_before)
        if new_ach_blown:
            record_achievements_earned(session, challenger_before.id, new_ach_blown, match.completed_at)
            await session.commit()
            await notify_new_achievements(bot, challenger_before, new_ach_blown)
        await safe_send(
            bot,
            challenger_before.telegram_id,
            "💸 <b>ПОТРАЧЕНО.</b>\n\n"
            "Твой шанс вызвать чемпиона на босс-файт только что испарился — "
            "ты выпал из претендентов, не дойдя до боссфайта.",
        )


async def _snapshot_records_safe(session: AsyncSession, match_id: int) -> Snapshot | None:
    """Снимок рекордов клуба до матча. Сбой не должен мешать внесению результата:
    пинг — украшение, а не часть учёта матча."""
    try:
        return await snapshot_club_records(session, exclude_match_id=match_id)
    except Exception:
        logger.exception("Не удалось снять снимок рекордов клуба")
        return None


async def _snapshot_ranks_safe(session: AsyncSession, exclude_match_id: int | None = None) -> dict[int, int] | None:
    """Места в рейтинге для строки «Место в клубе». Сбой не должен мешать
    внесению результата — строка просто не покажется."""
    try:
        return await snapshot_ranks(session, exclude_match_id)
    except Exception:
        logger.exception("Не удалось посчитать места в рейтинге")
        return None


async def _snapshot_standings_safe(session: AsyncSession) -> list[StandingRow] | None:
    """Таблица мест «после» для блока «Рейтинг клуба» (v2.159.0). Сбой не должен
    мешать внесению результата — блок просто не покажется."""
    try:
        return await snapshot_standings(session)
    except Exception:
        logger.exception("Не удалось собрать таблицу мест")
        return None


def _place_suffix(
    before: dict[int, int] | None, standings: list[StandingRow] | None, player_id: int,
) -> str:
    """Блок «Рейтинг клуба» для игрока (с пустой строкой перед ним) или ''."""
    if standings is None:
        return ""
    # Места «до» нужны только для пометки «(было #N)»: без них блок всё равно показываем
    block = ranking_block(before or {}, standings, player_id)
    return "\n\n" + block if block else ""


async def _ping_records_safe(session: AsyncSession, bot: Bot, before: Snapshot | None) -> None:
    if before is None:
        return
    try:
        await send_record_pings(session, bot, before)
    except Exception:
        logger.exception("Не удалось отправить пинги рекордов клуба")


@router.callback_query(F.data.startswith("confirm_"), MatchResultStates.confirming)
async def confirm_result(callback: CallbackQuery, session: AsyncSession, state: FSMContext, bot: Bot):
    try:
        match_id = int(cb_data(callback).split("_")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    data = await state.get_data()
    if not _current_form(callback, data) or match_id != data.get("match_id"):
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    sets_data: list = data["sets_data"]
    reporter_player_id: int = data["reporter_player_id"]
    is_draw: bool = data.get("is_draw", False)

    # ── Страховка от ничьей в босс-файте ──────────────────────────────────────
    # Основная блокировка — в finish_sets(); это защита на случай, если её
    # обошли (например, состояние FSM пережило рестарт бота). Проверяем ДО
    # CAS-guard — матч ещё не тронут.
    if is_draw:
        bf_r = await session.execute(select(Match.is_boss_fight).where(Match.id == match_id))
        if bf_r.scalar_one_or_none():
            await callback.answer(
                "⚔️ В босс-файте не может быть ничьей — играйте решающую партию. "
                "В конце останется только один.",
                show_alert=True,
            )
            return

    # ── Атомарный guard от двойной обработки (двойной тап «Всё верно») ──────────
    # CAS: переводим матч accepted → completed одним UPDATE. Если изменено 0 строк —
    # значит другой параллельный обработчик (или быстрый второй тап) уже завершил матч.
    # Сервер (aiosqlite, timeout 5с) сериализует двух писателей: второй ждёт коммита
    # первого и видит уже completed. winner_id/sets_data/rating_change проставляются
    # ниже в этой же транзакции и коммитятся вместе со статусом — промежуточного
    # «битого» состояния (completed без данных) не возникает.
    guard = await session.execute(
        update(Match)
        .where(Match.id == match_id, Match.status == MatchStatus.accepted)
        .values(status=MatchStatus.completed)
    )
    if guard.rowcount == 0:
        await cb_msg(callback).edit_text(
            "Матч уже завершён или не найден.",
            reply_markup=main_menu_kb(viewer_telegram_id=callback.from_user.id),
        )
        await state.clear()
        await callback.answer()
        return

    r = await session.execute(select(Match).where(Match.id == match_id))
    match = r.scalar_one()

    rc = await session.execute(select(Player).where(Player.id == match.challenger_id))
    rd = await session.execute(select(Player).where(Player.id == match.challenged_id))
    challenger = rc.scalar_one()
    challenged = rd.scalar_one()

    old_challenger_rating = challenger.rating
    old_challenged_rating = challenged.rating

    # ── Снапшот рекордов клуба ДО матча — для пинга «Рекорд клуба» после коммита ─
    records_before = await _snapshot_records_safe(session, match_id)
    ranks_before = await _snapshot_ranks_safe(session, match_id)

    # ── Снапшот претендента ДО матча — для анти-спам-сравнения после коммита ───
    champion_snapshot = await get_champion(session)
    challenger_before = await get_challenger(session, champion_snapshot)
    challenger_before_id = challenger_before.id if challenger_before else None

    if is_draw:
        # Нормализуем sets_data в challenger-перспективу для корректного хранения в БД.
        # В stats display используется s["w"]=challenger_score, s["l"]=challenged_score.
        final_sets = [{"w": s["reporter"], "l": s["opponent"]} for s in sets_data]
        sets_str = ", ".join(f"{s['w']}:{s['l']}" for s in final_sets)
        if reporter_player_id != match.challenger_id:
            final_sets = [{"w": s["l"], "l": s["w"]} for s in final_sets]
            sets_str = ", ".join(f"{s['w']}:{s['l']}" for s in final_sets)

        # Полы для ничьей — определяем по кол-ву матчей каждого игрока.
        # Match.id != match_id: CAS-guard выше уже перевёл текущий матч в completed,
        # без исключения он попал бы в подсчёт и сдвинул порог новичок/ветеран на 1.
        ch_count_r = await session.execute(
            select(func.count()).select_from(Match).where(
                or_(Match.challenger_id == challenger.id, Match.challenged_id == challenger.id),
                Match.status == MatchStatus.completed,
                Match.id != match_id,
            )
        )
        cd_count_r = await session.execute(
            select(func.count()).select_from(Match).where(
                or_(Match.challenger_id == challenged.id, Match.challenged_id == challenged.id),
                Match.status == MatchStatus.completed,
                Match.id != match_id,
            )
        )
        challenger_floor = NEWCOMER_FLOOR if ch_count_r.scalar_one() < NEWCOMER_THRESHOLD else VETERAN_FLOOR
        challenged_floor = NEWCOMER_FLOOR if cd_count_r.scalar_one() < NEWCOMER_THRESHOLD else VETERAN_FLOOR

        # ELO-ничья: challenger_delta может быть положительным или отрицательным
        challenger_delta = calculate_draw_rating_change(challenger.rating, challenged.rating)
        challenged_delta = -challenger_delta

        new_challenger_rating = round(max(challenger_floor, challenger.rating + challenger_delta), 1)
        new_challenged_rating = round(max(challenged_floor, challenged.rating + challenged_delta), 1)

        # Реальные дельты с учётом динамического пола
        actual_challenger_delta = round(new_challenger_rating - old_challenger_rating, 1)
        actual_challenged_delta = round(new_challenged_rating - old_challenged_rating, 1)

        challenger.rating = new_challenger_rating
        challenged.rating = new_challenged_rating

        # Пик рейтинга обновляем и при ничьей: андердог может вырасти и побить рекорд
        if challenger.peak_rating is None or challenger.rating > challenger.peak_rating:
            challenger.peak_rating = challenger.rating
        if challenged.peak_rating is None or challenged.rating > challenged.peak_rating:
            challenged.peak_rating = challenged.rating

        match.status = MatchStatus.completed
        match.winner_id = None          # ничья
        match.sets_data = final_sets
        match.rating_change = challenger_delta  # знаковый: + или -
        match.challenger_delta = round(challenger.rating - old_challenger_rating, 1)
        match.challenged_delta = round(challenged.rating - old_challenged_rating, 1)
        match.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)

        await session.commit()
        await state.clear()
        standings_after = await _snapshot_standings_safe(session)

        # Счёт для репортёра — его очки первыми
        if reporter_player_id == match.challenger_id:
            reporter_sets_str = sets_str
        else:
            reporter_sets_str = ", ".join(f"{s['l']}:{s['w']}" for s in final_sets)

        result_text = (
            f"🤝 <b>Ничья!</b>\n\n"
            f"<b>{h(challenger.display_name)}</b> vs <b>{h(challenged.display_name)}</b>\n"
            f"Счёт партий: {reporter_sets_str}\n\n"
            f"📊 Изменение рейтинга:\n"
            f"  {h(challenger.display_name)}: {round(old_challenger_rating, 1)} → "
            f"<b>{round(challenger.rating, 1)}</b> ({_fmt_delta(actual_challenger_delta)})\n"
            f"  {h(challenged.display_name)}: {round(old_challenged_rating, 1)} → "
            f"<b>{round(challenged.rating, 1)}</b> ({_fmt_delta(actual_challenged_delta)})"
            f"{_place_suffix(ranks_before, standings_after, reporter_player_id)}"
        )
        draw_opponent_id = challenged.id if reporter_player_id == match.challenger_id else challenger.id
        await cb_msg(callback).edit_text(result_text, reply_markup=rematch_kb(
            draw_opponent_id, app_url=_rating_link(callback.from_user.id, ranks_before, reporter_player_id), match_url=_match_link(callback.from_user.id, match_id),
        ))

        # Уведомляем второго участника (того, кто не вносил результат)
        notify_player = challenged if reporter_player_id == match.challenger_id else challenger
        notify_actual_delta = actual_challenged_delta if reporter_player_id == match.challenger_id else actual_challenger_delta
        notify_old = old_challenged_rating if reporter_player_id == match.challenger_id else old_challenger_rating
        opponent_name = challenger.display_name if notify_player.id == challenged.id else challenged.display_name

        # Счёт с перспективы notify_player: его очки первыми
        if notify_player.id == challenged.id:
            notify_sets_str = ", ".join(f"{s['l']}:{s['w']}" for s in final_sets)
        else:
            notify_sets_str = sets_str

        await safe_send(
            bot,
            notify_player.telegram_id,
            f"📋 <b>Результат матча внесён</b>\n\n"
            f"🤝 Ничья с <b>{h(opponent_name)}</b>\n"
            f"Счёт партий: {notify_sets_str}\n\n"
            f"Твой рейтинг: {round(notify_old, 1)} → <b>{round(notify_player.rating, 1)}</b> ({_fmt_delta(notify_actual_delta)})"
            f"{_place_suffix(ranks_before, standings_after, notify_player.id)}",
            reply_markup=main_menu_kb(
                rematch_opponent_id=reporter_player_id,
                viewer_telegram_id=notify_player.telegram_id,
                app_url=_rating_link(notify_player.telegram_id, ranks_before, notify_player.id), match_url=_match_link(notify_player.telegram_id, match_id),
            ),
        )

        # Достижения обоих участников + пасхалки ничьей
        await _award_draw_achievements_and_eggs(
            session, bot, challenger, challenged, final_sets, match, match_id,
        )

        # Мгновенные вехи по матчам/очкам — для обоих участников
        await _check_and_send_milestones(session, bot, challenger, match)
        await _check_and_send_milestones(session, bot, challenged, match)

    else:
        # Определяем победителя с учётом инверсии (reporter мог проиграть)
        reporter_sets_won = sum(1 for s in sets_data if s["reporter"] > s["opponent"])
        opponent_sets_won = sum(1 for s in sets_data if s["opponent"] > s["reporter"])

        if reporter_sets_won >= opponent_sets_won:
            # reporter выиграл — классический случай
            winner_db_id = reporter_player_id
            final_sets = [{"w": s["reporter"], "l": s["opponent"]} for s in sets_data]
        else:
            # reporter проиграл — инвертируем перспективу
            winner_db_id = (
                match.challenged_id if reporter_player_id == match.challenger_id
                else match.challenger_id
            )
            final_sets = [{"w": s["opponent"], "l": s["reporter"]} for s in sets_data]

        sets_str = ", ".join(f"{s['w']}:{s['l']}" for s in final_sets)

        loser_db_id = (
            match.challenged_id if winner_db_id == match.challenger_id else match.challenger_id
        )
        winner = challenger if winner_db_id == challenger.id else challenged
        loser = challenged if winner_db_id == challenger.id else challenger
        old_winner_rating = winner.rating
        old_loser_rating = loser.rating

        # ── Все матчи победителя ДО текущего (для стрика и кол-ва матчей) ──────
        # Match.id != match_id: текущий матч уже completed после CAS-guard —
        # иначе порог бонуса новичка и repeat-стрик завышались бы на 1.
        winner_prev_r = await session.execute(
            select(Match)
            .where(
                or_(Match.challenger_id == winner.id, Match.challenged_id == winner.id),
                Match.status == MatchStatus.completed,
                Match.id != match_id,
            )
            .order_by(desc(Match.completed_at))
        )
        winner_prev = winner_prev_r.scalars().all()

        winner_match_count = len(winner_prev)

        # Стрик: сколько последних матчей победителя подряд были против этого же соперника
        prev_streak = 0
        for m in winner_prev:
            opp_id = m.challenged_id if m.challenger_id == winner.id else m.challenger_id
            if opp_id == loser.id:
                prev_streak += 1
            else:
                break

        # Кол-во матчей проигравшего до текущего (для определения пола)
        loser_count_r = await session.execute(
            select(func.count()).select_from(Match).where(
                or_(Match.challenger_id == loser.id, Match.challenged_id == loser.id),
                Match.status == MatchStatus.completed,
                Match.id != match_id,
            )
        )
        loser_match_count = loser_count_r.scalar_one()

        # ── Множители ─────────────────────────────────────────────────────────
        loser_floor = NEWCOMER_FLOOR if loser_match_count < NEWCOMER_THRESHOLD else VETERAN_FLOOR
        newcomer_bonus = NEWCOMER_BONUS if winner_match_count < NEWCOMER_THRESHOLD else 1.0
        # Стрик 0 (первый матч vs этого соперника) → ×1.0; стрик 1 → ×0.95; и т.д.
        # Формула: max(0.5, 1.0 - 0.05 × streak). Минимум 50% вместо прежних 10%.
        # В босс-файте repeat_multiplier не применяется — это разовое событие
        # за трон, а не фарм одного и того же слабого соперника.
        repeat_multiplier = 1.0 if match.is_boss_fight else max(REPEAT_MIN, 1.0 - 0.05 * prev_streak)
        boss_fight_multiplier = BOSS_FIGHT_MULT if match.is_boss_fight else 1.0

        # ── Расчёт дельты с множителями ───────────────────────────────────────
        delta = calculate_rating_change(winner.rating, loser.rating, final_sets)
        delta = round(delta * newcomer_bonus * repeat_multiplier * boss_fight_multiplier, 1)

        winner.rating = round(winner.rating + delta, 1)
        loser.rating = round(max(loser_floor, loser.rating - delta), 1)
        if winner.peak_rating is None or winner.rating > winner.peak_rating:
            winner.peak_rating = winner.rating

        match.status = MatchStatus.completed
        match.winner_id = winner_db_id
        match.sets_data = final_sets
        match.rating_change = delta
        match.challenger_delta = round(challenger.rating - old_challenger_rating, 1)
        match.challenged_delta = round(challenged.rating - old_challenged_rating, 1)
        match.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)

        await session.commit()
        await state.clear()

        # ── Босс-файт: перенос трона + клубное уведомление об исходе + ачивки ──
        send_boss_fight_news = None
        if match.is_boss_fight:
            send_boss_fight_news = await _handle_boss_fight_outcome(
                session, bot, match, challenger, challenged, winner, loser,
            )
        # Места «после» — уже с учётом перехода трона в боссфайте
        standings_after = await _snapshot_standings_safe(session)

        actual_loser_delta = round(old_loser_rating - loser.rating, 1)
        loser_delta_str = f"-{actual_loser_delta}" if actual_loser_delta > 0 else "0.0"
        result_text = (
            f"🏆 <b>Матч завершён!</b>\n\n"
            f"<b>{h(winner.display_name)}</b> победил <b>{h(loser.display_name)}</b>\n"
            f"Счёт партий: {sets_str}\n\n"
            f"📊 Изменение рейтинга:\n"
            f"  {h(winner.display_name)}: {round(old_winner_rating, 1)} → <b>{round(winner.rating, 1)}</b> (+{delta})\n"
            f"  {h(loser.display_name)}: {round(old_loser_rating, 1)} → <b>{round(loser.rating, 1)}</b> ({loser_delta_str})"
            f"{_place_suffix(ranks_before, standings_after, reporter_player_id)}"
        )
        reporter_opponent_id = loser_db_id if reporter_player_id == winner_db_id else winner_db_id
        reporter_is_winner = reporter_player_id == winner_db_id
        await cb_msg(callback).edit_text(
            result_text,
            reply_markup=rematch_kb(
                reporter_opponent_id,
                can_rematch=not match.is_boss_fight,
                share_match_id=match_id if reporter_is_winner else None,
                app_url=_rating_link(callback.from_user.id, ranks_before, reporter_player_id), match_url=_match_link(callback.from_user.id, match_id),
            ),
        )

        if reporter_is_winner:
            # Репортёр — победитель: уведомляем проигравшего (карточка победы
            # ему не положена — кнопка только на экране самого победителя выше)
            await safe_send(
                bot,
                loser.telegram_id,
                f"📋 <b>Результат матча внесён</b>\n\n"
                f"<b>{h(winner.display_name)}</b> победил тебя\n"
                f"Счёт партий: {sets_str}\n\n"
                f"Твой рейтинг: {round(old_loser_rating, 1)} → <b>{round(loser.rating, 1)}</b> ({loser_delta_str})"
                f"{_place_suffix(ranks_before, standings_after, loser.id)}",
                # Реванш (v2.143.0) — как и на экране репортёра, после боссфайта нет
                reply_markup=main_menu_kb(
                    rematch_opponent_id=None if match.is_boss_fight else winner.id,
                    viewer_telegram_id=loser.telegram_id,
                    app_url=_rating_link(loser.telegram_id, ranks_before, loser.id), match_url=_match_link(loser.telegram_id, match_id),
                ),
            )
        else:
            # Репортёр — проигравший (инверсия): уведомляем победителя. У него
            # нет интерактивного экрана результата (тот достался репортёру) —
            # кнопку карточки победы прицепляем прямо к этому уведомлению.
            await safe_send(
                bot,
                winner.telegram_id,
                f"📋 <b>Результат матча внесён</b>\n\n"
                f"Ты победил <b>{h(loser.display_name)}</b>\n"
                f"Счёт партий: {sets_str}\n\n"
                f"Твой рейтинг: {round(old_winner_rating, 1)} → <b>{round(winner.rating, 1)}</b> (+{delta})"
                f"{_place_suffix(ranks_before, standings_after, winner.id)}",
                reply_markup=main_menu_kb(
                    share_match_id=match_id,
                    rematch_opponent_id=None if match.is_boss_fight else loser.id,
                    viewer_telegram_id=winner.telegram_id,
                    app_url=_rating_link(winner.telegram_id, ranks_before, winner.id), match_url=_match_link(winner.telegram_id, match_id),
                ),
            )

        # Новости босс-файта (ачивки, «Новый чемпион» / «Трон удержан») — после результата
        if send_boss_fight_news is not None:
            await send_boss_fight_news()

        # Достижения победителя/проигравшего, пасхалки, серия 10x подряд
        await _award_win_achievements_and_eggs(
            session, bot, winner, loser, final_sets, match, match_id,
            old_winner_rating, old_loser_rating, winner_db_id, loser_db_id,
        )

        # Мгновенные вехи по матчам/очкам — для обоих участников
        await _check_and_send_milestones(session, bot, winner, match)
        await _check_and_send_milestones(session, bot, loser, match)

    # Смена претендента — «обошёл чемпиона» / «Просран шанс» / «ПОТРАЧЕНО»
    await _notify_challenger_status_change(session, bot, match, challenger_before, challenger_before_id)

    # Подтверждаем нажатие ДО рассылки пингов: рассылка идёт по игрокам по очереди
    # и не должна держать кнопку «крутящейся».
    await callback.answer()

    # Побит редкий рекорд клуба — пинг игрокам (см. services/club_records.py)
    await _ping_records_safe(session, bot, records_before)


# ── Карточка «поделиться победой» ────────────────────────────────────────────
# Кнопка на уведомлении о результате — только у победителя (см. confirm_result
# выше, share_match_id прицепляется к обоим местам, где победитель может
# оказаться: его собственный интерактивный экран ИЛИ плоское уведомление,
# если счёт внёс проигравший). По тапу — отдельное сообщение, не трогает
# исходный экран/уведомление. Только для побед, не для ничьих.

@router.callback_query(F.data.startswith("share_card_"))
async def send_share_card(callback: CallbackQuery, session: AsyncSession):
    # Ровно один callback.answer() на путь выполнения — Telegram не даёт
    # ответить на один и тот же callback дважды, второй вызов до пользователя
    # не долетит (алерт «не твоя карточка» иначе никогда бы не показался).
    try:
        match_id = int(cb_data(callback).split("_")[2])
    except (ValueError, IndexError):
        await callback.answer("Некорректные данные.", show_alert=True)
        return

    r = await session.execute(select(Match).where(Match.id == match_id))
    match = r.scalar_one_or_none()
    if not match or match.status != MatchStatus.completed or match.winner_id is None:
        await callback.answer("Матч не найден.", show_alert=True)
        return

    viewer = await get_player(session, callback.from_user.id)
    if not viewer or viewer.id != match.winner_id:
        await callback.answer("Эта карточка не твоя.", show_alert=True)
        return

    await callback.answer()

    loser_id = match.challenged_id if match.winner_id == match.challenger_id else match.challenger_id
    wr = await session.execute(select(Player).where(Player.id == match.winner_id))
    lr = await session.execute(select(Player).where(Player.id == loser_id))
    winner = wr.scalar_one()
    loser = lr.scalar_one()

    # sets_data для побед уже хранится в перспективе победителя — форматируем как есть.
    sets_str = ", ".join(f"{s['w']}:{s['l']}" for s in (match.sets_data or []))
    delta = match.rating_change or 0.0
    report = match_report(match, winner.display_name)

    h2h_line = ""
    h2h_matches = await get_h2h_matches(session, winner.id, loser.id, exclude_match_id=match.id)
    if h2h_matches:
        h2h_line = f"\n<i>{previous_h2h_line(h2h_matches[0], winner.id, match.id)}</i>\n"

    card_text = (
        f"🏆 <b>ПОБЕДА</b>\n\n"
        f"<b>{h(winner.display_name)}</b> обыграл <b>{h(loser.display_name)}</b>\n"
        f"{sets_str}\n\n"
        f"📈 +{delta} pts → <b>{round(winner.rating, 1)}</b> pts\n"
        f"{h2h_line}\n"
        f"<i>{report}</i>"
    )
    try:
        await cb_msg(callback).answer(card_text)
    except Exception:
        logger.exception("Не удалось отправить карточку победы, матч %s", match_id)

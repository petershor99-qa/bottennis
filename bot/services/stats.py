"""Вычисление статистики игрока — общее для личной статистики, публичного
профиля (bot/handlers/profile.py) и еженедельного дайджеста (bot/scheduler.py).

Вынесено из profile.py в сервисный модуль: scheduler.py импортировал эти
функции напрямую из хендлера, что смешивало слои (хендлер — не сервис).
"""
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape as h

from sqlalchemy.ext.asyncio import AsyncSession

from bot.services.achievements import ACHIEVEMENTS_MAP, get_achievements
from bot.services.personal_records import get_personal_records_count
from bot.utils import (
    _ru_plural,
    activity_counts_by_day,
    busiest_msk_hour,
    get_career_matches,
    get_match_counts,
    match_rating_delta,
    msk_hour_and_weekday,
    next_rank_threshold,
    pluralize_losses,
    pluralize_matches,
    pluralize_times,
)


def _compute_player_stats(player, all_matches: list) -> dict:
    """Вычисляет полный набор статистических показателей игрока.

    all_matches — список завершённых матчей, sorted desc(completed_at).
    Возвращает словарь, используемый в show_my_stats и show_player_profile.
    """
    wins = sum(1 for m in all_matches if m.winner_id == player.id)
    draws = sum(1 for m in all_matches if m.winner_id is None)
    losses = len(all_matches) - wins - draws

    boss_fights = [m for m in all_matches if m.is_boss_fight]
    boss_fight_wins = sum(1 for m in boss_fights if m.winner_id == player.id)

    streak = 0
    for m in all_matches:
        if m.winner_id == player.id:
            streak += 1
        else:
            break

    loss_streak = 0
    for m in all_matches:
        if m.winner_id is not None and m.winner_id != player.id:
            loss_streak += 1
        else:
            break

    sets_won = sets_total = 0
    deuce_total = deuce_won = 0
    career_points = 0
    comeback_wins = 0
    win_pts_ratios: list[float] = []
    for m in all_matches:
        if m.sets_data:
            i_am_ch = m.challenger_id == player.id
            i_am_winner = m.winner_id == player.id
            my_match_pts = opp_match_pts = 0
            for s in m.sets_data:
                sets_total += 1
                won_this_set = (
                    (i_am_ch and s["w"] > s["l"]) or (not i_am_ch and s["l"] > s["w"])
                    if m.winner_id is None else
                    (i_am_winner and s["w"] > s["l"]) or (not i_am_winner and s["l"] > s["w"])
                )
                if won_this_set:
                    sets_won += 1
                # Очки, набранные в этой партии — с перспективы игрока (для
                # вех «Копил по очку» и т.д., см. _career_points_and_sets в achievements.py)
                i_am_favored = i_am_ch if m.winner_id is None else i_am_winner
                career_points += s["w"] if i_am_favored else s["l"]
                # Дьюс: партия дошла до 10:10+ и выиграна с отрывом ровно 2
                if max(s["w"], s["l"]) >= 12 and abs(s["w"] - s["l"]) == 2:
                    deuce_total += 1
                    if won_this_set:
                        deuce_won += 1
                # Доминирование (для радара стиля, v2.130.0) — очки победителя
                # в этом матче, sets_data уже в перспективе победителя, поэтому
                # тот же прямой s["w"]/s["l"] без инверсии, что и у камбэка ниже.
                if i_am_winner:
                    my_match_pts += s["w"]
                    opp_match_pts += s["l"]
            # Камбэк (для радара стиля, v2.121.0) — победил, проиграв первые
            # ДВЕ партии. sets_data уже в перспективе победителя, а победитель
            # тут — сам игрок, поэтому s["w"]/s["l"] читаются напрямую, без
            # инверсии (тот же критерий, что у match_report() в utils.py).
            if i_am_winner and len(m.sets_data) >= 2:
                s0, s1 = m.sets_data[0], m.sets_data[1]
                if s0["w"] < s0["l"] and s1["w"] < s1["l"]:
                    comeback_wins += 1
            if i_am_winner and (my_match_pts + opp_match_pts) > 0:
                win_pts_ratios.append(my_match_pts / (my_match_pts + opp_match_pts))

    dominance_score = round(sum(win_pts_ratios) / len(win_pts_ratios) * 100) if win_pts_ratios else 0

    # Незакрытые долги (v2.121.0) — соперники, чей САМЫЙ ПОСЛЕДНИЙ матч против
    # игрока был поражением (и с тех пор реванша не было). all_matches уже
    # отсортирован desc(completed_at), поэтому первое попадание каждого
    # соперника в цикле — это и есть его самый недавний матч с игроком.
    # «У тебя в долгу» (v2.128.0) — зеркало «Незакрытых долгов»: соперники,
    # чей самый последний матч против игрока БЫЛ выигран игроком (реванша с
    # ИХ стороны ещё не было). Тот же проход, та же логика в обратную сторону.
    opp_stats: dict[int, dict] = {}
    unresolved_debts: list[str] = []
    debtors: list[str] = []
    seen_recent: set[int] = set()
    for m in all_matches:
        opp = m.challenged if m.challenger_id == player.id else m.challenger
        if opp.id not in opp_stats:
            opp_stats[opp.id] = {"name": opp.display_name, "wins": 0, "losses": 0, "draws": 0, "total": 0}
        opp_stats[opp.id]["total"] += 1
        if m.winner_id == player.id:
            opp_stats[opp.id]["wins"] += 1
        elif m.winner_id is None:
            opp_stats[opp.id]["draws"] += 1
        else:
            opp_stats[opp.id]["losses"] += 1
        if opp.id not in seen_recent:
            seen_recent.add(opp.id)
            if m.winner_id is not None and m.winner_id != player.id:
                unresolved_debts.append(opp.display_name)
            elif m.winner_id == player.id:
                debtors.append(opp.display_name)

    rated = [m for m in all_matches if m.rating_change is not None]
    avg_delta = best_win = None
    total_earned = total_lost = 0.0
    if rated:
        deltas = [match_rating_delta(m, player.id) for m in rated]
        avg_delta = round(sum(deltas) / len(deltas), 1)
        win_deltas = [match_rating_delta(m, player.id) for m in rated if m.winner_id == player.id]
        best_win = max(win_deltas) if win_deltas else None
        total_earned = round(sum(d for d in deltas if d > 0), 1)
        total_lost = round(abs(sum(d for d in deltas if d < 0)), 1)

    # Стабильность (для радара стиля, v2.121.0) — тот же принцип, что у
    # steadiest_career() в utils.py (клубный рекорд), но за карьеру ОДНОГО
    # игрока и уже переведён в шкалу 0-100: средняя «холостая» амплитуда
    # рейтинга за матч (abs_total - abs(net)) / count — чем ближе к 0, тем
    # ровнее игра (колебания туда-сюда гасят друг друга меньше). Эмпирический
    # коэффициент 3 подобран так, чтобы типичный разброс (~15-20 pts) не
    # сразу обнулял шкалу — не более точная наука, чем другие пороги в файле.
    stability_score = 100.0
    if rated:
        abs_total = sum(abs(d) for d in deltas)
        net = abs(sum(deltas))
        volatility = (abs_total - net) / len(deltas)
        stability_score = max(0.0, 100.0 - volatility * 3)

    # Стрик активности (v2.121.0) — сколько дней ПОДРЯД (МСК) заканчивая
    # последним днём с матчем игрок выходил к столу. Не про победы (это уже
    # streak/best_streak выше) — про сам факт игры изо дня в день.
    activity_streak_days = 0
    day_counts = activity_counts_by_day(all_matches)
    if day_counts:
        d = max(day_counts)
        while d in day_counts:
            activity_streak_days += 1
            d -= timedelta(days=1)

    week_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
    recent_7 = sorted(
        [m for m in all_matches if m.completed_at and m.completed_at >= week_ago],
        key=lambda m: m.completed_at,
    )

    # Тренд за 30 дней — отдельно от «за карьеру»: тот копится бесконечно и
    # не показывает, как дела ПРЯМО СЕЙЧАС.
    month_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    recent_30 = [m for m in all_matches if m.completed_at and m.completed_at >= month_ago]
    trend_30d = round(sum(match_rating_delta(m, player.id) for m in recent_30), 1) if recent_30 else None

    best_streak = cur_s = 0
    for m in reversed(all_matches):
        if m.winner_id == player.id:
            cur_s += 1
            best_streak = max(best_streak, cur_s)
        else:
            cur_s = 0

    total_sets_played = sum(len(m.sets_data) for m in all_matches if m.sets_data)

    first_set_wins = first_set_then_match_wins = 0
    # v2.196.0: камбэк для радара — матч от двух партий, где проиграна первая;
    # ось «Камбэки» — доля выигранных из них (было: победы с 0:2 от всех побед —
    # в формате до двух побед так не отыграться, у всего клуба выходило 0–5%)
    lost_first_total = lost_first_won = 0
    for m in all_matches:
        if not m.sets_data:
            continue
        s0 = m.sets_data[0]
        i_am_winner = m.winner_id == player.id
        i_am_ch = m.challenger_id == player.id
        if m.winner_id is None:
            my_s0 = s0["w"] if i_am_ch else s0["l"]
            op_s0 = s0["l"] if i_am_ch else s0["w"]
        else:
            my_s0 = s0["w"] if i_am_winner else s0["l"]
            op_s0 = s0["l"] if i_am_winner else s0["w"]
        if my_s0 > op_s0:
            first_set_wins += 1
            if m.winner_id == player.id:
                first_set_then_match_wins += 1
        elif my_s0 < op_s0 and len(m.sets_data) >= 2:
            lost_first_total += 1
            if m.winner_id == player.id:
                lost_first_won += 1

    beaten_opponents_count = sum(1 for v in opp_stats.values() if v["wins"] > 0)

    format_counter = Counter(len(m.sets_data) for m in all_matches if m.sets_data)
    fav_format = format_counter.most_common(1)[0] if format_counter else None

    _day_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    # v2.221.0: день недели по МСК, как во всём проекте (было — naive UTC: ночные
    # матчи 00:00–02:59 МСК приписывались предыдущему дню недели)
    day_counter = Counter(msk_hour_and_weekday(m.completed_at)[1] for m in all_matches if m.completed_at)
    if day_counter:
        _idx, best_day_count = day_counter.most_common(1)[0]
        best_day = _day_names[_idx]
    else:
        best_day, best_day_count = None, 0

    # Любимое время (v2.142.0) — час суток (МСК), на который приходится больше всего
    # матчей игрока. Порог ≥3 матчей в этот час — иначе при 1-2 матчах «любимым»
    # становился бы случайный час.
    busiest = busiest_msk_hour(all_matches)
    fav_hour = busiest if busiest and busiest[1] >= 3 else None

    # ── «Умные советы» v2.108.0 — персональные инсайты из уже собранной
    # истории, без новой инфраструктуры. Каждый показывается только при
    # достаточной выборке — тот же принцип порогов, что у остальных пунктов
    # этой функции (top_opp>=2, диплом от 5 ничьих и т.д.).

    # Счастливый день — винрейт по дню недели (НЕ путать с best_day выше,
    # тот про самый ИГРАЕМЫЙ день, этот — про самый ПОБЕДНЫЙ)
    day_wins: dict[int, int] = {}
    day_totals: dict[int, int] = {}
    for m in all_matches:
        if not m.completed_at:
            continue
        wd = msk_hour_and_weekday(m.completed_at)[1]   # v2.221.0: по МСК
        day_totals[wd] = day_totals.get(wd, 0) + 1
        if m.winner_id == player.id:
            day_wins[wd] = day_wins.get(wd, 0) + 1
    lucky_day = None
    best_wr = -1.0
    for wd, total in day_totals.items():
        if total < 3:
            continue
        wr = day_wins.get(wd, 0) / total
        if wr > best_wr:
            best_wr = wr
            lucky_day = (_day_names[wd], int(round(wr * 100)))

    # Момент-анализ — как играешь в матче СРАЗУ ПОСЛЕ поражения
    matches_chrono = list(reversed(all_matches))  # all_matches — desc(completed_at)
    after_loss_wins = after_loss_total = 0
    for i in range(1, len(matches_chrono)):
        prev, cur = matches_chrono[i - 1], matches_chrono[i]
        if prev.winner_id is not None and prev.winner_id != player.id:
            after_loss_total += 1
            if cur.winner_id == player.id:
                after_loss_wins += 1
    post_loss = (
        (int(round(after_loss_wins / after_loss_total * 100)), after_loss_total)
        if after_loss_total >= 3 else None
    )

    # Любимый счёт — самый частый точный счёт ВЫИГРАННОЙ партии (с перспективы игрока)
    won_set_scores: Counter = Counter()
    for m in all_matches:
        if not m.sets_data:
            continue
        i_am_ch = m.challenger_id == player.id
        i_am_winner = m.winner_id == player.id
        i_am_favored = i_am_ch if m.winner_id is None else i_am_winner
        for s in m.sets_data:
            won_this_set = (
                (i_am_ch and s["w"] > s["l"]) or (not i_am_ch and s["l"] > s["w"])
                if m.winner_id is None else
                (i_am_winner and s["w"] > s["l"]) or (not i_am_winner and s["l"] > s["w"])
            )
            if won_this_set:
                my_score = (s["w"], s["l"]) if i_am_favored else (s["l"], s["w"])
                won_set_scores[my_score] += 1
    favorite_score = None
    if won_set_scores:
        (fw, fl), cnt = won_set_scores.most_common(1)[0]
        if cnt >= 2:
            favorite_score = (f"{fw}:{fl}", cnt)

    # Спринтер vs марафонец — винрейт в коротких (1 партия) vs длинных (3+) матчах
    short_wins = short_total = long_wins = long_total = 0
    for m in all_matches:
        if not m.sets_data:
            continue
        n = len(m.sets_data)
        won = m.winner_id == player.id
        if n == 1:
            short_total += 1
            short_wins += won
        elif n >= 3:
            long_total += 1
            long_wins += won
    style_insight = None
    if short_total >= 3 and long_total >= 3:
        short_wr = short_wins / short_total * 100
        long_wr = long_wins / long_total * 100
        if abs(short_wr - long_wr) >= 15:
            style_insight = (
                ("sprinter", round(short_wr), round(long_wr)) if short_wr > long_wr
                else ("marathoner", round(long_wr), round(short_wr))
            )

    # «Подарок»/«Кошмар» — по проценту побед/поражений в очных встречах, не по
    # сырому счётчику (v2.129.0): при частой игре с одним соперником оба
    # счётчика растут одновременно, и один и тот же человек мог оказаться разом
    # и «подарком», и «кошмаром» — бессмысленно. Порог ≥3 встреч — тот же, что
    # и у других процентных инсайтов в этой функции (см. выше), иначе один
    # выигрыш уже давал бы «100% подарок». При равном проценте — у кого больше
    # сыграно встреч (тот же принцип, что у «Равного боя» в рекордах клуба —
    # больше сыгранных матчей убедительнее случайности на малой выборке).
    # Процент считается один раз здесь и кладётся в сам словарь ("rate") —
    # чтобы рендер на экранах статистики/профиля не пересчитывал его повторно.
    best_opp = max(
        (v for v in opp_stats.values() if v["total"] >= 3 and v["wins"] > 0),
        key=lambda x: (x["wins"] / x["total"], x["total"]), default=None,
    )
    if best_opp:
        best_opp = {**best_opp, "rate": round(best_opp["wins"] / best_opp["total"] * 100)}

    nemesis = max(
        (v for v in opp_stats.values() if v["total"] >= 3 and v["losses"] > 0),
        key=lambda x: (x["losses"] / x["total"], x["total"]), default=None,
    )
    if nemesis:
        nemesis = {**nemesis, "rate": round(nemesis["losses"] / nemesis["total"] * 100)}

    return {
        "wins": wins, "draws": draws, "losses": losses,
        "win_rate": int(wins / len(all_matches) * 100) if all_matches else 0,
        "streak": streak, "loss_streak": loss_streak,
        "sets_win_rate": int(sets_won / sets_total * 100) if sets_total else 0,
        "best_opp": best_opp,
        "nemesis": nemesis,
        "top_opp": max(opp_stats.values(), key=lambda x: x["total"], default=None),
        "avg_delta": avg_delta, "best_win": best_win,
        "total_earned": total_earned, "total_lost": total_lost,
        "recent_7": recent_7,
        "best_streak": best_streak,
        "total_sets_played": total_sets_played,
        "first_set_conv": int(first_set_then_match_wins / first_set_wins * 100) if first_set_wins else None,
        "first_set_wins": first_set_wins,
        "lost_first_total": lost_first_total, "lost_first_won": lost_first_won,
        "fav_format": fav_format,
        "best_day": best_day, "best_day_count": best_day_count,
        "fav_hour": fav_hour,
        "beaten_opponents_count": beaten_opponents_count,
        "boss_fights_played": len(boss_fights), "boss_fights_won": boss_fight_wins,
        "trend_30d": trend_30d, "trend_30d_matches": len(recent_30),
        "deuce_total": deuce_total, "deuce_won": deuce_won,
        "sets_won": sets_won, "career_points": career_points,
        "lucky_day": lucky_day, "post_loss": post_loss,
        "favorite_score": favorite_score, "style_insight": style_insight,
        "comeback_wins": comeback_wins, "unresolved_debts": unresolved_debts, "debtors": debtors,
        "stability_score": round(stability_score), "activity_streak_days": activity_streak_days,
        "dominance_score": dominance_score, "dominance_matches": len(win_pts_ratios),
    }


# ── Радар личного стиля (v2.121.0, редизайн v2.130.0) ────────────────────────────
# 6 осей вместо исходных 4 — «На дьюсе» (частота дьюсов, ничего не говорила про
# мастерство) заменена на «Клатч» (винрейт именно НА дьюсе), добавлены
# «Дожимание» (конвертация после выигранной первой партии) и «Доминирование»
# (насколько уверенно даются победы по очкам) — из живой жалобы пользователя,
# что радар с 4 осями почти всегда рисовал тощую, невыразительную фигуру.

def _build_style_radar(s: dict) -> dict[str, float] | None:
    """6 осей личного стиля для радар-графика: винрейт, клатч на дьюсе,
    дожимание матча после 1-й партии, доля побед-камбэков, доминирование по
    очкам в победах, стабильность. None, если ещё не сыграно ни одной партии —
    рисовать радар не из чего."""
    if s["total_sets_played"] == 0:
        return None
    clutch_rate = round(s["deuce_won"] / s["deuce_total"] * 100) if s["deuce_total"] else 0
    lost_first = s.get("lost_first_total", 0)
    comeback_rate = round(s.get("lost_first_won", 0) / lost_first * 100) if lost_first else 0
    conversion = s["first_set_conv"] if s["first_set_conv"] is not None else 0
    return {
        "Винрейт": float(s["win_rate"]),
        "Клатч": float(clutch_rate),
        "Дожимание": float(conversion),
        "Камбэки": float(comeback_rate),
        "Доминирование": float(s["dominance_score"]),
        "Стабильность": float(s["stability_score"]),
    }


def _build_style_narrative(radar: dict[str, float], s: dict) -> str | None:
    """Абзац-репортаж, переводящий сухие проценты радара в понятный текст —
    по прямой просьбе пользователя после живого скриншота (проценты сами по
    себе ничего не объясняют, особенно «Стабильность» — не доля чего-то
    конкретного, а синтетический балл). Показывает только заметные сигналы,
    как «Моя история» — не все оси разом, если нечего сказать. Клатч/дожимание/
    доминирование дополнительно гейтятся размером выборки (те же пороги, что
    у _growth_area) — иначе один случайный дьюс или одна победа рисовали бы
    вывод из выборки в один матч."""
    parts = []

    wr = radar["Винрейт"]
    if wr >= 60:
        parts.append(f"Ты чаще побеждаешь, чем проигрываешь — винрейт {round(wr)}%.")
    elif wr < 40:
        parts.append(f"Победы даются нелегко — винрейт {round(wr)}%.")
    else:
        parts.append(f"Играешь примерно на равных — винрейт {round(wr)}%.")

    if s["deuce_total"] >= 3:
        clutch = radar["Клатч"]
        if clutch >= 60:
            parts.append(f"На дьюсе почти не дрогнешь — выигрываешь {round(clutch)}% таких партий.")
        elif clutch < 35:
            parts.append(f"Дьюс — слабое место: выигрываешь только {round(clutch)}% таких партий.")

    if s["first_set_wins"] >= 3:
        conv = radar["Дожимание"]
        if conv >= 70:
            parts.append(f"Выиграв первую партию, почти всегда дожимаешь матч — {round(conv)}%.")
        elif conv < 40:
            parts.append(f"Выиграв первую партию, часто упускаешь матч — дожимаешь лишь {round(conv)}% раз.")

    # v2.196.0: камбэки — доля побед после проигранной первой партии (тексты утверждены владельцем)
    comeback = radar["Камбэки"]
    if s.get("lost_first_total", 0) >= COMEBACK_MIN_TRIES:
        if comeback >= 35:
            parts.append(f"Проиграв первую партию, выигрываешь матч в {round(comeback)}% случаев — характер не подводит.")
        elif comeback <= 10:
            parts.append("Если первая партия проиграна, матч обычно уходит сопернику — "
                         f"отыгрываешься лишь в {round(comeback)}% случаев.")

    if s["dominance_matches"] >= 3:
        dom = radar["Доминирование"]
        if dom >= 65:
            parts.append("Побеждаешь уверенно, с явным перевесом по очкам.")
        elif dom < 52:
            parts.append("Победы даются на тоненького — по очкам почти вровень с соперником.")

    stability = radar["Стабильность"]
    if stability >= 80:
        parts.append("Рейтинг двигается ровно, без резких качелей.")
    elif stability < 40:
        parts.append("Рейтинг штормит — взлёты и падения через игру.")

    return " ".join(parts) if parts else None


# Правила архетипа — (ось, порог, направление "low", название). Направление
# "low" (True) означает, что архетип срабатывает при значении НИЖЕ порога
# (сейчас только «Американские горки» — низкая стабильность), иначе выше.
# Название взято от игрока, эмодзи не добавлены намеренно: у «Американские
# горки» уже есть устоявшийся 🎢 в дайджестах (bot/scheduler.py) — используем
# тот же термин для узнаваемости; у остальных готового эмодзи в проекте нет,
# придумывать новый не стали, чтобы не плодить несогласованные иконки.
# «Нервы стальные» перевешена с v2.130.0 на «Клатч» (винрейт на дьюсе) — с
# исходной «На дьюсе» (частота дьюсов) название плохо совпадало по смыслу:
# частые дьюсы говорят о ровной игре, а не о крепких нервах.
#
# Порог «Дожимание» поднят с 70 до 85 (v2.130.0, живая жалоба пользователя —
# «Финишер» доставался почти всем): в формате до 2 побед (Bo3/Bo5) выигрыш
# первой партии сам по себе уже сильно фаворитит игрока чисто математически
# (нужно довыиграть меньше партий, чем сопернику) — конверсия 70-80% типична
# почти для любого игрока, а не признак особого умения дожимать. 85%+ —
# уже заметно выше этой структурной базы.
#
# 4 архетипа-«лузера» (v2.130.0, прямая просьба пользователя) — зеркало
# положительных архетипов на низкие значения тех же 4 осей, тот же дух, что
# у loser-ачивок v2.127.0 («Слил 2:0», «Долина слёз» и т.п.). «Доминирование»
# зеркала не получило — узкая победа это не поражение, для лузерского
# архетипа не годится. «Стабильность» уже зеркалена «Американскими горками».
#
# Пороги пересчитаны по реальным данным клуба (v2.154.0, 2026-10-02; 7 игроков, 18-232
# матчей): оси жили в узких диапазонах — Камбэки 0-6% (с 0:2 в формате до 2 побед почти
# не вернуться), Доминирование 54-61%, Клатч 33-61% — и прежние пороги (Феникс 20, Каток
# 65, Нервы стальные 60, Сдувается 30) не срабатывали ни у кого, а «Точка невозврата»
# (камбэков 0) доставалась любому, кто просто не попадал в 0:2. Теперь: Феникс >=8,
# Каток >=60, Нервы стальные >=55, Финишер >=80, Метроном >=75, Донор <=35, Сдувается
# <=65 (нижние пороги включительно); «Точка невозврата» убрана. Нет ни одного срабатывания — «Универсал» (не пустота).
NEUTRAL_ARCHETYPE = "Универсал"
# v2.196.0 (по прод-базе 2026-10-16, 7 игроков): новая ось «Камбэки» 0–42%, медиана 15;
# «Феникс» от 30, «Донор рейтинга» до 35 (при 40 выпадал троим из семи). Камбэки
# считаются от COMEBACK_MIN_TRIES матчей с проигранной первой партией.
COMEBACK_MIN_TRIES = 10

_ARCHETYPE_RULES: list[tuple[str, float, bool, str]] = [
    ("Винрейт", 60.0, False, "Терминатор"),
    ("Клатч", 55.0, False, "Нервы стальные"),
    ("Дожимание", 80.0, False, "Финишер"),
    ("Доминирование", 60.0, False, "Каток"),
    ("Камбэки", 30.0, False, "Феникс"),          # v2.196.0: новая формула оси, было 8
    ("Стабильность", 75.0, False, "Метроном"),
    ("Стабильность", 40.0, True, "🎢 Американские горки"),
    ("Винрейт", 35.0, True, "Донор рейтинга"),   # v2.196.0: было 40 — выпадал троим из семи
    ("Клатч", 35.0, True, "Мандраж"),
    ("Дожимание", 55.0, True, "Сдувается"),
]

# Минимальная выборка под каждую ось (v2.155.0): архетип по оси даётся, только если
# за ней стоит достаточно данных. Иначе игрок с одной победой получал «Дожимание 100%»
# и «Финишера» (на проде у игрока с 18 матчами: Дожимание по 1 победе, Клатч по 3
# дьюсам, Доминирование по 1 матчу). Радар без статистики (s=None) — без проверок.
_AXIS_SAMPLE_GATES: dict[str, tuple[str, int]] = {
    "Клатч": ("deuce_total", 5),            # дьюсов
    "Дожимание": ("first_set_wins", 5),     # побед в 1-й партии
    "Доминирование": ("dominance_matches", 5),  # выигранных матчей
    "Камбэки": ("lost_first_total", COMEBACK_MIN_TRIES),  # матчей с проигранной 1-й партией (v2.196.0)
}
_MATCHES_FOR_STABILITY = 10                  # матчей для «Метронома»/«Американских горок»


def _axis_has_sample(axis: str, s: dict | None) -> bool:
    if s is None:
        return True
    if axis == "Стабильность":
        return s["wins"] + s["draws"] + s["losses"] >= _MATCHES_FOR_STABILITY
    gate = _AXIS_SAMPLE_GATES.get(axis)
    return gate is None or s.get(gate[0], 0) >= gate[1]


def _style_archetype(radar: dict[str, float], s: dict | None = None) -> str:
    """Титул по самой ярко выраженной оси радара — та, что дальше всех ушла
    за свой порог. Если ни одна ось не выделяется (все в среднем диапазоне) —
    нейтральный «Универсал» (v2.154.0; раньше None и пустая строка архетипа —
    игрок думал, что стиль «не посчитался»). s — статистика игрока
    (_compute_player_stats): по оси без достаточной выборки архетип не даётся
    (_AXIS_SAMPLE_GATES, v2.155.0)."""
    best_label: str | None = None
    best_margin = -1.0
    for axis, threshold, is_low, label in _ARCHETYPE_RULES:
        if not _axis_has_sample(axis, s):
            continue
        value = radar[axis]
        margin = (threshold - value) if is_low else (value - threshold)
        if margin >= 0 and margin > best_margin:
            best_margin = margin
            best_label = label
    return best_label or NEUTRAL_ARCHETYPE


def _closest_archetype_hint(radar: dict[str, float], s: dict | None = None) -> str | None:
    """Подсказка для «Универсала» (v2.159.0): к какому архетипу игрок ближе всего
    и по какой оси чего не хватает. Только «положительные» архетипы (порог
    «не ниже»): «ближе всего к Донору рейтинга» — не подсказка. Оси без нужной
    выборки пропускаются (как в _style_archetype). None, если подсказывать нечего."""
    # Сравниваем ОТНОСИТЕЛЬНЫЙ разрыв (доля порога): оси живут в разных диапазонах
    # (Камбэки — единицы процентов при пороге 8, Клатч — десятки при пороге 55), и по
    # абсолютным пунктам всегда выигрывал бы самый «низкий» порог.
    best: tuple[float, float, str, str] | None = None
    for axis, threshold, is_low, label in _ARCHETYPE_RULES:
        if is_low or not _axis_has_sample(axis, s):
            continue
        gap = threshold - radar[axis]
        if gap > 0 and (best is None or gap / threshold < best[0]):
            best = (gap / threshold, gap, axis, label)
    if best is None:
        return None
    _relative, gap, axis_name, label_name = best
    points = max(1, math.ceil(gap))
    return (
        f"🧭 Ближе всего к «{label_name}»: не хватает "
        f"{_ru_plural(points, 'пункта', 'пунктов', 'пунктов')} по оси «{axis_name}»"
    )


# Короткая расшифровка каждого архетипа (v2.130.0) — по прямой просьбе
# пользователя: сам ярлык («Финишер», «Каток») ничего не объяснял без
# контекста, приходилось догадываться. Ключи — те же названия, что в
# _ARCHETYPE_RULES выше.
_ARCHETYPE_DESCRIPTIONS: dict[str, str] = {
    "Терминатор": "выигрываешь чаще, чем проигрываешь, и с солидным отрывом",
    "Нервы стальные": "на дьюсе почти не дрогнешь — берёшь верх в решающие моменты",
    "Финишер": "взял первую партию — матч почти всегда за тобой",
    "Каток": "побеждаешь уверенно, с большим перевесом по очкам",
    "Феникс": "умеешь отыгрываться после проигранной первой партии — характер решает исход",
    "Метроном": "рейтинг двигается ровно, без резких качелей",
    "🎢 Американские горки": "рейтинг штормит — взлёты и падения через игру",
    "Донор рейтинга": "проигрываешь чаще, чем выигрываешь",
    "Мандраж": "теряешься именно на дьюсе — решающие очки не твоя сильная сторона",
    "Сдувается": "взял первую партию — а матч почти всегда упускаешь",
    NEUTRAL_ARCHETYPE: "ровный игрок: без явных перекосов по всем осям",
}


def _archetype_description(archetype: str) -> str | None:
    """Короткая расшифровка архетипа для подписи под радаром, см. выше."""
    return _ARCHETYPE_DESCRIPTIONS.get(archetype)


# Короткая расшифровка каждой оси радара (v2.130.0) — та же жалоба
# пользователя, что и у архетипов: «Клатч 56%» ничего не говорит без
# пояснения, что это вообще такое. Порядок ключей совпадает с порядком осей
# в _build_style_radar — используется для построения подписи в том же порядке,
# что и на самом графике.
AXIS_GLOSSARY: dict[str, str] = {
    "Винрейт": "доля побед",
    "Клатч": "винрейт на дьюсе",
    "Дожимание": "довёл матч после победы в 1-й партии",
    "Камбэки": "доля побед в матчах, где проиграна первая партия",
    "Доминирование": "перевес по очкам в победах",
    "Стабильность": "ровность рейтинга",
}


# ── Сравнение стилей двух игроков (v2.138.0) ────────────────────────────────────
# Разница по оси меньше STYLE_COMPARE_MIN_DIFF пунктов считается «поровну» —
# на 5-7 игроках и малой выборке разница в 1-3 пункта это шум, а не преимущество.
STYLE_COMPARE_MIN_DIFF = 5


def _compare_styles(
    radar_a: dict[str, float], radar_b: dict[str, float],
) -> tuple[list[str], list[str]]:
    """Оси, по которым A заметно сильнее B, и наоборот. Все шесть осей — «чем
    больше, тем лучше», поэтому сравнение прямое. Порядок — как на радаре."""
    a_better = [n for n in radar_a if radar_a[n] - radar_b[n] >= STYLE_COMPARE_MIN_DIFF]
    b_better = [n for n in radar_a if radar_b[n] - radar_a[n] >= STYLE_COMPARE_MIN_DIFF]
    return a_better, b_better


def _style_comparison_caption(
    name_b: str, radar_a: dict[str, float], radar_b: dict[str, float],
    s_a: dict | None = None, s_b: dict | None = None,
) -> str:
    """Подпись под графиком сравнения. A — тот, кто смотрит («Ты»), B — соперник
    (name_b, уже НЕ экранированное — экранируется здесь). Укладывается в лимит
    подписи к фото (1024) с большим запасом — см. тест."""
    nb = h(name_b)
    lines = [f"🕸 <b>Сравнение стилей</b>\n<b>Ты</b> 🆚 <b>{nb}</b>"]

    arch_a, arch_b = _style_archetype(radar_a, s_a), _style_archetype(radar_b, s_b)
    lines.append(f"🏷 Ты — <b>{arch_a}</b>, {nb} — <b>{arch_b}</b>")

    axes = []
    for axis in radar_a:
        va, vb = round(radar_a[axis]), round(radar_b[axis])
        if radar_a[axis] - radar_b[axis] >= STYLE_COMPARE_MIN_DIFF:
            axes.append(f"{axis}: <b>{va}%</b> vs {vb}%")
        elif radar_b[axis] - radar_a[axis] >= STYLE_COMPARE_MIN_DIFF:
            axes.append(f"{axis}: {va}% vs <b>{vb}%</b>")
        else:
            axes.append(f"{axis}: {va}% vs {vb}%")
    lines.append("<i>" + "\n".join(axes) + "</i>")

    a_better, b_better = _compare_styles(radar_a, radar_b)
    if a_better:
        lines.append(f"💪 Ты сильнее: {', '.join(a_better)}")
    if b_better:
        lines.append(f"🎯 {nb} сильнее: {', '.join(b_better)}")
    if not a_better and not b_better:
        lines.append(
            f"🤝 Стили почти одинаковые — все оси в пределах {STYLE_COMPARE_MIN_DIFF} пунктов"
        )
    return "\n\n".join(lines)


# ── «Есть над чем поработать» (v2.125.0) ────────────────────────────────────────
# Зеркало _style_archetype выше — там ищем самую сильную черту, здесь самую
# слабую среди трёх кандидатов (дьюс/конвертация лидерства/стабильность).
# Показывается ОДНА строка — самая выраженная слабость, только если сэмпл
# достаточен и показатель заметно хуже нормы. Тишина, если ничего не проседает
# (тот же принцип, что у архетипа — не натягиваем вывод на пустом месте).

def _growth_area(s: dict) -> str | None:
    candidates: list[tuple[float, str]] = []

    if s["deuce_total"] >= 3:
        deuce_wr = s["deuce_won"] / s["deuce_total"] * 100
        if deuce_wr < 40:
            candidates.append((
                40 - deuce_wr,
                f"🎯 На дьюсе выигрываешь только {round(deuce_wr)}% партий — "
                f"можно потренировать нервы в концовке.",
            ))

    if s["first_set_wins"] >= 3 and s["first_set_conv"] is not None and s["first_set_conv"] < 50:
        candidates.append((
            50 - s["first_set_conv"],
            f"🎯 Выиграв первую партию, дожимаешь матч только в {s['first_set_conv']}% "
            f"случаев — есть над чем поработать.",
        ))

    if s["stability_score"] < 40:
        candidates.append((
            40 - s["stability_score"],
            "🎯 Рейтинг у тебя скачет сильнее обычного — стабильность обычно приходит с объёмом игр.",
        ))

    if not candidates:
        return None
    return max(candidates, key=lambda c: c[0])[1]


# ── Индекс легенды (v2.127.0) ────────────────────────────────────────────────────
# Композитный балл декорированности карьеры — НЕ мера силы игрока (та уже видна
# отдельно как рейтинг): сколько трофеев накопил. Личные рекорды дороже всего
# (их всего 7 на игрока, ачивок 52+ — дешевле поштучно). Серия считается только
# от 2 побед подряд (max(0, best_streak-1)) — единичная «серия» не бонус.
# Показывается и на личной статистике, и на публичном профиле — в отличие от
# _growth_area (слабость показываем только себе), это чисто хвастовской стат,
# показать другим не стыдно.

def _legend_index(s: dict, achievements_count: int, personal_records_count: int, is_champion: bool) -> int:
    return (
        achievements_count * 3
        + personal_records_count * 5
        + s["boss_fights_won"] * 4
        + max(0, s["best_streak"] - 1) * 2
        + (10 if is_champion else 0)
    )


async def _legend_indices(session: AsyncSession, players: list) -> dict[int, int]:
    """Индекс легенды для ВСЕХ переданных игроков разом — нужен для позиции в
    клубе («#2 из 6») рядом с личным значением. Тот же класс стоимости, что у
    «Матрицы доминирования»/«Индекса формы» (полный скан клуба на каждом
    рендере) — на масштабе 5-7 игроков не проблема."""
    result: dict[int, int] = {}
    for p in players:
        # with_opponents=True: _compute_player_stats читает m.challenger/m.challenged
        # (opp.display_name для best_opp/nemesis) — без eager load это лишняя
        # неявная зависимость от того, что игроки клуба уже в identity map.
        matches = await get_career_matches(session, p.id, with_opponents=True)
        s = _compute_player_stats(p, matches)
        pr_count = await get_personal_records_count(session, p.id)
        result[p.id] = _legend_index(s, len(get_achievements(p)), pr_count, p.is_champion)
    return result


async def _legend_index_with_rank(session: AsyncSession, player, players_all: list) -> tuple[int, int, int]:
    """(индекс, место в клубе, всего игроков) для ОДНОГО игрока — обёртка над
    _legend_indices(), чтобы вызывающему (profile.py) не считать ранжирование
    самому.

    v2.204.0: место — среди игравших (как в рейтинге), иначе «#7 из 8» рядом с
    «#7 из 7»: зарегистрированный без единого матча занимал строку в индексе."""
    counts = await get_match_counts(session)
    field = [p for p in players_all if counts.get(p.id, 0) > 0 or p.id == player.id]
    indices = await _legend_indices(session, field)
    my_index = indices[player.id]
    ranked = sorted(indices.items(), key=lambda kv: -kv[1])
    my_rank = next(i for i, (pid, _) in enumerate(ranked, start=1) if pid == player.id)
    return my_index, my_rank, len(field)


# ── Career narrative (v2.112.0) ─────────────────────────────────────────────────
# «Моя история» показывала сухой список цифр — по просьбе пользователя добавлен
# абзац-репортаж перед ним, той же идеей, что match_report() (bot/utils.py):
# склейка готовых фраз по доступным сигналам, а не генерация с нуля. Сигналы —
# те же «умные советы» (lucky_day/post_loss/favorite_score/style_insight), что
# уже показываются на «Статистике» отдельными строками; здесь — связным текстом.

_DAY_LOCATIVE = {
    "Пн": "понедельникам", "Вт": "вторникам", "Ср": "средам", "Чт": "четвергам",
    "Пт": "пятницам", "Сб": "субботам", "Вс": "воскресеньям",
}

_OPENING_DOMINANT = [
    "На столе тебе почти нет равных: винрейт держится на {wr}%.",
    "Ты один из тех, с кем в клубе стараются не пересекаться лишний раз — {wr}% побед говорят сами за себя.",
    "{wr}% побед — ты играешь в клубе на своей волне, редко кто может ответить.",
]
_OPENING_EVEN = [
    "Ты играешь ровно — {wr}% побед, без резких взлётов и провалов.",
    "На столе примерно фифти-фифти: {wr}% побед, борьба идёт на равных.",
    "{wr}% побед — крепкий средний уровень, тут решает не рейтинг, а день.",
]
_OPENING_STRUGGLING = [
    "Пока побеждать получается реже, чем хотелось бы — {wr}% побед, но каждая тем ценнее.",
    "{wr}% побед — путь непростой, но ты продолжаешь выходить к столу.",
    "На столе сейчас тяжело — {wr}% побед, но кто не проигрывал, тот не играл.",
]


def _build_career_narrative(player, s: dict) -> str | None:
    """Абзац-репортаж по карьере игрока для «Моей истории» — вместо сухого
    списка. None при < 5 матчей: слишком мало данных для честного портрета,
    получилась бы либо пустая, либо натянутая на пустом месте фраза.
    """
    total = s["wins"] + s["draws"] + s["losses"]
    if total < 5:
        return None

    wr = s["win_rate"]
    pool = _OPENING_DOMINANT if wr >= 65 else _OPENING_EVEN if wr >= 45 else _OPENING_STRUGGLING
    parts = [pool[player.id % len(pool)].format(wr=wr)]

    if s["style_insight"]:
        style, own_wr, other_wr = s["style_insight"]
        if style == "sprinter":
            parts.append(f"Короткие матчи — твоя стихия: {own_wr}% побед против {other_wr}% в затяжных.")
        else:
            parts.append(f"Ты марафонец: {own_wr}% побед в длинных матчах против {other_wr}% в скоротечных.")

    if s["lucky_day"]:
        day, day_wr = s["lucky_day"]
        loc = _DAY_LOCATIVE.get(day, day)
        parts.append(f"Особенно удачно играется по {loc} — {day_wr}% побед именно в этот день.")

    if s["post_loss"]:
        pl_wr, pl_n = s["post_loss"]
        if pl_wr >= 50:
            parts.append(
                f"После поражений не раскисаешь — отыгрываешься в {pl_wr}% случаев "
                f"(из {pluralize_matches(pl_n)})."
            )
        else:
            parts.append(
                f"После поражений тяжеловато вернуться в колею — только {pl_wr}% побед в следующем матче "
                f"(из {pluralize_matches(pl_n)})."
            )

    if s["favorite_score"]:
        score, cnt = s["favorite_score"]
        parts.append(f"Любимый счёт партии — <b>{score}</b>, случался уже {pluralize_times(cnt)}.")

    nemesis = s["nemesis"]
    if nemesis and nemesis["losses"] >= 3:
        parts.append(
            f"Особый разговор — <b>{h(nemesis['name'])}</b>: "
            f"{pluralize_losses(nemesis['losses'])} от одного соперника, есть над чем поработать."
        )

    if s["boss_fights_played"] > 0:
        if player.is_champion:
            parts.append("И прямо сейчас держишь трон клуба — попробуй его отними.")
        elif s["boss_fights_won"] > 0:
            parts.append(f"В боссфайтах уже {s['boss_fights_won']}/{s['boss_fights_played']} — трон видел твою силу.")

    return " ".join(parts)


# ── Achievement progress ──────────────────────────────────────────────────────

def _progress_bar(ratio: float, width: int = 10) -> str:
    """Текстовый прогресс-бар из █/░ (v2.119.0) — обычные юникод-символы,
    Telegram рендерит их как простой текст, никакой спецподдержки не нужно
    (работает и в HTML parse_mode, и без него, на любом клиенте).

    int(), не round() — ratio всегда < 1.0 (вызывающий уже отфильтровал
    достигнутые цели), поэтому округление в большую сторону могло бы
    показать бар полностью заполненным для ещё не выполненной цели.
    """
    filled = max(0, min(width, int(ratio * width)))
    return "█" * filled + "░" * (width - filled)


def nearest_achievements(player, s: dict, total_players: int) -> list[tuple[float, str, int, int, str]]:
    """Незаработанные счётные ачивки с прогрессом, от самой близкой:
    [(доля 0..1, id ачивки, сейчас, цель, единица)]. Общий источник для строки
    цели в боте и «ближайших ачивок» в Mini App (v2.168.0)."""
    earned = set(get_achievements(player))
    total_matches = s["wins"] + s["draws"] + s["losses"]
    if total_matches == 0:
        return []
    streak = s["streak"]
    candidates: list[tuple[float, str, int, int, str]] = []

    def _add(ach_id: str, current: int, target: int, unit: str, ratio: float | None = None) -> None:
        if ach_id in earned:
            return
        if not ACHIEVEMENTS_MAP.get(ach_id):
            return
        if ratio is None:
            ratio = current / target
        candidates.append((ratio, ach_id, current, target, unit))

    if streak > 0:
        _add("hat_trick", streak, 3, "побед подряд")
        _add("im_on_fire", streak, 5, "побед подряд")
        _add("god_mode", streak, 10, "побед подряд")
    _add("fifty", total_matches, 50, "матчей")
    _add("veteran", total_matches, 100, "матчей")
    _add("legend", total_matches, 200, "матчей")
    _add("workhorse", total_matches, 500, "матчей")
    _add("monument", total_matches, 750, "матчей")
    _add("superstar", total_matches, 1000, "матчей")
    _add("point_saver", s["career_points"], 4000, "очков")
    _add("sturdy_grinder", s["career_points"], 8000, "очков")
    _add("point_farmer", s["career_points"], 12000, "очков")
    _add("set_sniper", s["sets_won"], 200, "партий")
    _add("set_veteran", s["sets_won"], 500, "партий")
    _add("set_legend", s["sets_won"], 1000, "партий")
    if s["draws"] > 0:
        _add("diplomat", s["draws"], 5, "ничьих")
    opp_count = max(total_players - 1, 1)
    _add("collector", s["beaten_opponents_count"], opp_count, "соперников")
    # Прогресс рейтинга считаем от стартовой 1000, а не от нуля: иначе ratio
    # 1000/1200 = 0.83 почти всегда побеждает и цель «Рейтинг 1200» вытесняет все остальные.
    _add(
        "rating_1200", int(player.rating), 1200, "pts рейтинга",
        ratio=(player.rating - 1000.0) / 200.0,
    )

    valid = [c for c in candidates if c[0] < 1.0]
    return sorted(valid, key=lambda c: -c[0])


def _nearest_achievement_progress(
    player, s: dict, total_players: int, rank_goal_shown: bool = False,
) -> str | None:
    """Возвращает строку прогресса до ближайшей незаработанной счётной ачивки или None.

    rank_goal_shown — рядом уже показано «До звания …»: если следующее звание начинается
    с 1200 (как ачивка «Рейтинг 1200»), одну и ту же цель дважды не показываем (v2.212.0)."""
    nearest = nearest_achievements(player, s, total_players)
    if rank_goal_shown and next_rank_threshold(player.rating) == 1200:
        nearest = [c for c in nearest if c[1] != "rating_1200"]
    if not nearest:
        return None
    ratio, ach_id, current, target, unit = nearest[0]
    a = ACHIEVEMENTS_MAP[ach_id]
    return f"⏳ Цель: {a.emoji} {a.name}: {current}/{target} {unit}\n{_progress_bar(ratio)}"

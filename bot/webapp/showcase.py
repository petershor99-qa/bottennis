"""Витрина профиля. Доступность всегда определяется по данным клуба."""
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.models import Match, Player, ProfileLook
from bot.services.achievements import ACHIEVEMENTS_LIST, get_achievements
from bot.utils import get_career_matches
from bot.webapp.api import _achievement_icon, achievement_tier


def choices(player: Player, matches: list[Match]) -> dict:
    wins = sum(m.winner_id == player.id for m in matches)
    earned = set(get_achievements(player))
    badges = [
        {"id": a.id, "name": a.name, "desc": a.desc, "icon": _achievement_icon(a.id),
         "tier": achievement_tier(a.id), "earned": True}
        for a in ACHIEVEMENTS_LIST if not a.hidden and a.id in earned
    ]
    return {
        "frames": [key for key, n in (("default", 0), ("bronze", 1), ("gold", 10)) if wins >= n],
        "backdrops": [key for key, n in (("default", 0), ("gym", 5), ("wood", 20)) if len(matches) >= n],
        "badges": badges,
    }


def look_payload(row: ProfileLook | None, options: dict, own: bool) -> dict:
    badges = {a["id"]: a for a in options["badges"]}
    result = {
        "frame": row.frame if row and row.frame in options["frames"] else "default",
        "backdrop": row.backdrop if row and row.backdrop in options["backdrops"] else "default",
        "trophies": [badges[k] for k in row.trophies if k in badges][:3] if row else [],
    }
    if own:
        result["options"] = options
    return result


async def save_look(session: AsyncSession, viewer: Player, body: object) -> dict | None:
    if not isinstance(body, dict) or set(body) != {"frame", "backdrop", "trophies"}:
        return None
    ids = body["trophies"]
    if not isinstance(ids, list) or len(ids) > 3 or not all(isinstance(k, str) for k in ids):
        return None
    options = choices(viewer, await get_career_matches(session, viewer.id))
    if (body["frame"] not in options["frames"] or body["backdrop"] not in options["backdrops"]
            or len(set(ids)) != len(ids) or not set(ids) <= {a["id"] for a in options["badges"]}):
        return None
    stmt = insert(ProfileLook).values(player_id=viewer.id, **body)
    await session.execute(stmt.on_conflict_do_update(index_elements=["player_id"], set_=body))
    await session.commit()
    return look_payload(ProfileLook(player_id=viewer.id, **body), options, True)

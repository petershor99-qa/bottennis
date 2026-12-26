"""Витрина профиля: выдача, права владельца, сохранение и границы расчётов."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from bot.db.models import Base, Player, ProfileLook
from bot.services.achievements import ACHIEVEMENTS_LIST
from bot.webapp.api import achievements_payload
from bot.webapp.api_personal import main_rival
from bot.webapp.showcase import choices, look_payload
from tests.conftest import _completed
from tests.test_v2177 import TODAY, _club, client  # noqa: F401

VISIBLE = [a.id for a in ACHIEVEMENTS_LIST if not a.hidden]
SECRET = next(a.id for a in ACHIEVEMENTS_LIST if a.hidden)
DEFAULT = {"frame": "default", "backdrop": "default", "trophies": []}


def games(a, b, results):
    return [_completed(a, b, {"w": a.id, "l": b.id, "d": None}[r], 5.0, TODAY + timedelta(minutes=i))
            for i, r in enumerate(results)]


@pytest.mark.parametrize("record,frame,bg", [
    ("", "default", "default"), ("w", "bronze", "default"), ("wddd", "bronze", "default"),
    ("lllll", "default", "gym"), ("w" * 9, "bronze", "gym"), ("w" * 10, "gold", "gym"),
    ("w" * 19, "gold", "gym"), ("w" * 20, "gold", "wood"),
])
async def test_unlocks(db, record, frame, bg):
    a, b, _ = await _club(db)
    opts = choices(a, games(a, b, record))
    assert opts["frames"][-1] == frame and opts["backdrops"][-1] == bg
    assert look_payload(None, opts, False) == DEFAULT


async def test_unlocks_rechecked_when_history_changes(db):
    a, _, _ = await _club(db)
    saved = ProfileLook(player_id=a.id, frame="gold", backdrop="wood", trophies=[VISIBLE[0], SECRET])
    assert look_payload(saved, choices(a, []), False) == DEFAULT


async def test_regular_categories_ignore_secrets_but_not_empty_groups(db):
    a, *_ = await _club(db)
    a.achievements = json.dumps(VISIBLE)
    cats = achievements_payload(a)["categories"]
    assert any(c["complete"] for c in cats)
    for c in cats:
        assert c["complete"] == any(i.get("id") in VISIBLE for i in c["items"])
    a.achievements = "[]"
    assert not any(c["complete"] for c in achievements_payload(a)["categories"])


async def test_difficult_rival(db):
    a, b, c = await _club(db)
    players = {b.id: b, c.id: c}
    def rival(ms):
        return main_rival(ms, a.id, players, difficult=True)
    assert rival(games(a, b, "llll")) is None
    assert rival(games(a, b, "lllddw")) is None
    assert rival(games(a, b, "llldd"))["id"] == b.id
    assert rival(games(a, b, "llldd") + games(a, c, "llllw"))["id"] == c.id


async def test_owner_only_and_order_after_reload(client):  # noqa: F811
    a, b = client.ids["a"], client.ids["b"]
    async with client.factory() as db:
        owner = await db.get(Player, a)
        owner.achievements = json.dumps(VISIBLE[:4] + [SECRET])
        await db.commit()
    url = "/api/profile/look"
    data = dict(DEFAULT, frame="bronze", trophies=VISIBLE[2::-1])
    assert (await client.post(url, json=data)).status == 401
    assert (await client.post(url, headers=client.auth, json=data)).status == 200
    own = await (await client.get(f"/api/player/{a}", headers=client.auth)).json()
    assert [t["id"] for t in own["look"]["trophies"]] == data["trophies"]
    assert len(own["look"]["options"]["badges"]) == 4
    other = await (await client.get(f"/api/player/{b}", headers=client.auth)).json()
    assert other["look"] == DEFAULT and "difficult" not in other["personal"]
    for change in ({"player_id": b}, {"frame": "gold"}, {"backdrop": "gym"}, {"trophies": [SECRET]},
                   {"trophies": [VISIBLE[5]]}, {"trophies": VISIBLE[:4]}, {"trophies": [VISIBLE[0]] * 2},
                   {"trophies": [{}]}, {"frame": []}, {"trophies": "abc"}):
        assert (await client.post(url, headers=client.auth, json={**data, **change})).status == 400
    async with client.factory() as db:
        assert (await db.get(ProfileLook, a)).trophies == data["trophies"]
        assert await db.get(ProfileLook, b) is None
    assert (await client.post(url, headers=client.auth, json=DEFAULT)).status == 200
    async with client.factory() as db:
        assert (await db.get(ProfileLook, a)).trophies == []


async def test_additive_schema_for_existing_club(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.sqlite'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[
                t for t in Base.metadata.sorted_tables if t is not ProfileLook.__table__]))
            async with AsyncSession(conn) as old:
                old.add(Player(telegram_id=10001, display_name="Игрок", rating=1234.5))
                await old.commit()
            assert not await conn.run_sync(lambda c: inspect(c).has_table("profile_looks"))
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(Base.metadata.create_all)
            assert await conn.run_sync(lambda c: inspect(c).has_table("profile_looks"))
            assert (await conn.exec_driver_sql("SELECT rating FROM players")).scalar_one() == 1234.5
    finally:
        await engine.dispose()


async def test_profile_hot_streak_ends_on_draw(client):  # noqa: F811
    a, b = client.ids["a"], client.ids["b"]

    async def profile():
        return await (await client.get(f"/api/player/{a}", headers=client.auth)).json()

    async with client.factory() as db:
        owner, other = await db.get(Player, a), await db.get(Player, b)
        for i, winner in enumerate([a, a, a, None]):
            db.add(_completed(owner, other, winner, 5.0, TODAY + timedelta(minutes=10 + i)))
            await db.commit()
            assert (await profile())["hot"] == (i == 2)


def test_styles_keep_properties_and_inline_comments(tmp_path):
    from bot.webapp.assets import Assets

    css = b'/* heading\n   on two lines */\na:hover {content:"/* x */"}\n.b/**/.c {color:red}\n'
    (tmp_path / "app.css").write_bytes(css)
    assert Assets(tmp_path).get("app.css").body == css.split(b"*/\n", 1)[1]

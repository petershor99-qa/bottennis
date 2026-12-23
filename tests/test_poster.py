"""Регресс оформления и данных v2.225.0."""
import os
from pathlib import Path

from bot.webapp import api_club
from bot.webapp.api import achievements_payload
from bot.webapp.assets import Assets
from tests.conftest import _completed, _player
from tests.test_app_content import NOW, _club

STATIC = Path(__file__).resolve().parents[1] / "webapp" / "static"


def test_poster_assets_are_versioned_and_small():
    assets = Assets(STATIC)
    images = list(STATIC.glob("poster-*.webp"))
    assert len(images) == 11
    assert sum(p.stat().st_size for p in images) < 32 * 1024
    for p in images:
        assert assets.get(p.name).content_type == "image/webp"
        assert p.read_bytes()[8:12] == b"WEBP"
        assert assets.url(p.name).removeprefix("static/").encode() in assets.get("app.css").body


def test_replacing_art_invalidates_cached_css(tmp_path):
    (tmp_path / "app.css").write_text('b{background:url("poster-gym.webp")}')
    art = tmp_path / "poster-gym.webp"
    art.write_bytes(b"old")
    assets = Assets(tmp_path)
    old = assets.get("app.css").version
    art.write_bytes(b"new")
    os.utime(art, (art.stat().st_atime, art.stat().st_mtime + 10))
    assert old != assets.get("app.css").version


async def test_chart_day_uses_actual_floor_adjusted_delta(db):
    a, b, _, epic, _ = await _club(db)
    epic.challenged_delta = -2.5
    await db.commit()
    assert (await api_club.chart_payload(db, b))["points"][0]["delta"] == -2.5
    assert (await api_club.chart_payload(db, a))["points"][-1]["delta"] == 20.0


async def test_rare_only_counts_active_players_and_requires_owner(db):
    a, *_ = await _club(db)
    fourth = _player(99001, "Игрок")
    db.add(fourth)
    await db.flush()
    assert not (await api_club.achievements_extras(db, a))["per_ach"]["hat_trick"]["rare"]
    db.add(_completed(a, fourth, a.id, 5.0, NOW))
    await db.commit()
    info = (await api_club.achievements_extras(db, a))["per_ach"]
    assert info["hat_trick"]["rare"]
    assert not info["press_start"]["rare"]
    assert not info["phoenix"]["rare"]


async def test_hidden_badges_have_no_searchable_metadata(db):
    a, *_ = await _club(db)
    hidden = [x for c in achievements_payload(a)["categories"] for x in c["items"] if x.get("hidden")]
    assert hidden
    assert all(x["name"] == "?" and "id" not in x and "rare" not in x for x in hidden)

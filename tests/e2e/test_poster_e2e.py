"""Переходы и состояния экранов «Спортивной афиши»."""
import pytest

from tests.e2e.conftest import open_page, wait_screen


def back(page):
    previous = page.url
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    page.wait_for_function("old => location.href !== old", arg=previous, timeout=3000)
    wait_screen(page)


@pytest.mark.parametrize("width", [320, 360, 390, 430])
@pytest.mark.parametrize("dark", [False, True])
def test_profile_tabs_search_hidden_and_back(browser, base_url, width, dark):
    page = open_page(browser, f"{base_url}/preview{'?dark=1' if dark else ''}#/player/1",
                     width=width, dark=dark, touch=True)
    wait_screen(page)
    page.wait_for_selector(".trend-area .chart")
    assert page.locator(".chart").count() == 1
    page.locator(".profile-tabs .seg").nth(2).tap()
    page.wait_for_selector(".badge-search")
    assert page.locator(".player-card.compact").count() == 1
    assert page.locator(".profile-tabs [aria-pressed=true]").inner_text() == "Ачивки"
    page.locator(".badge-search").fill("?")
    page.get_by_text("Ничего не найдено").wait_for(timeout=3000)
    page.get_by_text("Сбросить фильтры").tap()
    page.locator(".badge-picks button").nth(1).tap()
    assert page.locator(".badge-cell").count() > 0
    assert page.locator(".badge-cell:not([data-id])").count() == 0
    page.locator(".badge-cell").first.tap()
    page.wait_for_selector(".sheet-wrap")
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    assert not page.locator(".sheet-wrap").count()
    assert page.url.endswith("/achievements")
    page.locator(".badge-picks button").nth(2).tap()
    assert not page.locator(".badge-hidden, .badge-cell[data-id]").count()
    page.locator(".badge-picks button").nth(3).tap()
    assert not page.locator(".badge-hidden").count()
    page.locator(".profile-tabs .seg").first.tap()
    page.wait_for_selector(".hero:not(.compact)")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert not page.errors
    page.context.close()


def test_period_profile_duel_match_round_trip(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/rating", width=360)
    wait_screen(page)
    page.locator(".seg").nth(2).click()
    wait_screen(page)
    page.locator(".board [data-route='player/2']").click(timeout=4000)
    page.wait_for_selector(".duel-link")
    page.wait_for_timeout(450)
    page.locator(".duel-link").click()
    page.wait_for_selector(".recent-results button")
    assert page.locator(".recent-results button").count() == 5
    page.wait_for_timeout(450)
    page.locator(".recent-results button").last.click()
    page.wait_for_selector(".match-poster")
    for route in ["h2h/2", "player/2", "rating"]:
        back(page)
        assert page.url.endswith(route)
    assert page.locator(".seg.is-active").inner_text() == "30 дней"
    assert not page.errors
    page.context.close()


def test_club_matches_restore_filter_and_next_page(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/matches", width=360)
    wait_screen(page)
    page.locator(".pick-chip").nth(1).click()
    wait_screen(page)
    name = page.locator(".pick-chip.is-active").inner_text()
    page.locator(".feed-match").first.click()
    page.wait_for_selector(".match-poster")
    back(page)
    assert page.locator(".pick-chip.is-active").inner_text() == name
    page.locator(".pick-chip").first.click()
    wait_screen(page)
    rows = page.locator(".feed-match")
    count = rows.count()
    page.get_by_text("Показать ещё", exact=True).click(timeout=4000)
    page.wait_for_function("n => document.querySelectorAll('.feed-match').length > n", arg=count)
    total = rows.count()
    rows.nth(count).scroll_into_view_if_needed()
    position = page.evaluate("scrollY")
    rows.nth(count).click()
    page.wait_for_selector(".match-poster")
    back(page)
    assert rows.count() == total
    assert abs(page.evaluate("scrollY") - position) < 8
    assert not page.errors
    page.context.close()


def test_home_month_notice_below_menu_and_dismissal(browser, base_url):
    def ready(route):
        response = route.fetch()
        data = response.json()
        data["month_ready"] = {"ym": "202610", "title": "Октябрь", "sub": "2026"}
        data["year_ready"] = None
        route.fulfill(response=response, json=data)

    page = open_page(browser, "about:blank", width=320)
    page.route("**/api/home", ready)
    page.goto(f"{base_url}/preview")
    wait_screen(page)
    card = page.locator(".month-ready")
    card.wait_for(timeout=4000)
    menu = page.locator(".club-tiles").bounding_box()
    assert card.bounding_box()["y"] >= menu["y"] + menu["height"]
    card.locator(".hint-close").click()
    assert not card.count() and "month/" not in page.url
    page.reload()
    wait_screen(page)
    page.wait_for_selector(".club-tiles")
    assert not card.count() and not page.errors
    page.context.close()


def test_profile_history_expanded_on_return(browser, base_url):
    def long_history(route):
        response = route.fetch()
        data = response.json()
        data["matches"] = (data["matches"] * 4)[:85]
        route.fulfill(response=response, json=data)

    page = open_page(browser, "about:blank", width=360)
    page.route("**/api/player/1/history", long_history)
    page.goto(f"{base_url}/preview#/player/1/matches")
    wait_screen(page)
    rows = page.locator(".match-row")
    assert rows.count() == 40
    page.locator(".more-row button").click(timeout=4000)
    assert rows.count() == 80
    rows.last.click()
    page.wait_for_selector(".match-poster", timeout=4000)
    back(page)
    page.wait_for_selector(".match-row")
    assert rows.count() == 80
    page.locator(".more-row button").click(timeout=4000)
    assert rows.count() == 85 and not page.locator(".more-row").count()
    assert not page.errors
    page.context.close()

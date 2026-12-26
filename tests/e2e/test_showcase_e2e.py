"""Сторис и открытка на стенде с вымышленными игроками."""
from tests.e2e.conftest import open_page, wait_screen


def test_day_stories_and_empty_day(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/summary/day", width=320)
    wait_screen(page)
    label = page.locator(".day-label").inner_text()
    page.locator(".day-stories").click(timeout=4000)
    assert label in page.locator(".story-card").inner_text()
    page.locator(".story").click(position={"x": 210, "y": 120})
    assert page.locator(".story-bars .is-done").count() == 1
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    assert not page.locator(".club-sheet").count()
    assert page.locator(".day-label").inner_text() == label
    page.evaluate("location.hash='#/summary/day/20010101'")
    wait_screen(page)
    assert not page.locator(".day-stories").count()
    assert not page.errors
    page.context.close()


def test_finish_preview_and_share(browser, base_url):
    def finish(route):
        response = route.fetch()
        data = response.json()
        data.update(winner="b", sets=[{"a": 11, "b": 5}, {"a": 3, "b": 11}, {"a": 13, "b": 15}])
        route.fulfill(response=response, json=data)

    page = open_page(browser, "about:blank", width=360, dark=True)
    page.route("**/api/match/96", finish)
    page.goto(f"{base_url}/preview?dark=1#/match/96")
    wait_screen(page)
    sent = []
    def capture(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    page.route("**/api/share", capture)
    page.locator(".photo-finish").click(timeout=4000)
    assert page.locator(".club-sheet canvas").evaluate("c => c.width") == 1080
    assert not sent
    page.locator(".club-sheet .share-btn").click(timeout=4000)
    page.wait_for_selector(".sheet-wrap:not(.club-overlay)", timeout=4000)
    assert len(sent) == 1 and sent[0]["kind"] == "match"
    assert sent[0]["image"].startswith("data:image/png;base64,")
    assert not page.errors
    page.context.close()


def test_edit_look_and_reset(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/player/1", width=320)
    page.set_default_timeout(5000)
    wait_screen(page)
    page.locator(".look-edit").click()
    page.locator(".look-frame button").nth(2).click()
    page.locator(".look-backdrop button").nth(2).click()
    badges = page.locator(".look-badges button")
    for i in range(3):
        badges.nth(i).click()
    assert badges.nth(3).is_disabled()
    assert page.locator(".club-sheet").evaluate("b => b.scrollWidth <= b.clientWidth")
    page.locator(".look-save").click()
    page.wait_for_selector(".player-card.look-wood .avatar.look-gold")
    page.reload()
    wait_screen(page)
    assert page.locator(".look-trophy").count() == 3
    page.locator(".look-edit").click()
    page.locator(".look-frame button").first.click()
    page.get_by_text("Отмена", exact=True).click()
    assert page.locator(".player-card .avatar.look-gold").count()
    page.locator(".look-edit").click()
    page.locator(".look-frame button").first.click()
    page.locator(".look-backdrop button").first.click()
    for i in range(3):
        badges.nth(i).click()
    page.locator(".look-save").click()
    page.wait_for_selector(".player-card.look-default .avatar.look-default")
    assert not page.locator(".look-trophy").count()
    page.goto("about:blank")
    page.goto(f"{base_url}/preview#/player/2")
    wait_screen(page)
    assert not page.locator(".look-edit").count()
    assert not page.errors
    page.context.close()


def test_look_locked_and_save_failure(browser, base_url):
    def limited(route):
        response = route.fetch()
        data = response.json()
        data["look"]["options"].update(frames=["default"], backdrops=["default"])
        route.fulfill(response=response, json=data)

    page = open_page(browser, "about:blank", width=360, dark=True)
    page.set_default_timeout(5000)
    page.route("**/api/player/1", limited)
    page.route("**/api/profile/look", lambda route: route.abort())
    page.goto(f"{base_url}/preview?dark=1#/player/1")
    wait_screen(page)
    page.locator(".look-edit").click()
    assert page.locator(".look-frame :disabled").count() == 2
    assert page.locator(".look-backdrop :disabled").count() == 2
    page.locator(".look-badges button").first.click()
    page.locator(".look-save").click()
    page.get_by_text("Не удалось сохранить. Попробуй ещё раз.", exact=True).wait_for()
    assert page.locator(".look-badges [aria-pressed=true]").count() == 1
    page.keyboard.press("Escape")
    assert not page.locator(".club-sheet").count()
    assert not page.locator(".look-trophy").count()
    assert not page.errors
    page.context.close()

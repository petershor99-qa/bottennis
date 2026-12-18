"""
Проход по Mini App в браузере (v2.177.0): каждый экран открывается без ошибок
JS и неудачных запросов, без горизонтальной прокрутки, в обеих темах и на двух
ширинах; основные действия работают. Запуск: RUN_E2E=1 pytest tests/e2e
"""
import pytest

from tests.e2e.conftest import open_page, wait_screen

ROUTES = ["", "rating", "player/1", "player/1/matches", "player/1/achievements", "player/1/style",
          "player/3", "h2h/3", "pair/2/3", "pairs", "race", "records", "matches", "activity/club", "throne", "summary/day",
          "summary/week", "summary/month", "when", "chronicle", "scores", "month", "usage", "notifications"]


@pytest.mark.parametrize("width,dark", [(390, False), (390, True), (1100, False)],
                         ids=["phone-light", "phone-dark", "desktop"])
def test_every_screen_renders_cleanly(browser, base_url, width, dark):
    page = open_page(browser, f"{base_url}/preview{'?dark=1' if dark else ''}#/", width=width, dark=dark)
    problems = []
    for route in ROUTES:
        page.evaluate(f"location.hash = '#/{route}'")
        try:
            wait_screen(page)
        except Exception:
            problems.append(f"{route}: экран не показался")
            continue
        state = page.evaluate("""() => ({
            error: !!document.querySelector('#app .state-error'),
            overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
        })""")
        if state["error"]:
            problems.append(f"{route}: экран ошибки")
        if state["overflow"]:
            problems.append(f"{route}: горизонтальная прокрутка")
    page.context.close()
    assert problems == [] and page.errors == [], problems + page.errors


def test_starts_without_telegram_script(browser, base_url):
    """Скрипт telegram.org не пришёл — приложение всё равно открывается (v2.175.0)."""
    page = open_page(browser, f"{base_url}/preview?tg=none")
    wait_screen(page)
    assert "Клуб" in page.inner_text("#tabbar")
    page.evaluate("location.hash = '#/rating'")
    wait_screen(page)
    assert page.errors == []
    page.context.close()


def test_one_reaction_per_player(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/")
    wait_screen(page)
    match_id = page.evaluate("""async () => {
        const r = await fetch('api/matches?offset=0', {headers: {Authorization: 'tma ' + window.Telegram.WebApp.initData}});
        return (await r.json()).matches[0].id; }""")
    page.evaluate(f"location.hash = '#/match/{match_id}'")
    wait_screen(page)
    buttons = page.locator(".reactions .reaction")
    buttons.nth(0).click()
    page.wait_for_timeout(400)
    buttons.nth(3).click()
    page.wait_for_timeout(400)
    mine = page.evaluate("[...document.querySelectorAll('.reactions .reaction')].map(b => b.classList.contains('is-mine'))")
    assert mine == [False, False, False, True]
    page.context.close()


def test_history_filter_and_versus_row(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/player/1/matches")
    wait_screen(page)
    total = page.inner_text(".group-count")
    page.locator(".filters .chip", has_text="7 дней").click()
    assert page.inner_text(".group-count") != total
    page.locator(".versus-row-item").first.click()
    active = page.evaluate("[...document.querySelectorAll('.filters .chip.is-active')].map(c => c.textContent)")
    assert len(active) == 2 and "Все" not in active
    page.context.close()


def test_month_story_advances_and_goes_back(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/month")
    wait_screen(page)
    box = page.locator(".story").bounding_box()
    first = page.inner_text(".story-card")
    page.mouse.click(box["x"] + box["width"] - 20, box["y"] + 100)
    assert page.inner_text(".story-card") != first
    page.mouse.click(box["x"] + 20, box["y"] + 100)
    assert page.inner_text(".story-card") == first
    page.context.close()


def test_swipe_switches_profile_tab(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/player/1", touch=True)
    wait_screen(page)
    page.evaluate("""() => {
        const t = document.querySelector('.tab-body');
        const mk = (x, y) => new Touch({identifier: 1, target: t, clientX: x, clientY: y});
        t.dispatchEvent(new TouchEvent('touchstart', {touches: [mk(300, 500)], changedTouches: [mk(300, 500)], bubbles: true}));
        t.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [mk(120, 510)], bubbles: true}));
    }""")
    page.wait_for_function("location.hash === '#/player/1/matches'", timeout=3000)
    page.context.close()


def test_day_table_shows_rating_and_hour_counts(browser, base_url):
    """v2.211.0: «Таблица за день» — рейтинг за день вместо одних прочерков; «По часам» — числа над столбиками."""
    page = open_page(browser, f"{base_url}/preview#/summary/day")
    wait_screen(page)
    moves = page.locator(".row .move").all_inner_texts()
    assert moves and any(("+" in t or "−" in t or "-" in t) and any(ch.isdigit() for ch in t) for t in moves), moves
    assert page.locator(".hour-count").count() >= 1
    assert "каждый час" in page.inner_text("body")
    page.context.close()


def test_back_with_dead_history_falls_back_to_profile(browser, base_url):
    """v2.211.0: «Назад» с раздела своего профиля не молчит, даже если history.back() ничего не делает."""
    page = open_page(browser, f"{base_url}/preview#/")
    wait_screen(page)
    page.evaluate("location.hash = '#/player/1'")
    wait_screen(page)
    page.evaluate("location.hash = '#/player/1/style'")
    wait_screen(page)
    page.evaluate("history.back = function () {}")
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    page.wait_for_function("location.hash === '#/player/1'", timeout=3000)
    page.context.close()


def test_year_story_before_december_is_closed(browser, base_url):
    """v2.214.0: «Твой год» до 1 декабря — понятное сообщение и стрелка вперёд недоступна.

    «Год закрыт» решает сервер по настоящему календарю (`year_open`), а превью-сервер
    у e2e один на прогон и живёт в отдельном процессе — подменить его часы из теста
    нельзя. С 1 декабря текущий год открыт, и это состояние недостижимо: тест
    пропускается до конца декабря (в декабре 2026 падал по таймауту, v2.222.0).
    """
    today = __import__("datetime").date.today()
    if today.month == 12:
        pytest.skip("с 1 декабря «Твой год» открыт — состояние «до декабря» недостижимо")
    page = open_page(browser, f"{base_url}/preview#/year/{today.year}")
    page.wait_for_selector(".state", timeout=10000)
    assert "откроется 1 декабря" in page.inner_text("#app")
    assert page.locator(".day-arrow").last.is_disabled()
    assert page.errors == []
    page.context.close()


DECEMBER_CLOCK = """
(function () {
  var Real = Date, fixed = new Real(2026, 11, 5, 12, 0, 0).getTime();
  function Fake() { var a = arguments; return a.length ? new (Function.prototype.bind.apply(Real, [null].concat([].slice.call(a))))() : new Real(fixed); }
  Fake.prototype = Real.prototype; Fake.now = function () { return fixed; };
  Fake.UTC = Real.UTC; Fake.parse = Real.parse; window.Date = Fake;
})();
"""


def test_snow_only_on_home_in_december(browser, base_url):
    """v2.214.0: снег с 1 декабря — на главной есть, на других экранах нет."""
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    ctx.add_init_script(DECEMBER_CLOCK)
    page = ctx.new_page()
    page.goto(f"{base_url}/preview#/")
    wait_screen(page)
    assert page.locator("#snow i").count() >= 10
    page.evaluate("location.hash = '#/rating'")
    wait_screen(page)
    page.wait_for_timeout(300)
    assert page.locator("#snow").count() == 0
    ctx.close()


def test_share_sends_png_to_bot(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/summary/day")
    wait_screen(page)
    with page.expect_response(lambda r: r.url.endswith("/api/share")) as resp:
        page.locator(".share-btn").click()
    assert resp.value.status == 200
    page.wait_for_selector(".sheet-wrap")
    assert "в чате с ботом" in page.inner_text(".sheet-wrap")
    page.context.close()


def _touch(page):
    cdp = page.context.new_cdp_session(page)

    def send(kind, x=0, y=0):
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [] if kind == "touchEnd" else [{"x": x, "y": y}]})
    return send


def test_long_press_player_opens_quick_menu(browser, base_url):
    """v2.190.0: долгое нажатие на игрока — быстрое меню; отпускание пальца его не закрывает."""
    page = open_page(browser, f"{base_url}/preview#/rating", touch=True)
    wait_screen(page)
    box = page.locator('.list [data-route="player/2"]').bounding_box()
    send = _touch(page)
    send("touchStart", box["x"] + 60, box["y"] + box["height"] / 2)
    page.wait_for_timeout(650)
    send("touchEnd")
    page.wait_for_timeout(300)
    sheet = page.locator(".quick-sheet")
    assert sheet.count() == 1 and page.evaluate("location.hash") == "#/rating"
    page.wait_for_function("document.querySelector('.quick-sheet').innerText.includes('Ты против Боб')", timeout=3000)
    page.locator(".quick-sheet .button", has_text="Ты против").click()
    page.wait_for_function("location.hash === '#/h2h/2'", timeout=3000)
    assert page.errors == []
    page.context.close()


def test_edge_swipe_goes_back(browser, base_url):
    """v2.190.0: свайп от левого края — назад; на главной вкладке жеста нет."""
    page = open_page(browser, f"{base_url}/preview#/rating", touch=True)
    wait_screen(page)
    page.evaluate("location.hash = '#/records'")
    wait_screen(page)
    send = _touch(page)
    send("touchStart", 8, 400)
    for dx in range(10, 140, 16):
        send("touchMove", 8 + dx, 402)
    send("touchEnd")
    page.wait_for_function("location.hash === '#/rating'", timeout=3000)
    page.wait_for_timeout(400)
    send("touchStart", 8, 400)          # на «Рейтинге» — корневая вкладка: стрелки нет, никуда не уходим
    for dx in range(10, 140, 16):
        send("touchMove", 8 + dx, 402)
    assert page.locator(".edge-back").count() == 0
    send("touchEnd")
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == "#/rating"
    page.context.close()


def test_screen_opens_from_top_on_phone(browser, base_url):
    """v2.201.1: на телефоне (мобильный Chrome, Telegram на Android) экран после
    нажатия открывался с середины — браузер возвращал прежнюю прокрутку."""
    ctx = browser.new_context(viewport={"width": 393, "height": 780}, is_mobile=True, has_touch=True,
                              device_scale_factor=2.75)
    page = ctx.new_page()
    page.goto(f"{base_url}/preview#/")
    wait_screen(page)
    page.mouse.wheel(0, 2500)
    page.wait_for_timeout(400)
    card = page.locator(".feed-match").nth(5)
    card.scroll_into_view_if_needed()
    card.tap()
    wait_screen(page)
    page.wait_for_timeout(800)
    assert page.evaluate("location.hash").startswith("#/match/")
    assert page.evaluate("scrollY") == 0
    page.mouse.wheel(0, 3000)
    page.wait_for_timeout(300)
    page.locator(".tab-home").tap()
    wait_screen(page)
    page.wait_for_timeout(300)
    page.mouse.wheel(0, 900)
    page.wait_for_timeout(400)
    page.locator(".club-tile", has_text="Итоги").tap()
    wait_screen(page)
    page.wait_for_timeout(800)
    assert page.evaluate("scrollY") == 0
    ctx.close()


def test_relaunch_in_open_app_goes_to_requested_screen(browser, base_url):
    """v2.203.1: повторное «Мой рейтинг» в уже открытом приложении — Telegram меняет
    только хвост адреса после #, страница не перезагружается; раньше открывался «Клуб»."""
    page = open_page(browser, f"{base_url}/preview?r=me")
    wait_screen(page)
    assert page.evaluate("location.hash") == "#/player/1"
    page.evaluate("location.hash = '#/'")
    wait_screen(page)
    page.evaluate("location.hash = '#tgWebAppData=' + encodeURIComponent(window.Telegram.WebApp.initData)")
    wait_screen(page)
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == "#/player/1"
    assert page.errors == []
    page.context.close()


def test_month_last_card_does_not_replay(browser, base_url):
    """v2.203.1: нажатие «дальше» на последней карточке её не перерисовывает."""
    page = open_page(browser, f"{base_url}/preview#/month")
    page.wait_for_selector(".story-card")
    box = page.locator(".story").bounding_box()
    n = page.evaluate("document.querySelectorAll('.story-bars i').length")
    for _ in range(n + 2):
        page.mouse.click(box["x"] + box["width"] - 20, box["y"] + 150)
        page.wait_for_timeout(120)
    page.evaluate("window.__card = document.querySelector('.story-card')")
    page.mouse.click(box["x"] + box["width"] - 20, box["y"] + 150)
    page.wait_for_timeout(200)
    assert page.evaluate("document.querySelector('.story-card') === window.__card")
    assert page.evaluate("document.querySelector('.story-card').classList.contains('story-final')")
    page.context.close()


def test_missing_player_shows_not_found_with_home_button(browser, base_url):
    """v2.209.0: несуществующий игрок — своя фраза и «На главную» вместо «Повторить»."""
    page = open_page(browser, f"{base_url}/preview#/player/99999")
    page.wait_for_selector(".state-error", timeout=10000)
    assert "Здесь ничего нет" in page.inner_text(".state-error")
    assert page.locator(".state-error button", has_text="Повторить").count() == 0
    page.click(".state-error button:has-text('На главную')")
    wait_screen(page)
    assert page.evaluate("location.hash") == "#/"
    page.context.close()


def test_unregistered_viewer_gets_back_to_bot_button(browser, base_url):
    """v2.209.0: не зарегистрирован (403) — кнопка «Вернуться в бот» закрывает приложение."""
    page = open_page(browser, f"{base_url}/preview?u=7777#/")
    page.wait_for_selector(".state-error", timeout=10000)
    assert "зарегистрируйтесь" in page.inner_text(".state-error")
    assert page.locator(".state-error button", has_text="Повторить").count() == 0
    page.click(".state-error button:has-text('Вернуться в бот')")
    assert page.evaluate("window.__closed") is True
    page.context.close()


def test_back_from_deep_link_goes_home(browser, base_url):
    """v2.208.0: экран открыт сразу по ссылке из бота («Матч» после результата) — в истории
    приложения нет предыдущего экрана. «Назад» Telegram раньше не делала ничего."""
    page = open_page(browser, f"{base_url}/preview?r=match/96")
    wait_screen(page)
    assert page.evaluate("location.hash") == "#/match/96"
    assert page.evaluate("Telegram.WebApp.BackButton.visible") is True
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    wait_screen(page)
    assert page.evaluate("location.hash") == "#/"
    assert page.evaluate("Telegram.WebApp.BackButton.visible") is False
    assert page.errors == []
    page.context.close()


def test_back_inside_app_still_uses_history(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/")
    wait_screen(page)
    page.evaluate("location.hash = '#/match/96'")
    wait_screen(page)
    page.evaluate("Telegram.WebApp.BackButton.cb()")
    wait_screen(page)
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == "#/"
    page.context.close()


def test_compare_and_notifications_on_small_phone(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/player/3", width=320, touch=True)
    page.get_by_text("Сравнить с другим игроком", exact=True).tap(timeout=10000)
    page.locator(".compare-list .row").filter(has_not_text="Ты").first.tap(timeout=5000)
    page.wait_for_function("location.hash.startsWith('#/pair/3/')", timeout=5000)
    wait_screen(page)
    assert not page.locator(".state-error").count()
    page.evaluate("location.hash = '#/notifications'")
    page.get_by_text("Каждый день в 21:30").wait_for(timeout=5000)
    switch = page.get_by_role("switch").first
    initial = switch.get_attribute("aria-checked")
    switch.tap()
    page.wait_for_function("v => document.querySelector('[role=switch]').ariaChecked !== v && "
                           "!document.querySelector('[role=switch]').disabled", arg=initial, timeout=5000)
    assert switch.get_attribute("aria-checked") != initial
    page.wait_for_timeout(400)  # Повторный тап за 350 мс отсекает tapGuard.
    switch.tap()
    page.wait_for_function("v => document.querySelector('[role=switch]').ariaChecked === v", arg=initial, timeout=5000)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert not page.errors
    page.context.close()


def test_session_opens_only_its_matches(browser, base_url):
    page = open_page(browser, f"{base_url}/preview#/player/1", width=360, touch=True)
    # Стабильная сессия для UI независимо от случайных дат в превью.
    def session_response(route):
        response = route.fetch()
        data = response.json()
        data["session"] = {"title": "🏓 Последняя игровая сессия", "time": "Сегодня, 12:00–12:30",
                           "summary": "2 матча · 2 победы", "lines": ["🎯 Победы: 100%"],
                           "button": "Посмотреть матчи",
                           "matches": [{"id": i, "opponent": "Игрок", "result": "w", "score": "11:5",
                                        "date": "12.12", "delta": "+5"} for i in (96, 95)]}
        route.fulfill(response=response, json=data)

    page.route("**/api/player/1", session_response)
    page.reload()
    page.locator(".session-details summary").tap(timeout=8000)
    assert page.locator(".session-details .match-row:visible").count() == 2
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.locator(".session-details .match-row").first.tap()
    page.wait_for_function("location.hash === '#/match/96'", timeout=5000)
    wait_screen(page)
    assert not page.errors
    page.context.close()

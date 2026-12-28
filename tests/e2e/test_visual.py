"""
Скриншот-тесты Mini App (v2.177.0): экран сравнивается с эталоном попиксельно,
даты и время замаскированы (данные превью привязаны к текущему моменту).
Эталоны свои для каждой системы (шрифты рисуются по-разному): лежат в
tests/e2e/baselines/<система>/. Нет эталона — он создаётся, тест пропускается.
Обновить после намеренной правки вида: UPDATE_BASELINES=1.

Запускаются локально перед релизом (скилл `app-check`); в CI — только проход
по экранам (test_app_e2e.py): эталоны с Windows на Linux не совпадут.
"""
import base64
import os
import sys
from pathlib import Path

import pytest

from tests.e2e.conftest import open_page, wait_screen

if os.environ.get("CI"):
    pytest.skip("скриншот-тесты — только локально", allow_module_level=True)

BASELINES = Path(__file__).parent / "baselines" / sys.platform
# Экраны, которые не зависят от «сегодня»: всё время клуба, конкретный матч
SCREENS = {"scores": "scores", "records": "records", "match": "match/96", "h2h": "h2h/3", "throne": "throne"}
# v2.188.0: дни правления на троне («55 дней») меняются каждый день — тоже маска
MASK = (".sub, .screen-sub, .feed-time, .eyebrow-meta, .chart-label, .sheet-meta, .day-label,"
        " .throne-reign, .throne-record,"
        # v2.199.0: витрина рекордов — «держится N», «новый» и растущие дни правления
        " .rec-held, .rec-new, .rec-tile-reign .rec-tile-value, .rec-threats")
MAX_DIFF = 0.01   # доля различающихся пикселей
CHANNEL_TOLERANCE = 24


def _diff_ratio(page, reference: bytes, shot: bytes) -> float:
    """Сравниваем PNG в Chromium с прежними весами яркости и допуском."""
    images = [base64.b64encode(data).decode("ascii") for data in (reference, shot)]
    return page.evaluate("""async ([images, tolerance]) => {
        async function pixels(encoded) {
            const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
            const bitmap = await createImageBitmap(new Blob([bytes], {type: "image/png"}));
            const {width, height} = bitmap;
            const ctx = new OffscreenCanvas(width, height).getContext("2d");
            ctx.drawImage(bitmap, 0, 0);
            bitmap.close();
            return ctx.getImageData(0, 0, width, height);
        }
        const [a, b] = await Promise.all(images.map(pixels));
        if (a.width !== b.width || a.height !== b.height) return 1;
        let changed = 0;
        for (let i = 0; i < a.data.length; i += 4) {
            const r = Math.abs(a.data[i] - b.data[i]);
            const g = Math.abs(a.data[i+1] - b.data[i+1]);
            const blue = Math.abs(a.data[i+2] - b.data[i+2]);
            if (((19595*r + 38470*g + 7471*blue + 32768) >> 16) > tolerance) changed++;
        }
        return changed / (a.width * a.height);
    }""", [images, CHANNEL_TOLERANCE])


def test_screenshot_comparison_threshold(browser):
    page = browser.new_page(viewport={"width": 10, "height": 10})
    try:
        page.set_content("<style>body{margin:0;background:black}</style><div></div>")
        ref = page.screenshot()
        for level, ratio in [(24, 0), (25, 0.1)]:
            page.locator("div").evaluate("(d,v) => d.style.cssText = `height:1px;background:rgb(${v},${v},${v})`", level)
            assert _diff_ratio(page, ref, page.screenshot()) == ratio
        page.set_viewport_size({"width": 11, "height": 10})
        assert _diff_ratio(page, ref, page.screenshot()) == 1
    finally:
        page.close()


@pytest.mark.parametrize("name", list(SCREENS))
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_screen_matches_baseline(browser, base_url, name, dark):
    page = open_page(browser, f"{base_url}/preview{'?dark=1' if dark else ''}#/{SCREENS[name]}", dark=dark)
    wait_screen(page)
    page.evaluate("document.fonts.ready")
    shot = page.screenshot(full_page=True, mask=[page.locator(MASK)], animations="disabled")
    path = BASELINES / f"{name}-{'dark' if dark else 'light'}.png"
    if os.environ.get("UPDATE_BASELINES") == "1" or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(shot)
        page.context.close()
        pytest.skip(f"эталон записан: {path.name}")
    try:
        ratio = _diff_ratio(page, path.read_bytes(), shot)
    finally:
        page.context.close()
    if ratio > MAX_DIFF:
        (path.parent / f"{path.stem}.actual.png").write_bytes(shot)
    assert ratio <= MAX_DIFF, f"{name}: отличается {ratio:.1%} пикселей — см. {path.stem}.actual.png"

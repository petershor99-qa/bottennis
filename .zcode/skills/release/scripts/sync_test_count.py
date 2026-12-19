"""Обновить счётчики из единственного успешного прогона pytest.

Без аргументов запускает полную проверку один раз. После release-check
передайте --report с его журналом из того же рабочего дерева.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

# Windows-консоль по умолчанию не в UTF-8 — без этого кириллица в print()
# превращается в кракозябры (живой пример был при отладке этого скрипта).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[4]  # .claude/skills/release/scripts/ -> repo root

# Каждая запись — (файл, заякоренный шаблон с ОДНОЙ числовой группой, имя
# для лога). Шаблон должен однозначно матчить фразу целиком, не голое
# число — так замена никогда не заденет посторонний текст.
TEST_COUNT_PATTERNS = [
    ("README.md", r"(сейчас их \*\*)\d+(\*\*)", "«сейчас их **N**»"),
    ("README.md", r"(pytest -v -n auto +# )\d+( автотест(?:а|ов)?, ~1 минута)", "«# N автотеста, ~1 минута»"),
    ("README.md", r"(\*\*)\d+( автотест(?:а|ов)?\*\* на `pytest`)", "«**N автотеста** на pytest»"),
    ("README.md", r"(tests/ {22}# )\d+( автотест(?:а|ов)? \(юнит \+ хендлеры\))", "«# N автотеста (юнит + хендлеры)»"),
    ("TESTING.md", r"(Сейчас \*\*)\d+( тест(?:а|ов)?\*\*)", "«Сейчас **N тестов**»"),
]

ACHIEVEMENT_COUNT_PATTERNS = [
    ("README.md", r"(все )\d+( ачивок, идемпотентность)", "«все N ачивок» (таблица покрытия)"),
]
ACHIEVEMENT_TOTAL_HIDDEN_PATTERNS = [
    # (файл, шаблон с ДВУМЯ группами: total, hidden)
    ("README.md", r"(\*\*)\d+( достижений\*\* \()\d+( скрытых\))", "«**N достижений** (M скрытых)»"),
    ("README.md", r"(Система достижений \()\d+( ачивок, )\d+( из них скрыты)", "«N ачивок, M из них скрыты»"),
]


def get_current_test_count() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.report:
        log = args.report.read_text(encoding="utf-8-sig")
    else:
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", "auto"],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise SystemExit(result.stdout[-2000:] or "pytest завершился с ошибкой")
        log = result.stdout
    summary = log.strip().splitlines()[-1] if log.strip() else ""
    match = re.search(r"\b(\d+) passed\b", summary)
    if not match or re.search(r"\b(failed|errors?|deselected|interrupted)\b", summary):
        raise SystemExit("Нет успешного итогового отчёта pytest")
    return int(match.group(1))


def get_current_achievement_counts() -> tuple[int, int]:
    sys.path.insert(0, str(ROOT))
    from bot.services.achievements import ACHIEVEMENTS_LIST
    total = len(ACHIEVEMENTS_LIST)
    hidden = sum(1 for a in ACHIEVEMENTS_LIST if a.hidden)
    return total, hidden


def apply_single_group(new_value: int, patterns: list[tuple[str, str, str]]) -> int:
    """Подставляет new_value в первую числовую группу каждого шаблона.
    Возвращает число реально изменённых файлов-вхождений."""
    changed = 0
    for filename, pattern, label in patterns:
        path = ROOT / filename
        text = path.read_text(encoding="utf-8")
        def render(m):
            suffix = m[2]
            if patterns is TEST_COUNT_PATTERNS:
                tail = new_value % 10
                ending = "ов" if 11 <= new_value % 100 <= 14 or tail not in (1, 2, 3, 4) else "" if tail == 1 else "а"
                suffix = re.sub(r"^ (авто)?тест(?:а|ов)?", lambda x: " " + (x[1] or "") + "тест" + ending, suffix)
            return m[1] + str(new_value) + suffix

        new_text, n = re.subn(pattern, render, text)
        if n:
            path.write_text(new_text, encoding="utf-8", newline="\n")
            print(f"  {filename} [{label}]: обновлено")
            changed += n
        elif re.search(pattern.replace(r"\d+", r"\\d+", 1), text) is None:
            pass  # шаблон и так не встретился — например, число уже совпадает
    return changed


def apply_double_group(new_total: int, new_hidden: int, patterns: list[tuple[str, str, str]]) -> int:
    changed = 0
    for filename, pattern, label in patterns:
        path = ROOT / filename
        text = path.read_text(encoding="utf-8")
        new_text, n = re.subn(pattern, rf"\g<1>{new_total}\g<2>{new_hidden}\g<3>", text)
        if n:
            path.write_text(new_text, encoding="utf-8", newline="\n")
            print(f"  {filename} [{label}]: обновлено")
            changed += n
    return changed


def main() -> None:
    new_tests = get_current_test_count()
    print(f"Тесты (факт): {new_tests}")
    apply_single_group(new_tests, TEST_COUNT_PATTERNS)

    new_total, new_hidden = get_current_achievement_counts()
    print(f"Ачивки (факт): {new_total} всего, {new_hidden} скрытых")
    apply_single_group(new_total, ACHIEVEMENT_COUNT_PATTERNS)
    apply_double_group(new_total, new_hidden, ACHIEVEMENT_TOTAL_HIDDEN_PATTERNS)

    print(
        "\nГотово. Каждая замена — по заякоренной фразе, не по голому числу, "
        "так что уже актуальные места просто молча пропускаются (0 вхождений "
        "— это нормально, не ошибка).\n"
        "CLAUDE.md НЕ тронут — оба числа там соседствуют с историческим "
        "контекстом (версия момента принятия решения и т.п.), нужна сверка "
        "вручную/через Клода, см. SKILL.md."
    )


if __name__ == "__main__":
    main()

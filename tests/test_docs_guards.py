"""
Сторожа документации ассистента (v2.222.0).

CLAUDE.md и AGENTS.md — один и тот же текст для двух ассистентов (Claude Code
читает CLAUDE.md, ZCode — AGENTS.md); если править один файл, они расходятся
молча, и второй ассистент работает по устаревшим правилам.

CLAUDE.md грузится в контекст ассистента целиком на каждой сессии, а загрузчик
ZCode читает только первые ~66 тыс. символов: при 152 тыс. (v2.221.0) больше
половины файла — «Соглашения», чек-лист релиза, дорожная карта — до модели
не доходило. Поэтому подробные правила вынесены в docs/ (читать перед правками),
а здесь держится только то, что нужно в каждой сессии.

Запуск: pytest tests/test_docs_guards.py
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Порог с запасом до обрезки загрузчика (~66 тыс. символов)
MAX_CHARS = 60_000


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_agents_md_is_the_same_text_as_claude_md():
    assert (ROOT / "AGENTS.md").read_bytes() == (ROOT / "CLAUDE.md").read_bytes(), (
        "AGENTS.md и CLAUDE.md разошлись: правь CLAUDE.md, затем выполни cp CLAUDE.md AGENTS.md"
    )


def test_claude_md_fits_the_instruction_loader():
    text = _read("CLAUDE.md")
    assert len(text) <= MAX_CHARS, (
        f"CLAUDE.md вырос до {len(text)} символов (лимит {MAX_CHARS}): хвост файла перестаёт "
        "грузиться в контекст ассистента. Подробные правила — в docs/BUSINESS_RULES.md, "
        "устройство проекта — в docs/PROJECT_MAP.md, хроника — в docs/HISTORY.md"
    )


def test_docs_referenced_from_claude_md_exist():
    text = _read("CLAUDE.md")
    referenced = set(re.findall(r"docs/[A-Za-z0-9_./-]+\.md", text))
    assert {"docs/BUSINESS_RULES.md", "docs/PROJECT_MAP.md", "docs/HISTORY.md"} <= referenced, sorted(referenced)
    missing = sorted(path for path in referenced if not (ROOT / path).is_file())
    assert not missing, f"CLAUDE.md ссылается на несуществующие файлы: {missing}"

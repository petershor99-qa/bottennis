---
name: sync-config
description: >
  Синхронизирует конфиги ассистента из локального клона репозитория bottennis
  (D:\claude\bottennis или F:\projects\bottenis — какой существует) в облачную
  папку сессий G:\Мой диск\Claude\work\bottennis: .zcode/ и AGENTS.md, с
  побайтовой сверкой diff. Используй после мержа правок .zcode/, AGENTS.md,
  CLAUDE.md или по просьбам «синхронизируй конфиги», «обнови G:».
---

Конфиги ассистента живут в репозитории и приезжают с `git pull` в локальный клон;
сессии ZCode читают их из папки G:, поэтому после изменения конфигов в репо их
нужно скопировать на G: (Google Drive сам разнесёт их на второй компьютер).

Путь к клону свой на каждом компьютере: `D:/claude/bottennis` на одном,
`F:/projects/bottenis` на другом. Берём существующий:

```bash
REPO=""
for d in "D:/claude/bottennis" "F:/projects/bottenis"; do
  [ -d "$d/.git" ] && git -C "$d" remote get-url origin | grep -q "petershor99-qa/bottennis" && REPO="$d" && break
done
[ -n "$REPO" ] || { echo "клон bottennis не найден"; exit 1; }
```

1. Скопировать и сверить:

   ```bash
   cp -rf "$REPO/.zcode/." "G:/Мой диск/Claude/work/bottennis/.zcode/"
   chmod +x "G:/Мой диск/Claude/work/bottennis/.zcode/hooks/"*.sh
   cp -f "$REPO/AGENTS.md" "G:/Мой диск/Claude/work/bottennis/AGENTS.md"
   diff -rq -x plans "$REPO/.zcode" "G:/Мой диск/Claude/work/bottennis/.zcode" && \
     diff -q "$REPO/AGENTS.md" "G:/Мой диск/Claude/work/bottennis/AGENTS.md" && echo SYNC_OK
   ```

   `-x plans` — папка `plans` в `.zcode/` на G: создана самим ZCode, в репозитории
   её нет и она не считается расхождением.
2. `diff` обязан быть пустым (SYNC_OK). Если ругается на лишние файлы на G:
   (удалённые в репо) — удалить их там же вручную и повторить.
3. CLAUDE.md на G: не нужен (ZCode читает AGENTS.md); если копируешь — он
   обязан быть идентичен AGENTS.md.
4. **Код на G: не копировать** — его там намеренно нет, код живёт только в
   локальном клоне (решение владельца 2026-10-29).
5. Новые скиллы/правила подхватятся в НОВЫХ сессиях ZCode — текущую можно
   не перезапускать.

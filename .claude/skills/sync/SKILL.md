---
name: sync
description: >
  Brings the local bottennis repo up to date and explains what changed. Use when
  the user says "сделай гит пул", "git pull", "синхронизируй", "подтяни изменения",
  "что нового", or starts a session on a different computer (home/work). Pulls
  develop, installs dependencies if the pull changed requirements*.txt, runs
  tests, then summarizes what parallel sessions added, with roadmap status.
---

# Sync: pull and summarize

The repo lives on the **local disk** of each computer (not on Google Drive).
Find it with `git rev-parse --show-toplevel`; if the cwd is not the repo, use
the working directory that contains `.git` and has the remote
`petershor99-qa/bottennis` — it is `D:\claude\bottennis` on one computer and
`F:\projects\bottenis` on the other; take whichever exists.

1. `git status -sb` — if there are uncommitted changes or unpushed commits, say
   so before pulling (never discard them). If the branch is not `develop` or
   a `feature/*`, tell the user. Remember the old HEAD: `git rev-parse --short HEAD`.
2. `git fetch` then `git pull --ff-only`. If it cannot fast-forward, stop and
   explain; do not force.
3. **Dependencies before tests.** If the pull touched any `requirements*.txt`
   (`git diff --name-only <old>..HEAD -- 'requirements*.txt'` is non-empty),
   install first:
   `py -3.13 -m pip install -r requirements.txt -r requirements-dev.txt`.
   Both files: runtime packages (aiogram, aiohttp) are pinned in
   `requirements.txt`, dev-only ones in `requirements-dev.txt`. The local Python
   is shared by all checkouts of this computer and does not update itself —
   without this step tests fail on imports, not on code (2026-12-04: v2.218.0
   bumped aiohttp 3.10 → 3.14, a stale machine gave 210 import errors).
   Say in the report that packages were installed and which versions changed.
4. Show what arrived: `git log --oneline <old>..HEAD` and the top entries of
   `RELEASE_NOTES.md`. Group by version, in plain Russian, short.
5. Run `py -3.13 -m pytest -q -n auto`. If imports still fail, repeat step 3
   and rerun. Report the test count and result honestly — a red run is reported
   red until it is green.
6. If the pull touched `.zcode/`, `AGENTS.md` or `CLAUDE.md` and the session is
   not inside the repo, run the `sync-config` skill: the session folder keeps its
   own copy of the rules and skills, and it does not update itself.
7. Finish with the roadmap status (table in `CLAUDE.md`, section
   «🗺 Дорожная карта») in one or two lines: what is done, what is next and its
   command. If the table has no open stage, say so — do not invent one.

The user is a junior QA: prefer a short table over paragraphs. Remind at the
end of a work session: commit and push, so the other computer sees the changes.

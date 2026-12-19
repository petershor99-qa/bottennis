"""Local release checks and read-only GitHub Actions diagnostics for BotTennis."""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "petershor99-qa/bottennis"
MSK = timezone(timedelta(hours=3))


def api(path):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "bottennis-release"}
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=25) as response:
        return json.load(response)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def version():
    return re.search(r"^## (v\d+\.\d+\.\d+)\b", (ROOT / "RELEASE_NOTES.md").read_text("utf8"), re.M)[1]


def allowed_date(now):
    today = now.astimezone(MSK)
    return not (today.month == 12 and today.day >= 15)


def preflight(sync):
    """Run independent gates concurrently, write counts only after all succeed."""
    py = sys.executable
    commands = [
        [py, "-m", "pytest", "-q", "-n", "auto"],
        [py, "-m", "ruff", "check", "."],
        [py, "scripts/build_app_js.py", "--check"],
        ["node", "--check", "webapp/static/app.js"],
        ["node", "--test", *[str(p) for p in sorted((ROOT / "tests/js").glob("*.test.js"))]],
        ["git", "diff", "--check", "origin/develop"],
    ]

    def run(command):
        return subprocess.run(command, cwd=ROOT, capture_output=True, encoding="utf8", errors="replace",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    print(git("branch", "--show-current"), git("rev-parse", "--short", "HEAD"), version())
    if version() not in (ROOT / "README.md").read_text("utf8") or version() not in (ROOT / "CLAUDE.md").read_text("utf8"):
        raise SystemExit("Версия из RELEASE_NOTES.md отсутствует в README.md или CLAUDE.md")
    if not allowed_date(datetime.now(MSK)):
        print("Заморозка 15–31 декабря МСК. Без разового разрешения выпуск запрещён.")
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        results = list(pool.map(run, commands))
    for cmd, result in zip(commands, results, strict=True):
        print(" ".join(cmd[:3]), result.returncode)
        if result.returncode:
            print((result.stdout + result.stderr)[-3000:])
    if any(r.returncode for r in results):
        raise SystemExit(1)
    report = ROOT / git("rev-parse", "--git-path", "release-pytest.log")
    report.write_text(results[0].stdout, "utf8")
    print(results[0].stdout.strip().splitlines()[-1])
    if sync:
        subprocess.run([py, ".claude/skills/release/scripts/sync_test_count.py", "--report", str(report)],
                       cwd=ROOT, check=True)


def seconds(start, end):
    return int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())


def jobs(run):
    return api(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]


def audit(limit):
    runs = api(f"actions/workflows/tests.yml/runs?branch=main&event=push&per_page={limit}")["workflow_runs"]
    sha = api("branches/main")["commit"]["sha"]
    if not runs or runs[0]["head_sha"] != sha:
        latest = api(f"actions/runs?head_sha={sha}&event=push")["workflow_runs"]
        current = [r for r in latest if r["path"] == ".github/workflows/tests.yml" and r["head_branch"] == "main"]
        if not current:
            print("Для текущего main запуск пока не найден")
        runs = (current + [r for r in runs if r["head_sha"] != sha])[:limit]
    if not runs:
        raise SystemExit("Нет запусков main")
    with ThreadPoolExecutor(max_workers=4) as pool:
        for run, items in zip(runs, pool.map(jobs, runs), strict=True):
            print(run["id"], run["head_sha"][:7], run["conclusion"] or run["status"])
            for job in items:
                if job["started_at"] and job["completed_at"]:
                    print(" ", job["name"], job["conclusion"], seconds(job["started_at"], job["completed_at"]), "с")
                    if job["name"] == "deploy" and job["conclusion"] == "success":
                        print("  push → deploy", seconds(run["created_at"], job["completed_at"]), "с")


def confirmed(run, items, sha):
    states = {j["name"]: j["conclusion"] for j in items}
    return (run["event"] == "push" and run["head_branch"] == "main" and run["head_sha"] == sha
            and run["path"] == ".github/workflows/tests.yml" and run["conclusion"] == "success"
            and all(states.get(k) == "success" for k in ("lint", "pytest", "deploy", "release")))


def confirm(run_id, record):
    run = api(f"actions/runs/{run_id}")
    sha = api("branches/main")["commit"]["sha"]
    items = jobs(run)
    if not confirmed(run, items, sha):
        raise SystemExit("Деплой текущего main не подтверждён")
    release = api("releases/latest")
    tag = release["tag_name"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or api(f"commits/{tag}")["sha"] != sha:
        raise SystemExit("Тег не соответствует main")
    end = next(j["completed_at"] for j in items if j["name"] == "deploy")
    day = datetime.fromisoformat(end).astimezone(MSK).strftime("%d.%m.%Y")
    line = (f"**Деплой:** {tag}, {day}, [запуск {run_id}](https://github.com/{REPO}/actions/runs/{run_id}), "
            f"коммит {sha[:7]}.")
    print(line)
    if not record:
        return
    if (version() != tag or not git("branch", "--show-current").startswith("feature/")
            or git("status", "--porcelain") or git("rev-parse", "HEAD") != git("rev-parse", "origin/develop")):
        raise SystemExit("Для записи нужна чистая feature-ветка от origin/develop с той же версией")
    files = [ROOT / f for f in ("CLAUDE.md", "AGENTS.md")]
    text = files[0].read_text("utf8")
    if text != files[1].read_text("utf8") or text.count("**Готово:**") != 1:
        raise SystemExit("Проверьте синхронность инструкций и раздел статуса")
    text = re.sub(r"^\*\*Деплой:\*\* .*\n", "", text, flags=re.M)
    text = text.replace("**Готово:**", line + "\n**Готово:**")
    for path in files:
        path.write_text(text, encoding="utf8", newline="\n")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("check").add_argument("--sync", action="store_true")
    sub.add_parser("audit").add_argument("--limit", type=int, choices=range(1, 21), default=5)
    verify = sub.add_parser("confirm")
    verify.add_argument("run_id", type=int)
    verify.add_argument("--record", action="store_true")
    args = parser.parse_args()
    if args.action == "check":
        preflight(args.sync)
    elif args.action == "audit":
        audit(args.limit)
    else:
        confirm(args.run_id, args.record)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.URLError as exc:
        raise SystemExit(f"GitHub API недоступен ({getattr(exc, 'code', 'сеть')}). Проверьте доступ или GH_TOKEN.") from None

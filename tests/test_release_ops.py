from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from scripts import ci_scope, release_ops


@pytest.mark.parametrize(("event", "base", "files", "short"), [
    ("pull_request", "develop", ["CLAUDE.md", "docs/guide.md"], True),
    ("pull_request", "develop", ["README.md", "bot/utils.py"], False),
    ("pull_request", "develop", ["docs/guide.md", ".github/workflows/tests.yml"], False),
    ("pull_request", "develop", ["docs/example.py"], False),
    ("pull_request", "develop", [], False),
    ("pull_request", "main", ["README.md"], False),
    ("push", "", ["README.md"], False),
])
def test_docs_scope(event, base, files, short):
    assert ci_scope.docs_only(event, base, files) == short


def test_diff_error_runs_full(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_BASE_REF", "develop")
    monkeypatch.setattr(ci_scope.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    assert ci_scope.scope() == "full"


def test_release_freeze_moscow():
    assert release_ops.allowed_date(datetime(2026, 12, 14, 20, 59, tzinfo=timezone.utc))
    assert not release_ops.allowed_date(datetime(2026, 12, 14, 21, tzinfo=timezone.utc))
    assert not release_ops.allowed_date(datetime(2026, 12, 31, 20, 59, tzinfo=timezone.utc))
    assert release_ops.allowed_date(datetime(2026, 12, 31, 21, tzinfo=timezone.utc))


def test_only_current_main_success_confirms_deploy():
    run = dict(event="push", head_branch="main", head_sha="abc", path=".github/workflows/tests.yml", conclusion="success")
    jobs = [dict(name=name, conclusion="success") for name in ("lint", "pytest", "release", "deploy")]
    assert release_ops.confirmed(run, jobs, "abc")
    assert not release_ops.confirmed(run, jobs, "def")
    assert not release_ops.confirmed(dict(run, event="pull_request"), jobs, "abc")
    assert not release_ops.confirmed(run, jobs[:-1], "abc")
    jobs[-1]["conclusion"] = "skipped"
    assert not release_ops.confirmed(run, jobs, "abc")


def test_audit_refreshes_stale_history(monkeypatch, capsys):
    def get(path):
        if path == "branches/main":
            return {"commit": {"sha": "latest"}}
        current = "head_sha=latest" in path
        return {"workflow_runs": [dict(head_sha="latest" if current else "old", id=1, head_branch="main",
                                       path=".github/workflows/tests.yml", conclusion="success")]}

    monkeypatch.setattr(release_ops, "api", get)
    monkeypatch.setattr(release_ops, "jobs", lambda r: [])
    release_ops.audit(1)
    assert "latest" in capsys.readouterr().out


def test_release_checks_fail_before_writing(monkeypatch):
    monkeypatch.setattr(release_ops, "git", lambda *args: "test")
    def fake_run(command, **kwargs):
        assert "--report" not in command
        return SimpleNamespace(returncode=int("pytest" in command), stdout="1 failed, 10 passed", stderr="")

    monkeypatch.setattr(release_ops.subprocess, "run", fake_run)
    with pytest.raises(SystemExit):
        release_ops.preflight(True)

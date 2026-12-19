"""Only narrow documentation PRs into develop qualify for the short test suite."""
import os
import subprocess

DOCS = {"README.md", "TESTING.md", "CLAUDE.md", "AGENTS.md", "RELEASE_NOTES.md"}


def docs_only(event, base, paths):
    return (event == "pull_request" and base == "develop" and bool(paths)
            and all(p in DOCS or (p.startswith("docs/") and p.endswith(".md")) for p in paths))


def scope():
    if os.getenv("GITHUB_EVENT_NAME") != "pull_request" or os.getenv("GITHUB_BASE_REF") != "develop":
        return "full"
    # PR checkout is a synthetic merge. Include both sides of renames, even deleted code.
    diff = subprocess.run(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD"],
                          capture_output=True)
    if diff.returncode:
        return "full"
    paths = os.fsdecode(diff.stdout).rstrip("\0").split("\0")
    return "docs" if docs_only("pull_request", "develop", paths) else "full"


if __name__ == "__main__":
    print("scope=" + scope())

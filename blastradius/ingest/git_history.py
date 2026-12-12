"""Local git operations: clone/update, commit log with per-file numstat."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# "Fix thing (#1234)" (squash merge) or "Merge pull request #1234 from ..."
_PR_RE = re.compile(r"(?:Merge pull request #(\d+)|\(#(\d+)\)\s*$)", re.MULTILINE)

_SEP = "\x1e"  # record separator between commits
_FS = "\x1f"   # field separator inside header


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


def clone_or_update(full_name: str, repos_dir: Path) -> Path:
    repos_dir.mkdir(parents=True, exist_ok=True)
    dest = repos_dir / full_name.replace("/", "__")
    if (dest / ".git").exists():
        git(dest, "fetch", "--quiet", "origin")
        branch = default_branch(dest)
        git(dest, "checkout", "--quiet", branch)
        git(dest, "reset", "--quiet", "--hard", f"origin/{branch}")
    else:
        subprocess.run(
            ["git", "clone", "--quiet", f"https://github.com/{full_name}.git", str(dest)],
            check=True,
        )
    return dest


def default_branch(repo: Path) -> str:
    try:
        ref = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD").strip()
        return ref.rsplit("/", 1)[-1]
    except RuntimeError:
        return git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def head_sha(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def tracked_files(repo: Path, suffix: str = ".py") -> list[str]:
    return [p for p in git(repo, "ls-files").splitlines() if p.endswith(suffix)]


def parse_pr_number(message: str) -> int | None:
    first_line = message.splitlines()[0] if message else ""
    m = _PR_RE.search(first_line)
    if m:
        return int(m.group(1) or m.group(2))
    return None


@dataclass
class CommitRecord:
    sha: str
    author: str
    authored_at: datetime
    message: str
    pr_number: int | None
    files: list[tuple[str, int | None, int | None]] = field(default_factory=list)


def iter_commits(repo: Path, since: str | None = None, max_count: int | None = None) -> list[CommitRecord]:
    """First-parent history of HEAD with numstat. Merge commits are diffed
    against their first parent, so a merged PR's merge commit carries the
    full set of files the PR touched."""
    args = [
        "log", "--first-parent", "-m", "--numstat", "--no-renames",
        f"--format={_SEP}%H{_FS}%an{_FS}%aI{_FS}%B{_FS}",
    ]
    if since:
        args.append(f"--since={since}")
    if max_count:
        args.append(f"--max-count={max_count}")
    out = git(repo, *args)
    commits: list[CommitRecord] = []
    for rec in out.split(_SEP):
        if not rec.strip():
            continue
        parts = rec.split(_FS)
        if len(parts) < 5:
            continue
        sha, author, date, message, stat = parts[0], parts[1], parts[2], parts[3].strip(), parts[4]
        files = []
        for line in stat.strip().splitlines():
            cols = line.split("\t")
            if len(cols) != 3:
                continue
            add, dele, path = cols
            files.append((path, int(add) if add.isdigit() else None, int(dele) if dele.isdigit() else None))
        commits.append(CommitRecord(
            sha=sha.strip(), author=author, authored_at=datetime.fromisoformat(date),
            message=message, pr_number=parse_pr_number(message), files=files,
        ))
    return commits


def last_commit_per_file(repo: Path, paths: list[str]) -> dict[str, str]:
    """Most recent commit SHA touching each path (single git log pass)."""
    wanted = set(paths)
    result: dict[str, str] = {}
    out = git(repo, "log", "--format=\x1e%H", "--name-only", "--no-renames")
    for rec in out.split("\x1e"):
        lines = [l for l in rec.strip().splitlines() if l]
        if not lines:
            continue
        sha, files = lines[0], lines[1:]
        for f in files:
            if f in wanted and f not in result:
                result[f] = sha
        if len(result) == len(wanted):
            break
    return result

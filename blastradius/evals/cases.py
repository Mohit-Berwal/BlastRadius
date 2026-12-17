"""Eval cases from real history: an issue, and the merged PR that closed it.

Ground truth is the library files (and the symbols in them) that the PR
changed, as they existed at `base`, the commit just before the PR landed.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

# Library source, including Flask's layout before it moved under src/.
LIB_PREFIXES = {"pallets/flask": ("src/flask/", "flask/"), "encode/httpx": ("httpx/",)}
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


@dataclass
class Case:
    repo: str
    pr: int
    issue: int
    title: str
    body: str
    base: str
    lib_files: list[str]
    test_files: list[str]
    hunks: dict[str, list[tuple[int, int]]] = field(default_factory=dict)  # old-side line ranges
    fix: str = ""  # the commit that landed the PR


def is_lib(repo: str, path: str) -> bool:
    return path.endswith(".py") and path.startswith(LIB_PREFIXES[repo])


def is_test_module(path: str) -> bool:
    return path.startswith("tests/") and path.rsplit("/", 1)[-1].startswith("test_") and path.endswith(".py")


def parse_hunks(diff: str) -> dict[str, list[tuple[int, int]]]:
    """Old-side line ranges per file from `git diff -U0`. An insertion after
    line n is the range (n, n)."""
    out: dict[str, list[tuple[int, int]]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else None
        elif path and (m := _HUNK.match(line)):
            start, n = int(m[1]), int(m[2] if m[2] is not None else 1)
            out.setdefault(path, []).append((start, start + max(n, 1) - 1))
    return out


def _git(repo: Path, *args: str) -> str | None:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.stdout if r.returncode == 0 else None


def build_cases(conn: psycopg.Connection, repos_dir: Path,
                only: tuple[str, int] | None = None) -> tuple[list[Case], dict[str, int]]:
    """All usable cases, oldest first, plus counts of what was left out and why.
    `only` = (repo, issue number) builds just that one."""
    rows = conn.execute(
        """SELECT DISTINCT ON (r.full_name, p.number)
                  r.full_name AS repo, p.number AS pr, p.merge_commit_sha AS sha, p.merged_at,
                  i.number AS issue, i.title, coalesce(i.body, '') AS body,
                  i.created_at < p.created_at AS issue_first
           FROM pr_issue_links l
           JOIN repos r ON r.id = l.repo_id
           JOIN pull_requests p ON p.repo_id = l.repo_id AND p.number = l.pr_number
           JOIN issues i ON i.repo_id = l.repo_id AND i.number = l.issue_number
           WHERE l.link_type = 'closes' AND r.full_name = ANY(%s)
           ORDER BY r.full_name, p.number, i.number""", (list(LIB_PREFIXES),)).fetchall()
    cases, skipped = [], {"issue_opened_after_pr": 0, "commit_missing": 0, "no_library_file_changed": 0}
    for r in sorted(rows, key=lambda r: r["merged_at"]):
        if only and (r["repo"], r["issue"]) != only:
            continue
        if not r["issue_first"]:  # text may have been written knowing the fix
            skipped["issue_opened_after_pr"] += 1
            continue
        clone = repos_dir / r["repo"].replace("/", "__")
        base = _git(clone, "rev-parse", "--verify", f"{r['sha']}^1")
        if not base:
            skipped["commit_missing"] += 1
            continue
        base = base.strip()
        # Only files present at base: a file the PR creates can't be found beforehand.
        hunks = parse_hunks(_git(clone, "diff", "-U0", "--no-renames", "--no-ext-diff", base, r["sha"], "--", "*.py") or "")
        lib = sorted(p for p in hunks if is_lib(r["repo"], p))
        if not lib:
            skipped["no_library_file_changed"] += 1
            continue
        cases.append(Case(r["repo"], r["pr"], r["issue"], r["title"], r["body"], base, lib,
                          sorted(p for p in hunks if is_test_module(p)), hunks, r["sha"]))
    return cases, skipped


def changed_symbols(symbols: list[dict], ranges: list[tuple[int, int]]) -> set[int]:
    """Ids of the innermost symbols (of one file) overlapping the changed ranges."""
    out: set[int] = set()
    for lo, hi in ranges:
        hits = [s for s in symbols if s["start_line"] <= hi and s["end_line"] >= lo]
        out |= {s["id"] for s in hits if not any(
            o is not s and o["start_line"] >= s["start_line"] and o["end_line"] <= s["end_line"]
            and (o["start_line"], o["end_line"]) != (s["start_line"], s["end_line"]) for o in hits)}
    return out

"""Summaries stored in the repo (summaries/<owner>__<name>.jsonl), keyed by
(qualified_name, content_hash). Lets summaries be written outside the API
path (e.g. by hand or in a Claude Code session) and loaded during ingest.
A summary applies only while the symbol's code hash still matches."""
from __future__ import annotations

import json
from pathlib import Path

SUMMARIES_DIR = Path(__file__).resolve().parent.parent / "summaries"


def path_for(full_name: str) -> Path:
    return SUMMARIES_DIR / f"{full_name.replace('/', '__')}.jsonl"


def load(full_name: str) -> dict[tuple[str, str], tuple[str, str]]:
    """(qualified_name, content_hash) -> (summary, model)."""
    p = path_for(full_name)
    out: dict[tuple[str, str], tuple[str, str]] = {}
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[(r["qualified_name"], r["content_hash"])] = (r["summary"], r["model"])
    return out


def merge(full_name: str, entries: list[dict]) -> int:
    """Add or replace entries; rewrite the file sorted for stable diffs."""
    current = {(r["qualified_name"], r["content_hash"]): r for r in _rows(full_name)}
    for e in entries:
        current[(e["qualified_name"], e["content_hash"])] = e
    p = path_for(full_name)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(current.values(), key=lambda r: (r["qualified_name"], r["content_hash"]))
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return len(entries)


def _rows(full_name: str) -> list[dict]:
    p = path_for(full_name)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

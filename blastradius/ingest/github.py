"""GitHub REST ingestion: merged PRs and closed issues, plus PR->issue links."""
from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.github.com"

# Closing keywords per GitHub docs, plus bare "#123" references.
_CLOSES_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(?:[\w.-]+/[\w.-]+)?#(\d+)", re.IGNORECASE
)
_REF_RE = re.compile(r"(?<![\w/])#(\d+)\b")

# A PR that mentions more issues than this is a changelog, release or
# dependency-bump PR (Dependabot lists upstream projects' issue numbers);
# its bare "#N" mentions say nothing about this repo's issues.
MAX_REFERENCES = 10

BUG_LABEL_HINTS = ("bug", "regression", "crash", "defect", "error")


def extract_issue_links(text: str | None, author: str | None = None) -> dict[int, str]:
    """Map issue number -> link type ('closes' wins over 'references').

    Bot-authored PRs yield no links, and bare references are dropped from PRs
    that mention more than MAX_REFERENCES issues.
    """
    if not text or (author or "").endswith("[bot]"):
        return {}
    refs = {int(n) for n in _REF_RE.findall(text)}
    links: dict[int, str] = {} if len(refs) > MAX_REFERENCES else dict.fromkeys(refs, "references")
    for n in _CLOSES_RE.findall(text):
        links[int(n)] = "closes"
    return links


@dataclass
class GitHubClient:
    token: str | None

    def __post_init__(self) -> None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        self._http = httpx.Client(base_url=API, headers=headers, timeout=30.0)

    def _get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        for attempt in range(5):
            r = self._http.get(url, params=params)
            if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
                reset = int(r.headers.get("x-ratelimit-reset", time.time() + 60))
                wait = max(1, reset - int(time.time())) + 1
                if wait > 900:
                    raise RuntimeError(
                        f"GitHub rate limit exhausted; resets in {wait}s. Set GITHUB_TOKEN to raise the limit."
                    )
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r
        r.raise_for_status()
        return r

    def _paginate(self, url: str, params: dict[str, Any], limit: int | None) -> Iterator[dict]:
        count = 0
        next_url: str | None = url
        next_params: dict[str, Any] | None = {**params, "per_page": 100}
        while next_url:
            r = self._get(next_url, next_params)
            for item in r.json():
                yield item
                count += 1
                if limit and count >= limit:
                    return
            next_url = r.links.get("next", {}).get("url")
            next_params = None  # the next link already carries the query

    def merged_pulls(self, full_name: str, limit: int | None = None) -> Iterator[dict]:
        for pr in self._paginate(
            f"/repos/{full_name}/pulls",
            {"state": "closed", "sort": "updated", "direction": "desc"},
            limit=None,
        ):
            if pr.get("merged_at"):
                yield pr
                if limit is not None:
                    limit -= 1
                    if limit <= 0:
                        return

    def closed_issues(self, full_name: str, limit: int | None = None) -> Iterator[dict]:
        # The issues endpoint also returns PRs; skip them.
        count = 0
        for it in self._paginate(
            f"/repos/{full_name}/issues",
            {"state": "closed", "sort": "updated", "direction": "desc"},
            limit=None,
        ):
            if "pull_request" in it:
                continue
            yield it
            count += 1
            if limit and count >= limit:
                return

    def pull_files(self, full_name: str, number: int) -> list[dict]:
        return list(self._paginate(f"/repos/{full_name}/pulls/{number}/files", {}, limit=3000))

    def repo_info(self, full_name: str) -> dict:
        return self._get(f"/repos/{full_name}").json()

    def close(self) -> None:
        self._http.close()


def is_bug(labels: list[str], title: str) -> bool:
    text = " ".join(labels).lower()
    return any(h in text for h in BUG_LABEL_HINTS) or title.lower().startswith(("fix", "bug"))

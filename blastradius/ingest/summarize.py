"""1-2 sentence LLM summaries for symbols and PRs, so embeddings capture
what code does and why it exists, not just its syntax."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Callable, Iterable

import anthropic

from blastradius.config import SUMMARY_MODEL

log = logging.getLogger(__name__)

SYMBOL_SYSTEM = (
    "You write retrieval summaries for a code search index. Given one Python symbol, "
    "write 1-2 plain sentences: what it does and the role it plays in the codebase "
    "(who would call it, what it guards or transforms). Mention notable side effects, "
    "raised exceptions, or state it mutates. No preamble, no markdown, no restating the signature."
)

PR_SYSTEM = (
    "You write retrieval summaries for a code search index. Given a merged pull request, "
    "write 1-2 plain sentences: what behavior changed and why (the bug or need it addressed). "
    "Name the affected components. No preamble, no markdown."
)


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic(max_retries=4)


def _complete(client: anthropic.Anthropic, system: str, prompt: str) -> str | None:
    resp = client.messages.create(
        model=SUMMARY_MODEL,
        max_tokens=1024,
        system=system,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": prompt}],
    )
    if resp.stop_reason == "refusal":
        log.warning("summary refused: %s", resp.stop_details)
        return None
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    return text or None


def symbol_prompt(file_path: str, qualified_name: str, kind: str, code: str) -> str:
    return f"File: {file_path}\nSymbol: {qualified_name} ({kind})\n\n```python\n{code}\n```"


def pr_prompt(title: str, body: str | None, files: list[str]) -> str:
    body = (body or "").strip() or "(no description)"
    file_list = "\n".join(f"- {f}" for f in files[:200])
    return f"Title: {title}\n\nDescription:\n{body}\n\nFiles changed:\n{file_list}"


def summarize_many(
    items: Iterable[tuple[object, str]],
    system: str,
    on_result: Callable[[object, str], None],
    workers: int = 8,
) -> tuple[int, int]:
    """Run (key, prompt) pairs concurrently; call on_result(key, summary) on the
    calling thread as each finishes. Returns (ok, failed)."""
    client = _client()
    ok = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_complete, client, system, prompt): key for key, prompt in items}
        for fut in as_completed(futures):
            key = futures[fut]
            try:
                summary = fut.result()
            except anthropic.AuthenticationError:
                pool.shutdown(cancel_futures=True)
                raise
            except anthropic.APIStatusError as e:
                log.warning("summary failed for %s: %s", key, e)
                failed += 1
                continue
            except anthropic.APIConnectionError as e:
                log.warning("summary connection error for %s: %s", key, e)
                failed += 1
                continue
            if summary:
                on_result(key, summary)
                ok += 1
            else:
                failed += 1
    return ok, failed

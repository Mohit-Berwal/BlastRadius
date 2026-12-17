"""Tools the agent can call: the same read-only functions the MCP server exposes."""
from __future__ import annotations

import json

from blastradius import mcp_server as t

MAX_RESULT_CHARS = 12_000

_STR, _INT = {"type": "string"}, {"type": "integer"}
_REPO = {"type": "string", "description": "owner/name, e.g. pallets/flask"}


def _tool(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required}}}


SCHEMAS = [
    _tool("search", "Search code symbols, merged PRs and closed issues by meaning and keywords. "
          "Code results have title = qualified name and ref = file:start-end.",
          {"query": {**_STR, "description": "Natural language or identifiers"}, "repo": _REPO,
           "kinds": {"type": "array", "items": {"type": "string", "enum": ["symbol", "pr", "issue"]},
                     "description": "Default: all three"},
           "k": {**_INT, "description": "Number of results, default 8"}}, ["query"]),
    _tool("read_code", "Read source with line numbers: either a symbol by qualified name, or a "
          "repo-relative path with optional line range (max 300 lines).",
          {"repo": _REPO, "symbol": _STR, "path": _STR, "start_line": _INT, "end_line": _INT}, ["repo"]),
    _tool("impact", "What depends on a symbol or .py file: affected code, affected tests, files that "
          "change together with it, recent PRs.",
          {"target": {**_STR, "description": "Qualified name or repo-relative .py path"}, "repo": _REPO}, ["target"]),
    _tool("get_pr", "A merged PR: description, changed files, linked issues.",
          {"repo": _REPO, "number": _INT}, ["repo", "number"]),
    _tool("get_issue", "A closed issue: description and the PRs that closed it.",
          {"repo": _REPO, "number": _INT}, ["repo", "number"]),
]
_FUNCTIONS = {"search": t.search, "read_code": t.read_code, "impact": t.impact,
              "get_pr": t.get_pr, "get_issue": t.get_issue}
_PARAMS = {s["function"]["name"]: s["function"]["parameters"] for s in SCHEMAS}


def run_tool(name: str, arguments: str) -> str:
    """Run one tool call. Mistakes come back as text so the model can correct itself."""
    if name not in _FUNCTIONS:
        return json.dumps({"error": f"unknown tool {name!r}; available: {sorted(_FUNCTIONS)}"})
    try:
        args = json.loads(arguments)
    except ValueError as e:
        return json.dumps({"error": f"arguments are not valid JSON: {e}"})
    if not isinstance(args, dict):
        return json.dumps({"error": "arguments must be a JSON object"})
    args = {k: v for k, v in args.items() if v is not None}
    spec = _PARAMS[name]
    if unknown := sorted(set(args) - set(spec["properties"])):
        return json.dumps({"error": f"unknown arguments {unknown}; allowed: {sorted(spec['properties'])}"})
    if missing := [r for r in spec["required"] if r not in args]:
        return json.dumps({"error": f"missing arguments {missing}"})
    try:
        text = json.dumps(_FUNCTIONS[name](**args), default=str, ensure_ascii=False)
    except (ValueError, TypeError) as e:
        return json.dumps({"error": str(e)})
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + " ...(truncated; ask for something narrower)"
    return text

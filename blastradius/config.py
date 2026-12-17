from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

# Find .env from the current directory first, then from this package's checkout,
# so commands work from any folder (an MCP client may start us elsewhere).
_ENV_FILE = find_dotenv(usecwd=True) or str(Path(__file__).resolve().parent.parent / ".env")
load_dotenv(_ENV_FILE)
# Relative paths in .env (BLASTRADIUS_DATA_DIR=./data) are relative to the .env file.
_BASE_DIR = Path(_ENV_FILE).resolve().parent if Path(_ENV_FILE).exists() else Path.cwd()

# Default target repos for development and the eval benchmark.
DEFAULT_REPOS = ["pallets/flask", "encode/httpx"]

SUMMARY_MODEL = "claude-haiku-5-5"
COHERE_AGENT_MODEL = "command-a-plus-05-2026"  # investigation agent (free trial key)

# Local models for search (ONNX via fastembed; no API key, downloaded once to
# <data_dir>/models). The embedder is trained on code and natural language.
EMBED_MODEL = "jinaai/jina-embeddings-v2-base-code"
EMBED_DIM = 768
RERANK_MODEL = "jinaai/jina-reranker-v1-turbo-en"


@dataclass(frozen=True)
class Settings:
    database_url: str
    github_token: str | None
    data_dir: Path

    @property
    def repos_dir(self) -> Path:
        override = os.environ.get("BLASTRADIUS_REPOS_DIR")  # set by the agent eval
        return Path(override) if override else self.data_dir / "repos"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"


def get_settings() -> Settings:
    db = os.environ.get("DATABASE_URL")
    if not db:
        raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return Settings(
        database_url=db,
        github_token=os.environ.get("GITHUB_TOKEN") or None,
        data_dir=(_BASE_DIR / os.environ.get("BLASTRADIUS_DATA_DIR", "./data")).resolve(),
    )

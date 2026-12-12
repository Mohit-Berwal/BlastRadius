from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# Default target repos for development and the eval benchmark.
DEFAULT_REPOS = ["pallets/flask", "encode/httpx"]

SUMMARY_MODEL = "claude-haiku-5-5"
AGENT_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class Settings:
    database_url: str
    github_token: str | None
    data_dir: Path

    @property
    def repos_dir(self) -> Path:
        return self.data_dir / "repos"


def get_settings() -> Settings:
    db = os.environ.get("DATABASE_URL")
    if not db:
        raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return Settings(
        database_url=db,
        github_token=os.environ.get("GITHUB_TOKEN") or None,
        data_dir=Path(os.environ.get("BLASTRADIUS_DATA_DIR", "./data")).resolve(),
    )

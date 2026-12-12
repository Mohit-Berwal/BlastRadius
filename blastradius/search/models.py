"""Local embedding and reranking models (fastembed / ONNX), loaded once per process."""
from __future__ import annotations

import os
from functools import lru_cache

from blastradius.config import EMBED_MODEL, RERANK_MODEL, get_settings

# Windows without Developer Mode can't create the symlinks the Hugging Face
# cache prefers; it falls back to copies, which is fine. Silence the warning.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


@lru_cache(maxsize=1)
def embedder():
    from fastembed import TextEmbedding
    return TextEmbedding(EMBED_MODEL, cache_dir=str(get_settings().models_dir))


@lru_cache(maxsize=1)
def reranker():
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder(RERANK_MODEL, cache_dir=str(get_settings().models_dir))


def embed_documents(texts: list[str], batch_size: int = 16) -> list:
    return list(embedder().passage_embed(texts, batch_size=batch_size))  # numpy arrays


def embed_query(text: str):
    return next(iter(embedder().query_embed(text)))


def rerank(query: str, docs: list[str]) -> list[float]:
    return [float(s) for s in reranker().rerank(query, docs, batch_size=16)]

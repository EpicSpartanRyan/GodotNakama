"""Shared Qdrant search helpers for the GodotNakama docs RAG.

Dense-only search misses exact symbol and API names: the embedding of
"CharacterBody2D" is close to many Godot class docs, and the right one
often lands outside the top hits. This module adds the lexical half,
following qdrant/skills/search-types (hybrid-search / search-types):

- BM25 on a full-text index (Qdrant 1.20+, the recommended default):
  a `text` payload index with `scoring` enabled on the chunk `text`
  payload. No re-upload, no embeddings — the index builds from the
  stored payload. Tokenizer `multilingual`, no stemming, no stopwords:
  the corpus mixes English prose with code identifiers, and stemming
  would mangle exact symbol tokens. (The `code` tokenizer is the
  tuning knob if exact matches still miss.)
- Hybrid query: one Query API call with two prefetches (dense vector +
  BM25 `text` query on the `text` field) fused with RRF at Qdrant's
  defaults (k=2, equal weights). Tune k/weights only from eval labels
  (see docs/eval-rag-hybrid.py).

The MCP server never creates the index itself (it is a read-only
server): `ensure_bm25_index` is run once by hand
(`docs/ensure-bm25-index.py`) or by `docs/build-rag.sh` on a fresh
build. Until the index exists, `search_hybrid` raises BM25IndexMissing
and callers fall back to dense-only.
"""

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Fusion,
    FusionQuery,
    Prefetch,
    QuantizationSearchParams,
    SearchParams,
    TextIndexParams,
    TextQuery,
    TokenizerType,
)

BM25_FIELD = "text"
# Per-prefetch candidate pool; the skill's rule of thumb is
# prefetch_limit >= final_limit x chunks-per-document, and chunks here
# are ~2000 chars, so 20 is ample for top <= 10.
HYBRID_PREFETCH_LIMIT = 20
# int8 + rescore (quantized vectors are searched first, then the top
# candidates are rescored against the stored original vectors, so
# Recall@10 stays ~1.00). The rescore lives HERE, in the query path —
# a reindex or a quantization change can never silently drop it.
# oversampling=2.0 pulls 2x candidates into the rescore pool; hnsw_ef
# is Qdrant's default (128), stated explicitly so it is tunable.
SEARCH_PARAMS = SearchParams(
    hnsw_ef=128,
    quantization=QuantizationSearchParams(rescore=True, oversampling=2.0),
)


class BM25IndexMissing(RuntimeError):
    """The BM25 full-text index is not present on the collection."""


def bm25_index_status(client: QdrantClient, collection_name: str) -> tuple[bool, str]:
    """(available, detail) for the BM25 text index on the collection."""
    try:
        info = client.get_collection(collection_name=collection_name)
    except Exception as e:  # noqa: BLE001 - surface as "not available"
        return False, f"cannot read collection {collection_name!r}: {e}"
    schema = getattr(info, "payload_schema", None) or {}
    entry = schema.get(BM25_FIELD)
    if entry is None:
        return False, f"no payload index on field {BM25_FIELD!r}"
    if getattr(getattr(entry, "params", None), "scoring", None):
        return True, "BM25 text index present with scoring enabled"
    return False, f"payload index on {BM25_FIELD!r} exists but scoring is off"


def ensure_bm25_index(client: QdrantClient, collection_name: str) -> str:
    """Create the BM25 text index if missing; returns what happened."""
    available, detail = bm25_index_status(client, collection_name)
    if available:
        return f"already present: {detail}"
    client.create_payload_index(
        collection_name=collection_name,
        field_name=BM25_FIELD,
        field_schema=TextIndexParams(
            type="text",
            tokenizer=TokenizerType.MULTILINGUAL,
            lowercase=True,
            scoring=True,
        ),
    )
    available, detail = bm25_index_status(client, collection_name)
    if not available:
        raise RuntimeError(f"BM25 index creation did not stick: {detail}")
    return f"created: {detail}"


def search_dense(client, embedder, collection_name: str, query: str, top: int) -> list:
    """Dense-only search (the pre-hybrid path). Returns ScoredPoints."""
    (qvec,) = embedder.embed([query])
    return client.query_points(
        collection_name=collection_name,
        query=list(map(float, qvec)),
        search_params=SEARCH_PARAMS,
        limit=top,
    ).points


def search_hybrid(
    client,
    embedder,
    collection_name: str,
    query: str,
    top: int,
    prefetch_limit: int = HYBRID_PREFETCH_LIMIT,
) -> list:
    """Hybrid search: dense prefetch + BM25 text prefetch, fused with RRF.

    Raises BM25IndexMissing when the text index is not present — the
    caller decides whether to fall back to dense-only.
    """
    available, detail = bm25_index_status(client, collection_name)
    if not available:
        raise BM25IndexMissing(
            f"hybrid search needs the BM25 text index on field "
            f"{BM25_FIELD!r} ({detail}); run "
            "`python docs/ensure-bm25-index.py` — no re-ingest needed."
        )
    (qvec,) = embedder.embed([query])
    return client.query_points(
        collection_name=collection_name,
        prefetch=[
            # The rescore params sit on the dense prefetch, not on the
            # outer query: the outer query is an RRF fusion (no vector
            # search of its own), so top-level search_params would be
            # inert here. The text prefetch needs no vector params.
            Prefetch(
                query=list(map(float, qvec)),
                limit=prefetch_limit,
                params=SEARCH_PARAMS,
            ),
            Prefetch(
                query=TextQuery(text=query),
                using=BM25_FIELD,
                limit=prefetch_limit,
            ),
        ],
        query=FusionQuery(fusion=Fusion.RRF),
        limit=top,
    ).points

"""backend/ai/search_rrf.py - SQLite FTS5 BM25 + INT8 Vectors + Reciprocal Rank Fusion.

The vectors are hashed words and character trigrams, not output of a language model. They
find partial and misspelled names that BM25 misses, but they do not capture meaning.
"""

from __future__ import annotations

import datetime
import hashlib
import re
from typing import Any, Dict, List, Tuple

import numpy as np

from backend.core.database import DatabaseManager, db

EMBEDDING_DIM = 384
MIN_VECTOR_SIMILARITY = 0.2  # below this, matches are mostly hash collisions


def text_to_embedding(text: str, dim: int = EMBEDDING_DIM) -> np.ndarray:
    """Hashes words, word pairs and character trigrams into an L2-normalised vector."""
    if not text or not text.strip():
        return np.zeros(dim, dtype=np.float32)

    vec = np.zeros(dim, dtype=np.float32)
    tokens = re.findall(r"\w+", text.lower())
    if not tokens:
        return np.zeros(dim, dtype=np.float32)

    features = tokens + [f"{tokens[i]}_{tokens[i+1]}" for i in range(len(tokens) - 1)]
    features += [f"#{t[i:i+3]}" for t in tokens for i in range(len(t) - 2)]

    for feat in features:
        h = int(hashlib.md5(feat.encode("utf-8")).hexdigest()[:16], 16)
        # Seeded pseudo-random projection across dimensions
        idx1 = h % dim
        idx2 = (h >> 16) % dim
        sign1 = 1.0 if (h >> 32) & 1 else -1.0
        sign2 = 1.0 if (h >> 48) & 1 else -1.0
        vec[idx1] += sign1
        vec[idx2] += sign2

    norm = np.linalg.norm(vec)
    if norm > 0:
        vec /= norm
    return vec


def quantize_to_int8(vec: np.ndarray) -> Tuple[bytes, float]:
    """Quantizes float32 embedding vector to INT8 byte array + scale factor."""
    max_val = float(np.max(np.abs(vec)))
    if max_val <= 1e-6:
        return bytes(len(vec)), 1.0
    scale = max_val / 127.0
    quantized = np.clip(np.round(vec / scale), -128, 127).astype(np.int8)
    return quantized.tobytes(), scale


def dequantize_from_int8(blob: bytes, scale: float, dim: int = EMBEDDING_DIM) -> np.ndarray:
    """Dequantizes INT8 byte array back to float32 embedding vector."""
    arr = np.frombuffer(blob, dtype=np.int8)
    if len(arr) != dim:
        arr = np.pad(arr, (0, max(0, dim - len(arr))))[:dim]
    return arr.astype(np.float32) * float(scale)


def reciprocal_rank_fusion(
    bm25_ranked: List[Dict[str, Any]],
    vec_ranked: List[Dict[str, Any]],
    k: int = 60,
    top_n: int = 50,
) -> List[Dict[str, Any]]:
    """Fuses BM25 lexical ranking and INT8 vector cosine similarity ranking via RRF (k=60).
    
    Formula: RRF_Score(d) = 1 / (k + rank_bm25(d)) + 1 / (k + rank_vec(d))
    """
    scores: Dict[str, float] = {}
    details: Dict[str, Dict[str, Any]] = {}
    bm25_positions: Dict[str, int] = {}
    vec_positions: Dict[str, int] = {}

    for rank, item in enumerate(bm25_ranked, start=1):
        rid = item["record_id"]
        bm25_positions[rid] = rank
        scores[rid] = scores.get(rid, 0.0) + (1.0 / (k + rank))
        details[rid] = item

    for rank, item in enumerate(vec_ranked, start=1):
        rid = item["record_id"]
        vec_positions[rid] = rank
        scores[rid] = scores.get(rid, 0.0) + (1.0 / (k + rank))
        if rid not in details:
            details[rid] = item

    fused = []
    for rid, rrf_score in sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top_n]:
        rec = dict(details[rid])
        rec["rrf_score"] = round(rrf_score, 5)
        rec["bm25_rank"] = bm25_positions.get(rid)
        rec["vec_rank"] = vec_positions.get(rid)
        fused.append(rec)

    return fused


class HybridRRFSearchEngine:
    """Fuses SQLite FTS5 BM25 with INT8 vector cosine similarity."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database

    def refresh_vectors(self, workspace_id: str) -> int:
        """Embeds new and changed records and drops vectors of deleted ones. Returns the number embedded."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self.db.get_connection() as conn:
            known = {
                r["record_id"]: r["text_hash"]
                for r in conn.execute(
                    "SELECT record_id, text_hash FROM vector_embeddings WHERE workspace_id = ?;", (workspace_id,)
                )
            }
            records = conn.execute(
                """
                SELECT id, 'ENTITY' AS kind, display_label || ' ' || canonical_value || ' ' || aliases_json AS text
                FROM entities WHERE workspace_id = :ws
                UNION ALL
                SELECT id, 'EVIDENCE', title || ' ' || summary_text || ' ' || source_name
                FROM evidence_artifacts WHERE workspace_id = :ws;
                """,
                {"ws": workspace_id},
            ).fetchall()
            rows = []
            for r in records:
                text = r["text"] or ""
                text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if known.pop(r["id"], None) != text_hash:
                    blob, scale = quantize_to_int8(text_to_embedding(text))
                    rows.append((r["id"], workspace_id, r["kind"], text_hash, blob, scale, now))
            conn.executemany("DELETE FROM vector_embeddings WHERE record_id = ?;", [(rid,) for rid in known])
            conn.executemany(
                """
                INSERT OR REPLACE INTO vector_embeddings (
                    record_id, workspace_id, record_kind, text_hash, vector_int8_blob, scale_factor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                rows,
            )
        return len(rows)

    def search_vectors(
        self, workspace_id: str, query_text: str, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Computes query embedding and ranks workspace records by cosine similarity."""
        query_vec = text_to_embedding(query_text)
        query_norm = np.linalg.norm(query_vec)
        if query_norm <= 1e-6:
            return []

        self.refresh_vectors(workspace_id)
        rows: List[Dict[str, Any]] = []
        with self.db.get_connection() as conn:
            cur = conn.execute(
                "SELECT record_id, record_kind, vector_int8_blob, scale_factor FROM vector_embeddings WHERE workspace_id = ?;",
                (workspace_id,),
            )
            for r in cur.fetchall():
                blob = r["vector_int8_blob"]
                scale = r["scale_factor"]
                rec_vec = dequantize_from_int8(blob, scale)
                rec_norm = np.linalg.norm(rec_vec)
                if rec_norm > 0:
                    sim = float(np.dot(query_vec, rec_vec) / (query_norm * rec_norm))
                else:
                    sim = 0.0

                if sim < MIN_VECTOR_SIMILARITY:
                    continue
                rows.append({
                    "record_id": r["record_id"],
                    "record_kind": r["record_kind"],
                    "cosine_similarity": round(sim, 4),
                })

        rows.sort(key=lambda x: x["cosine_similarity"], reverse=True)
        # Enrich top matches
        results = []
        for r in rows[:limit]:
            rid = r["record_id"]
            if r["record_kind"] == "ENTITY":
                ent = self.db.get_entity(rid)
                if ent:
                    r["title"] = ent["display_label"]
                    r["identifiers"] = f"{ent['canonical_value']} {ent['ftm_schema']}"
            else:
                ev = self.db.get_evidence(rid)
                if ev:
                    r["title"] = ev["title"]
                    r["identifiers"] = f"{ev['source_name']} {ev['connector_id']}"
            results.append(r)

        return results

    def hybrid_search(
        self,
        workspace_id: str,
        query: str,
        mode: str = "hybrid_rrf",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Runs BM25 ("bm25"), vector ("semantic") or fused ("hybrid_rrf") retrieval."""
        if mode == "bm25":
            return self.db.search_fts(workspace_id, query, limit=limit)

        if mode == "semantic":
            return self.search_vectors(workspace_id, query, limit=limit)

        # Hybrid RRF (Default)
        bm25_res = self.db.search_fts(workspace_id, query, limit=limit * 2)
        vec_res = self.search_vectors(workspace_id, query, limit=limit * 2)

        return reciprocal_rank_fusion(bm25_res, vec_res, k=60, top_n=limit)


# Singleton
hybrid_search_engine = HybridRRFSearchEngine()

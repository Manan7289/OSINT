"""backend/core/entity_resolution.py - 3-Pass Blocked Fellegi-Sunter EM Entity Resolution & Reversible Merge.

M05: 3-Pass Blocking, Unsupervised Fellegi-Sunter EM & Reversible Merge Engine.
"""

from __future__ import annotations

import datetime
import json
import math
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from backend.core.database import ConflictError, DatabaseManager, NotFoundError, db
from backend.core.provenance_fusion import cumulative_fusion


def jaro_winkler_similarity(s1: str, s2: str, p: float = 0.1) -> float:
    """Computes Jaro-Winkler string distance between two strings [0.0..1.0]."""
    if s1 == s2:
        return 1.0
    if not s1 or not s2:
        return 0.0

    len1, len2 = len(s1), len(s2)
    max_dist = max(len1, len2) // 2 - 1
    if max_dist < 0:
        max_dist = 0

    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0

    for i in range(len1):
        start = max(0, i - max_dist)
        end = min(i + max_dist + 1, len2)
        for j in range(start, end):
            if s2_matches[j] or s1[i] != s2[j]:
                continue
            s1_matches[i] = True
            s2_matches[j] = True
            matches += 1
            break

    if matches == 0:
        return 0.0

    t = 0
    k = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            t += 1
        k += 1

    transpositions = t // 2
    jaro = (
        (matches / len1)
        + (matches / len2)
        + ((matches - transpositions) / matches)
    ) / 3.0

    # Winkler prefix bonus (up to 4 matching characters)
    l = 0
    for i in range(min(4, len1, len2)):
        if s1[i] == s2[i]:
            l += 1
        else:
            break

    return jaro + (l * p * (1.0 - jaro))


def token_jaccard_similarity(s1: str, s2: str) -> float:
    """Computes word token Jaccard similarity |A ∩ B| / |A ∪ B|."""
    import re
    t1 = set(re.findall(r"\w+", s1.lower()))
    t2 = set(re.findall(r"\w+", s2.lower()))
    if not t1 and not t2:
        return 1.0
    if not t1 or not t2:
        return 0.0
    intersection = len(t1.intersection(t2))
    union = len(t1.union(t2))
    return intersection / union if union > 0 else 0.0


class FellegiSunterResolver:
    """Fellegi-Sunter EM Entity Resolver with Bayesian Beta prior smoothing."""

    def __init__(
        self,
        m_initial: float = 0.88,
        u_initial: float = 0.12,
        alpha_m: float = 8.0,
        beta_m: float = 1.0,
        alpha_u: float = 1.0,
        beta_u: float = 9.0,
    ) -> None:
        self.m_initial = m_initial
        self.u_initial = u_initial
        self.alpha_m = alpha_m
        self.beta_m = beta_m
        self.alpha_u = alpha_u
        self.beta_u = beta_u
        self.m_probs: np.ndarray | None = None
        self.u_probs: np.ndarray | None = None
        self.lambda_param: float = 0.15

    def fit_em(
        self, gamma_matrix: np.ndarray, max_iter: int = 15
    ) -> Tuple[float, List[float], List[float], List[float], np.ndarray]:
        """Expectation-Maximization fitting with Bayesian Beta prior smoothing."""
        M, K = gamma_matrix.shape
        if M == 0:
            self.m_probs = np.full(K, self.m_initial)
            self.u_probs = np.full(K, self.u_initial)
            return self.lambda_param, self.m_probs.tolist(), self.u_probs.tolist(), [], np.array([])

        lam = self.lambda_param
        m = np.full(K, self.m_initial, dtype=np.float64)
        u = np.full(K, self.u_initial, dtype=np.float64)
        total_log2_w = np.zeros(M)
        p = np.full(M, lam)

        for _ in range(max_iter):
            # E-step
            log_bf = gamma_matrix * np.log2(np.clip(m / u, 1e-4, 1e4)) + (
                1.0 - gamma_matrix
            ) * np.log2(np.clip((1.0 - m) / (1.0 - u), 1e-4, 1e4))
            total_log2_w = np.sum(log_bf, axis=1)

            odds = (lam / max(1e-4, 1.0 - lam)) * (2.0 ** np.clip(total_log2_w, -30, 30))
            p = odds / (1.0 + odds)

            # M-step with Bayesian Beta prior smoothing
            m_num = np.sum(p[:, None] * gamma_matrix, axis=0)
            g_sum = float(np.sum(p))
            u_num = np.sum((1.0 - p[:, None]) * gamma_matrix, axis=0)
            one_minus_g_sum = float(np.sum(1.0 - p))

            m = np.clip(
                (self.alpha_m + m_num) / (self.alpha_m + self.beta_m + g_sum),
                0.50,
                0.995,
            )
            u = np.clip(
                (self.alpha_u + u_num) / (self.alpha_u + self.beta_u + one_minus_g_sum),
                0.005,
                0.40,
            )
            lam = float(np.clip(np.mean(p), 0.05, 0.85))

        self.m_probs = m
        self.u_probs = u
        self.lambda_param = lam
        return lam, m.tolist(), u.tolist(), p.tolist(), total_log2_w


def run_fellegi_sunter_em(
    gamma_matrix: np.ndarray, max_iter: int = 15
) -> Tuple[float, List[float], List[float], List[float], np.ndarray]:
    """Unsupervised Expectation-Maximization (EM) Fellegi-Sunter parameter estimation."""
    resolver = FellegiSunterResolver()
    return resolver.fit_em(gamma_matrix, max_iter=max_iter)


def cross_reference_sanctions(entity_dict: Dict[str, Any], database: Any) -> Optional[Dict[str, Any]]:
    """Deterministically cross-references an aircraft, vessel, or organization against sanctions_index.
    Matches on MMSI, IMO, ICAO24, Tail Number, or high Jaro-Winkler (>= 0.94) name match.
    """
    if not database:
        return None

    # Check identifiers
    mmsi = entity_dict.get("mmsi") or entity_dict.get("properties", {}).get("mmsi")
    imo = entity_dict.get("imo") or entity_dict.get("properties", {}).get("imo")
    icao24 = entity_dict.get("icao24") or entity_dict.get("properties", {}).get("icao24")
    tail = entity_dict.get("tail_number") or entity_dict.get("callsign") or entity_dict.get("properties", {}).get("tail_number")
    name = entity_dict.get("canonical_value") or entity_dict.get("display_label") or entity_dict.get("vessel_name")

    if hasattr(database, "match_sanction"):
        return database.match_sanction(
            mmsi=str(mmsi) if mmsi else None,
            imo=str(imo) if imo else None,
            icao24=str(icao24).lower() if icao24 else None,
            tail_number=str(tail) if tail else None,
            name=str(name) if name else None,
        )
    return None


class EntityResolutionEngine:
    """3-Pass Blocked Fellegi-Sunter EM Entity Resolution & Reversible Merge."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database

    def generate_candidate_pairs(self, workspace_id: str, window_size: int = 15) -> Tuple[List[Tuple[str, str]], Dict[str, Any]]:
        """Generates candidate pairs using 3 blocking passes:
        1. Exact Blocking Key collision (PHONETIC_SORT, APEX_PREFIX, MINHASH_LSH)
        2. Sorted Neighborhood sliding window (w = 15)
        
        Returns:
            (candidate_pairs: List[(id1, id2)], stats: Dict)
        """
        pairs: Set[Tuple[str, str]] = set()

        with self.db.get_connection() as conn:
            # Total entity count in workspace
            cur = conn.execute("SELECT COUNT(*) FROM entities WHERE workspace_id = ? AND is_staged = 0;", (workspace_id,))
            total_entities = cur.fetchone()[0]

            if total_entities < 2:
                return [], {"total_entities": total_entities, "candidate_pairs_evaluated": 0, "pair_reduction_ratio": 1.0}

            # Pass 1: Blocking Keys collision
            cur = conn.execute(
                """
                SELECT a.entity_id AS id_a, b.entity_id AS id_b
                FROM entity_blocking_keys a
                JOIN entity_blocking_keys b
                  ON a.workspace_id = b.workspace_id
                 AND a.pass_type = b.pass_type
                 AND a.blocking_key = b.blocking_key
                WHERE a.workspace_id = ? AND a.entity_id < b.entity_id;
                """,
                (workspace_id,),
            )
            for r in cur.fetchall():
                pairs.add((r["id_a"], r["id_b"]))

            # Pass 2: Sorted Neighborhood sliding window
            cur = conn.execute(
                """
                SELECT id, ftm_schema, canonical_value
                FROM entities
                WHERE workspace_id = ? AND is_staged = 0
                ORDER BY ftm_schema, canonical_value ASC;
                """,
                (workspace_id,),
            )
            rows = cur.fetchall()
            active_ids = {r["id"] for r in rows}
            pairs = {p for p in pairs if p[0] in active_ids and p[1] in active_ids}
            n = len(rows)
            for i in range(n):
                r_i = rows[i]
                for j in range(i + 1, min(i + window_size + 1, n)):
                    r_j = rows[j]
                    if r_i["ftm_schema"] == r_j["ftm_schema"]:
                        id_min, id_max = sorted([r_i["id"], r_j["id"]])
                        pairs.add((id_min, id_max))

        all_possible = (total_entities * (total_entities - 1)) // 2
        cand_count = len(pairs)
        ratio = round(all_possible / max(1, cand_count), 1)

        return sorted(list(pairs)), {
            "total_entities": total_entities,
            "all_possible_pairs": all_possible,
            "candidate_pairs_evaluated": cand_count,
            "pair_reduction_ratio": ratio,
        }

    def get_merge_ledger(self, workspace_id: str) -> List[Dict[str, Any]]:
        """Retrieves the full reversible merge history from entity_merge_ledger."""
        return self.db.list_merge_ledger_records(workspace_id)

    def evaluate_candidates(
        self, workspace_id: str, min_probability: float = 0.50
    ) -> Dict[str, Any]:
        """Runs candidate pair blocking, computes gamma matrix, executes EM, and produces waterfall explanations."""
        merge_history = self.get_merge_ledger(workspace_id)
        cand_pairs, stats = self.generate_candidate_pairs(workspace_id)
        if not cand_pairs:
            return {"workspace_id": workspace_id, "blocking_stats": stats, "candidates": [], "merge_history": merge_history}

        # Load entity records
        entities_cache: Dict[str, Dict[str, Any]] = {}
        for id_a, id_b in cand_pairs:
            if id_a not in entities_cache:
                entities_cache[id_a] = self.db.get_entity(id_a) or {}
            if id_b not in entities_cache:
                entities_cache[id_b] = self.db.get_entity(id_b) or {}

        # Build comparison feature vectors
        # Features: [name_jw, token_jaccard, same_schema, shared_attrs]
        gamma_list: List[List[float]] = []
        valid_pairs: List[Tuple[str, str]] = []

        for id_a, id_b in cand_pairs:
            ent_a = entities_cache.get(id_a)
            ent_b = entities_cache.get(id_b)
            if not ent_a or not ent_b:
                continue

            jw = jaro_winkler_similarity(ent_a["canonical_value"], ent_b["canonical_value"])
            jacc = token_jaccard_similarity(ent_a["display_label"], ent_b["display_label"])
            same_schema = 1.0 if ent_a["ftm_schema"] == ent_b["ftm_schema"] else 0.0

            # Check shared properties (e.g. shared country, LEI, ASN)
            prop_a = set((k, str(v)) for k, v in ent_a.get("properties", {}).items())
            prop_b = set((k, str(v)) for k, v in ent_b.get("properties", {}).items())
            shared_prop = 1.0 if prop_a.intersection(prop_b) else 0.0

            gamma_list.append([jw, jacc, same_schema, shared_prop])
            valid_pairs.append((id_a, id_b))

        gamma_mat = np.array(gamma_list, dtype=np.float64)
        lam, m_w, u_w, probs, log2_weights = run_fellegi_sunter_em(gamma_mat)

        candidates: List[Dict[str, Any]] = []
        for idx, (id_a, id_b) in enumerate(valid_pairs):
            p = probs[idx]
            if p < min_probability:
                continue

            ent_a = entities_cache[id_a]
            ent_b = entities_cache[id_b]
            log2_w = float(log2_weights[idx])

            # Build waterfall factors
            jw_val = gamma_mat[idx, 0]
            jacc_val = gamma_mat[idx, 1]
            schema_val = gamma_mat[idx, 2]
            prop_val = gamma_mat[idx, 3]

            m_arr, u_arr = np.array(m_w), np.array(u_w)
            bf_jw = jw_val * math.log2(m_arr[0] / u_arr[0]) + (1.0 - jw_val) * math.log2((1.0 - m_arr[0]) / (1.0 - u_arr[0]))
            bf_jacc = jacc_val * math.log2(m_arr[1] / u_arr[1]) + (1.0 - jacc_val) * math.log2((1.0 - m_arr[1]) / (1.0 - u_arr[1]))
            bf_schema = schema_val * math.log2(m_arr[2] / u_arr[2]) + (1.0 - schema_val) * math.log2((1.0 - m_arr[2]) / (1.0 - u_arr[2]))
            bf_prop = prop_val * math.log2(m_arr[3] / u_arr[3]) + (1.0 - prop_val) * math.log2((1.0 - m_arr[3]) / (1.0 - u_arr[3]))

            waterfall = [
                {"feature": "name_jaro_winkler", "value_a": ent_a["canonical_value"], "value_b": ent_b["canonical_value"], "log2_bayes_factor": round(bf_jw, 2)},
                {"feature": "token_jaccard", "value_a": ent_a["display_label"], "value_b": ent_b["display_label"], "log2_bayes_factor": round(bf_jacc, 2)},
                {"feature": "shared_schema", "value_a": ent_a["ftm_schema"], "value_b": ent_b["ftm_schema"], "log2_bayes_factor": round(bf_schema, 2)},
                {"feature": "shared_properties", "value_a": "props_a", "value_b": "props_b", "log2_bayes_factor": round(bf_prop, 2)},
            ]

            classification = "CONFIRMED_MATCH" if p >= 0.85 else ("POTENTIAL_MATCH" if p >= 0.50 else "NON_MATCH")
            candidates.append({
                "entity_a_id": id_a,
                "entity_a_label": ent_a["display_label"],
                "entity_a_schema": ent_a["ftm_schema"],
                "entity_b_id": id_b,
                "entity_b_label": ent_b["display_label"],
                "entity_b_schema": ent_b["ftm_schema"],
                "fellegi_sunter_log2_weight": round(log2_w, 2),
                "match_probability": round(p, 4),
                "classification": classification,
                "waterfall_factors": waterfall,
            })

        # Sort candidates descending by probability
        candidates.sort(key=lambda c: c["match_probability"], reverse=True)

        # Fetch merge history from ledger
        merge_history = self.get_merge_ledger(workspace_id)

        return {
            "workspace_id": workspace_id,
            "blocking_stats": stats,
            "candidates": candidates,
            "merge_history": merge_history,
        }

    def merge_entities(
        self,
        workspace_id: str,
        primary_entity_id: str,
        duplicate_entity_id: str,
        log2_weight: float = 5.0,
        match_probability: float = 0.95,
        waterfall_factors: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Merges duplicate entity into primary entity with full audit trail in entity_merge_ledger.
        
        1. Takes full snapshot of duplicate entity.
        2. Repoints all claims referring to duplicate entity to primary entity.
        3. Merges properties, aliases, and fuses Subjective Logic beliefs.
        4. Deletes duplicate entity from active entities table.
        """
        if primary_entity_id == duplicate_entity_id:
            raise ValueError("Cannot merge entity into itself")

        primary = self.db.get_entity(primary_entity_id)
        duplicate = self.db.get_entity(duplicate_entity_id)
        if not primary or not duplicate or {primary["workspace_id"], duplicate["workspace_id"]} != {workspace_id}:
            raise NotFoundError("Primary or duplicate entity does not exist in this workspace")

        merge_id = f"mrg_{uuid.uuid4().hex[:12]}"
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Fuse Subjective Logic opinions
        op_pri = (primary["sl_belief"], primary["sl_disbelief"], primary["sl_uncertainty"])
        op_dup = (duplicate["sl_belief"], duplicate["sl_disbelief"], duplicate["sl_uncertainty"])
        fused_b, fused_d, fused_u = cumulative_fusion([op_pri, op_dup])
        proj_p = fused_b + (0.50 * fused_u)

        # Merge properties, aliases, and tags
        # (the primary entity wins where both define a property)
        merged_props = {**duplicate.get("properties", {}), **primary.get("properties", {})}

        merged_aliases = list(dict.fromkeys(primary.get("aliases", []) + duplicate.get("aliases", []) + [duplicate["display_label"]]))
        merged_tags = list(dict.fromkeys(primary.get("tags", []) + duplicate.get("tags", [])))
        total_sources = primary["independent_source_count"] + duplicate["independent_source_count"]

        repointed_claims: List[Dict[str, Any]] = []

        with self.db.get_connection() as conn:
            # 1. Find claims where duplicate is subject
            cur = conn.execute("SELECT id FROM claims WHERE workspace_id = ? AND subject_entity_id = ?;", (workspace_id, duplicate_entity_id))
            for r in cur.fetchall():
                repointed_claims.append({"claim_id": r["id"], "role": "subject", "original_entity_id": duplicate_entity_id})

            # 2. Find claims where duplicate is object
            cur = conn.execute("SELECT id FROM claims WHERE workspace_id = ? AND object_entity_id = ?;", (workspace_id, duplicate_entity_id))
            for r in cur.fetchall():
                repointed_claims.append({"claim_id": r["id"], "role": "object", "original_entity_id": duplicate_entity_id})

            # Repoint claims to primary
            conn.execute("UPDATE claims SET subject_entity_id = ? WHERE subject_entity_id = ?;", (primary_entity_id, duplicate_entity_id))
            conn.execute("UPDATE claims SET object_entity_id = ? WHERE object_entity_id = ?;", (primary_entity_id, duplicate_entity_id))

            # Update primary entity
            conn.execute(
                """
                UPDATE entities SET
                    sl_belief = ?,
                    sl_disbelief = ?,
                    sl_uncertainty = ?,
                    projected_probability = ?,
                    independent_source_count = ?,
                    properties_json = ?,
                    aliases_json = ?,
                    tags_json = ?,
                    last_seen_at = ?
                WHERE id = ?;
                """,
                (
                    fused_b, fused_d, fused_u, proj_p, total_sources,
                    json.dumps(merged_props), json.dumps(merged_aliases), json.dumps(merged_tags),
                    now, primary_entity_id,
                ),
            )

            # Earlier merges into the duplicate now belong to the primary. Without this the
            # foreign-key cascade below would delete their undo records.
            earlier = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM entity_merge_ledger WHERE winner_entity_id = ?;", (duplicate_entity_id,)
                )
            ]
            conn.execute(
                "UPDATE entity_merge_ledger SET winner_entity_id = ? WHERE winner_entity_id = ?;",
                (primary_entity_id, duplicate_entity_id),
            )
            merge_context = {"primary_before": primary, "repointed_merge_ids": earlier}

            # Record in entity_merge_ledger
            conn.execute(
                """
                INSERT INTO entity_merge_ledger (
                    id, workspace_id, winner_entity_id, absorbed_entity_id,
                    absorbed_entity_snapshot_json, repointed_claims_json,
                    fellegi_sunter_log2_weight, match_probability,
                    waterfall_explanation_json, is_reverted, merged_at, merge_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                """,
                (
                    merge_id, workspace_id, primary_entity_id, duplicate_entity_id,
                    json.dumps(duplicate), json.dumps(repointed_claims),
                    log2_weight, match_probability, json.dumps(waterfall_factors or []),
                    now, json.dumps(merge_context),
                ),
            )

            # Delete duplicate entity (snapshot is safely stored in ledger)
            conn.execute("DELETE FROM entities WHERE id = ?;", (duplicate_entity_id,))
            self.db.index_entity(conn, duplicate_entity_id)
            self.db.index_entity(conn, primary_entity_id)

        self.db.append_audit_log(
            "ENTITY_MERGED",
            f"Merged '{duplicate['display_label']}' ({duplicate_entity_id}) into '{primary['display_label']}' ({primary_entity_id}) [p={match_probability}]",
            workspace_id,
        )

        return {
            "merge_id": merge_id,
            "primary_entity": self.db.get_entity(primary_entity_id),
            "absorbed_entity_id": duplicate_entity_id,
            "repointed_claim_count": len(repointed_claims),
            "status": "MERGED",
        }

    def unmerge_entity(self, workspace_id: str, merge_id: str) -> Dict[str, Any]:
        """Reverses a merge: restores the absorbed entity, its claims, and the primary's prior state.

        Merges into the same primary are undone newest first, because each one builds on the last.
        """
        ledger_rec = self.db.get_merge_ledger_record(merge_id=merge_id, workspace_id=workspace_id)
        if not ledger_rec:
            raise NotFoundError(f"Merge record {merge_id} not found")

        if ledger_rec["is_reverted"]:
            raise ConflictError(f"Merge {merge_id} is already reverted")

        snap = ledger_rec["absorbed_entity_snapshot"]
        repointed = ledger_rec["repointed_claims"]
        abs_id = ledger_rec["absorbed_entity_id"]
        winner_id = ledger_rec["winner_entity_id"]
        context = ledger_rec["merge_context"]

        with self.db.get_connection() as conn:
            later = conn.execute(
                """
                SELECT id FROM entity_merge_ledger
                WHERE winner_entity_id = ? AND is_reverted = 0
                  AND rowid > (SELECT rowid FROM entity_merge_ledger WHERE id = ?)
                ORDER BY rowid DESC LIMIT 1;
                """,
                (winner_id, merge_id),
            ).fetchone()
            if later:
                raise ConflictError(f"Undo the later merge {later['id']} first")
            if conn.execute(
                "SELECT 1 FROM entities WHERE workspace_id = ? AND ftm_schema = ? AND canonical_value = ?;",
                (workspace_id, snap["ftm_schema"], snap["canonical_value"]),
            ).fetchone():
                raise ConflictError(f"'{snap['display_label']}' was observed again after the merge and already exists")

            # 1. Restore absorbed entity
            conn.execute(
                """
                INSERT INTO entities (
                    id, workspace_id, ftm_schema, canonical_value, display_label,
                    is_staged, is_shared_infra, sl_belief, sl_disbelief, sl_uncertainty,
                    sl_base_rate, projected_probability, admiralty_code, risk_score,
                    risk_reasons_json, latitude, longitude, geohash_8, location_label,
                    properties_json, aliases_json, tags_json, independent_source_count,
                    first_seen_at, last_seen_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                );
                """,
                (
                    snap["id"], snap["workspace_id"], snap["ftm_schema"], snap["canonical_value"], snap["display_label"],
                    snap["is_staged"], snap["is_shared_infra"], snap["sl_belief"], snap["sl_disbelief"], snap["sl_uncertainty"],
                    snap["sl_base_rate"], snap["projected_probability"], snap["admiralty_code"], snap["risk_score"],
                    json.dumps(snap.get("risk_reasons", [])), snap.get("latitude"), snap.get("longitude"), snap.get("geohash_8", ""), snap.get("location_label", ""),
                    json.dumps(snap.get("properties", {})), json.dumps(snap.get("aliases", [])), json.dumps(snap.get("tags", [])), snap.get("independent_source_count", 1),
                    snap["first_seen_at"], snap["last_seen_at"],
                ),
            )

            # 2. Restore repointed claims
            for item in repointed:
                cid = item["claim_id"]
                role = item["role"]
                orig_id = item["original_entity_id"]
                if role == "subject":
                    conn.execute("UPDATE claims SET subject_entity_id = ? WHERE id = ?;", (orig_id, cid))
                elif role == "object":
                    conn.execute("UPDATE claims SET object_entity_id = ? WHERE id = ?;", (orig_id, cid))

            # 3. Restore the primary entity and the ownership of earlier merges
            self._restore_primary(conn, winner_id, snap, context.get("primary_before"))
            for earlier_id in context.get("repointed_merge_ids", []):
                conn.execute("UPDATE entity_merge_ledger SET winner_entity_id = ? WHERE id = ?;", (abs_id, earlier_id))
            self.db.index_entity(conn, abs_id)
            self.db.index_entity(conn, winner_id)

            # 4. Mark merge record as reverted
            conn.execute(
                "UPDATE entity_merge_ledger SET is_reverted = 1, reverted_at = ? WHERE id = ?;",
                (datetime.datetime.now(datetime.timezone.utc).isoformat(), merge_id),
            )

        self.db.append_audit_log(
            "ENTITY_UNMERGED",
            f"Unmerged entity '{snap['display_label']}' ({abs_id}) from merge {merge_id}",
            workspace_id,
        )

        return {
            "merge_id": merge_id,
            "restored_entity": self.db.get_entity(abs_id),
            "status": "REVERTED",
        }

    @staticmethod
    def _restore_primary(conn: Any, winner_id: str, absorbed: Dict[str, Any], before: Optional[Dict[str, Any]]) -> None:
        """Removes what the merge added to the primary, keeping anything observed since."""
        row = conn.execute("SELECT * FROM entities WHERE id = ?;", (winner_id,)).fetchone()
        if row is None or not before:  # merges recorded before this data was captured
            return
        props = json.loads(row["properties_json"])
        for key, value in absorbed.get("properties", {}).items():
            if key not in before["properties"] and props.get(key) == value:
                del props[key]
        added_aliases = set(absorbed.get("aliases", []) + [absorbed["display_label"]]) - set(before["aliases"])
        added_tags = set(absorbed.get("tags", [])) - set(before["tags"])
        conn.execute(
            """
            UPDATE entities SET
                sl_belief = ?, sl_disbelief = ?, sl_uncertainty = ?, projected_probability = ?,
                independent_source_count = MAX(1, independent_source_count - ?),
                properties_json = ?, aliases_json = ?, tags_json = ?
            WHERE id = ?;
            """,
            (
                before["sl_belief"], before["sl_disbelief"], before["sl_uncertainty"], before["projected_probability"],
                absorbed.get("independent_source_count", 1),
                json.dumps(props),
                json.dumps([a for a in json.loads(row["aliases_json"]) if a not in added_aliases]),
                json.dumps([t for t in json.loads(row["tags_json"]) if t not in added_tags]),
                winner_id,
            ),
        )


# Singleton
entity_resolution_engine = EntityResolutionEngine()

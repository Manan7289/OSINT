"""backend/visual/consent_guard.py - Ethical Gate for Authorized Face Verification.

Strictly enforces:
  1. Mandatory legal consent attestation (consent_attestation == True).
  2. Documented investigation purpose & gallery expiration after at most 90 days.
  3. Quality gate on the face crop (rejects blurry or small faces).
  4. Hash-chained audit log entry for every completed comparison.
  5. SFace 128-D cosine similarity matching (threshold >= 0.363).
"""

from __future__ import annotations

import datetime
import hashlib
import logging
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from backend.core.database import DatabaseManager, db
from backend.visual.vision_engine import _overlap, vision_engine

logger = logging.getLogger(__name__)

SFACE_MATCH_THRESHOLD = 0.363  # OpenCV SFace official FAR 1e-3 threshold


class ConsentViolationError(Exception):
    """Raised when an unconsented biometric identification attempt is made."""
    pass


class QualityGateRejectionError(Exception):
    """Raised when biometric matching is attempted on an image failing the Quality Gate."""
    pass


class ConsentGuard:
    """Enforces ethical boundaries and consent requirements on facial verification."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database

    @staticmethod
    def _single_face(image_bytes: bytes, bbox: Optional[List[int]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Finds the face to compare and applies the quality gate to it."""
        if bbox is not None and (len(bbox) != 4 or bbox[2] <= 0 or bbox[3] <= 0):
            raise ValueError("bbox must be [x, y, width, height] with a positive size.")
        analysis = vision_engine.analyze_image(image_bytes, blur_bystanders=False)
        sharpness = analysis["laplacian_sharpness"]
        if not analysis["quality_gate_passed"]:
            raise QualityGateRejectionError(
                f"Image is too blurry to compare faces (sharpness {sharpness}, minimum 40.0)."
            )
        faces = analysis["faces"]
        if bbox is not None:
            faces = [f for f in faces if _overlap(f["bbox"], bbox) >= 0.5]
        if len(faces) != 1:
            raise QualityGateRejectionError(
                f"Expected exactly one face in the image or selected area, found {len(faces)}."
            )
        if not faces[0]["verification_allowed"]:
            raise QualityGateRejectionError(faces[0]["quality_warning"])
        return analysis, faces[0]

    def enroll_subject(
        self,
        image_bytes: bytes,
        subject_name: str,
        consent_purpose: str,
        consent_attestation: bool,
        expiration_days: int = 90,
    ) -> Dict[str, Any]:
        """Enrolls an authorized reference individual into consented_face_gallery."""
        if not consent_attestation:
            raise ConsentViolationError(
                "Consent attestation is False. Biometric enrollment without explicit documented consent is strictly prohibited."
            )

        if not subject_name.strip():
            raise ValueError("subject_name must not be empty.")

        if not consent_purpose.strip():
            raise ValueError("consent_purpose must document the authorized case or legal basis.")

        analysis, face = self._single_face(image_bytes, None)
        sharpness = analysis["laplacian_sharpness"]
        emb = vision_engine.extract_face_embedding(image_bytes, bbox=face["bbox"])
        emb_bytes = emb.tobytes()
        image_sha256 = hashlib.sha256(image_bytes).hexdigest()

        # Calculate expiration (max 90 days)
        valid_days = min(90, max(1, expiration_days))
        expires_at = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=valid_days)
        ).isoformat()

        gallery_id = self.db.enroll_consented_face(
            subject_name=subject_name.strip(),
            consent_purpose=consent_purpose.strip(),
            consent_attestation=consent_attestation,
            embedding_blob=emb_bytes,
            image_sha256=image_sha256,
            laplacian_sharpness=sharpness,
            expires_at=expires_at,
        )

        # Append to audit ledger
        self.db.append_audit_log(
            action="CONSENT_GALLERY_ENROLL",
            details=f"Enrolled subject '{subject_name}' under purpose '{consent_purpose}'. Expires: {expires_at}",
        )

        return {
            "gallery_id": gallery_id,
            "subject_name": subject_name,
            "laplacian_sharpness": sharpness,
            "quality_grade": analysis["quality_grade"],
            "expires_at": expires_at,
            "status": "ENROLLED",
        }

    def verify_against_gallery(
        self,
        probe_image_bytes: bytes,
        consent_reason: str,
        bbox: Optional[List[int]] = None,
        min_cosine_threshold: float = SFACE_MATCH_THRESHOLD,
    ) -> Dict[str, Any]:
        """Performs 1:N consent-gated verification against active enrolled subjects."""
        if not consent_reason or not consent_reason.strip():
            raise ConsentViolationError(
                "consent_reason is required. Unconsented stranger matching is architecturally blocked."
            )

        analysis, face = self._single_face(probe_image_bytes, bbox)
        sharpness = analysis["laplacian_sharpness"]
        probe_emb = vision_engine.extract_face_embedding(probe_image_bytes, bbox=face["bbox"])
        gallery = self.db.list_consented_faces(non_expired_only=True)

        candidates = []
        for subject in gallery:
            blob = subject.get("embedding_blob")
            if not blob:
                continue
            ref_emb = np.frombuffer(blob, dtype=np.float32)
            cos_sim = vision_engine.cosine_similarity(probe_emb, ref_emb)
            is_match = cos_sim >= min_cosine_threshold

            candidates.append({
                "gallery_id": subject["gallery_id"],
                "subject_name": subject["subject_name"],
                "consent_purpose": subject["consent_purpose"],
                "cosine_similarity": round(float(cos_sim), 4),
                "is_match": is_match,
                "expires_at": subject["expires_at"],
            })

        candidates.sort(key=lambda x: x["cosine_similarity"], reverse=True)
        matches = [c for c in candidates if c["is_match"]]
        best = matches[0] if matches else None

        audit = self.db.append_audit_log(
            action="CONSENT_GATED_FACE_VERIFY",
            details=(
                f"Compared one face with {len(candidates)} enrolled subject(s) for reason: '{consent_reason.strip()}'. "
                f"Match: {best['gallery_id'] if best else 'none'}"
            ),
        )

        # Subjects who did not match are never named: only the best score is reported
        return {
            "matched": best is not None,
            "matches_found": len(matches),
            "best_match": best,
            "matches": matches,
            "subject_name": best["subject_name"] if best else None,
            "similarity_score": best["cosine_similarity"] if best else None,
            "best_similarity": candidates[0]["cosine_similarity"] if candidates else None,
            "match_threshold": min_cosine_threshold,
            "gallery_size": len(candidates),
            "audit_log_id": audit["id"],
            "quality_grade": analysis["quality_grade"],
            "laplacian_sharpness": sharpness,
            "verified_at": audit["timestamp"],
        }


# Singleton
consent_guard = ConsentGuard()

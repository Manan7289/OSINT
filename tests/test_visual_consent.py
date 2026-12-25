"""tests/test_visual_consent.py - Blur defaults and consent-gated face comparison.

The repository contains no photographs of people, so detection and embedding results
are supplied by the tests.
"""

from __future__ import annotations

import base64
import io

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.core.database import db
from backend.main import app
from backend.visual.vision_engine import VisionEngine, vision_engine

BOX = [50.0, 50.0, 100.0, 100.0]


def noise_png(seed: int) -> str:
    pixels = np.random.default_rng(seed).integers(0, 255, (200, 200, 3), dtype=np.uint8)
    out = io.BytesIO()
    Image.fromarray(pixels).save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def unit(*values) -> np.ndarray:
    vector = np.zeros(128, dtype=np.float32)
    vector[: len(values)] = values
    return vector / np.linalg.norm(vector)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def faces(monkeypatch):
    """Controls what the detector sees and which embedding it gets."""
    state = {"boxes": [BOX], "embedding": unit(1)}
    monkeypatch.setattr(VisionEngine, "_detect_faces_raw", lambda self, img, min_confidence=0.75: (
        [{"bbox": b, "confidence": 0.9, "landmarks": []} for b in state["boxes"]], "YUNET_ONNX"))
    monkeypatch.setattr(VisionEngine, "extract_face_embedding", lambda self, data, bbox=None: state["embedding"])
    yield state
    with db.get_connection() as conn:
        conn.execute("DELETE FROM consented_face_gallery;")


def enroll(client, name="Test Subject", **changes):
    body = {"image_b64": noise_png(1), "subject_name": name, "consent_purpose": "Unit test", "consent_attestation": True, **changes}
    return client.post("/api/v1/visual/gallery/enroll", json=body)


def verify(client, **changes):
    return client.post("/api/v1/visual/verify", json={"probe_image_b64": noise_png(2), "consent_reason": "Unit test", **changes})


def face_is_blurred(image_b64: str) -> bool:
    """The test images are random noise, so blurring removes most of the variation inside the face box."""
    face = Image.open(io.BytesIO(base64.b64decode(image_b64))).convert("L").crop((60, 60, 140, 140))
    return bool(np.asarray(face).std() < 20)


@pytest.mark.parametrize("value,blurred", [(None, True), (True, True), ("maybe", True), ("", True), (False, False), ("false", False)])
def test_faces_are_blurred_unless_clearly_switched_off(client, faces, value, blurred):
    source = noise_png(3)
    body = {"image_b64": source} if value is None else {"image_b64": source, "blur_bystanders": value}
    result = client.post("/api/v1/visual/analyze", json=body).json()
    assert result["vision"]["bystanders_blurred"] is blurred
    assert face_is_blurred(result["redacted_image_b64"]) is blurred
    # The stored copy is blurred even when the caller asked to see the original
    stored = client.get(f"/api/v1/visual/assets/{result['asset_id']}").json()
    assert stored["bystanders_blurred"] is True and face_is_blurred(stored["redacted_image_b64"])


def test_enroll_list_match_and_revoke(client, faces):
    gallery_id = enroll(client).json()["gallery_id"]
    listed = client.get("/api/v1/visual/gallery")
    assert listed.status_code == 200
    assert "embedding_blob" not in listed.json()[0] and "image_sha256" not in listed.json()[0]

    result = verify(client).json()
    assert result["matched"] is True and result["subject_name"] == "Test Subject"
    assert result["similarity_score"] == pytest.approx(1.0) and result["audit_log_id"].startswith("aud_")

    assert client.delete(f"/api/v1/visual/gallery/{gallery_id}").status_code == 200
    assert verify(client).json()["matched"] is False


def test_a_non_match_does_not_name_anyone(client, faces):
    enroll(client, name="Private Person")
    faces["embedding"] = unit(0.2, 1)
    response = verify(client)
    assert response.json()["matched"] is False and response.json()["best_similarity"] < 0.363
    assert "Private Person" not in response.text
    assert all("Private Person" not in e["details"] for e in db.get_audit_logs(1))


def test_every_comparison_is_audited_even_with_an_empty_gallery(client, faces):
    before = db.get_audit_logs(1)[-1]["seq_no"]
    assert verify(client).json()["matched"] is False
    entry = db.get_audit_logs(1)[-1]
    assert entry["seq_no"] == before + 1 and entry["action"] == "CONSENT_GATED_FACE_VERIFY"


def test_consent_is_required(client, faces):
    assert enroll(client, consent_attestation=False).status_code == 403
    assert enroll(client, consent_purpose=" ").status_code == 400
    assert verify(client, consent_reason=" ").status_code == 403


def test_exactly_one_face_is_required(client, faces):
    faces["boxes"] = []
    assert enroll(client).status_code == 422
    faces["boxes"] = [BOX, [150.0, 0.0, 50.0, 50.0]]
    assert enroll(client).status_code == 422
    assert verify(client).status_code == 422
    assert verify(client, bbox=[50, 50, 100, 100]).status_code == 200
    assert verify(client, bbox=[1, 2]).status_code == 400


def test_no_comparison_without_the_face_models(monkeypatch, tmp_path):
    monkeypatch.setattr(vision_engine, "sface_model_path", tmp_path / "missing.onnx")
    with pytest.raises(RuntimeError):
        vision_engine.extract_face_embedding(base64.b64decode(noise_png(1)))
